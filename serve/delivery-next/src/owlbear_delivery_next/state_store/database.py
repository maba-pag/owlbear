"""The project's Delivery database (TD-265): ``delivery.db`` in the store, beside the run locks and artifacts.

Change records, inbox items, activity, the now line, the watcher's reports and the issued handles live here; locks,
runner records, logs, screenshots and worktrees stay files. WAL, ``synchronous=FULL``, a 10 s busy timeout, one
connection per thread. Every operation holds ``migrate.lock`` shared for itself alone, so setup waits for running
operations while an idle client never blocks it. The reports' table is added when any process first opens the database,
so a database an older runtime made gains it without a format step.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_contracts.models import ErrorKind, Stop
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system.storage_io import atomic_write, open_lock, read_regular

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime
    from pathlib import Path

STORE_FORMAT = 7  # above every file-format marker (TD-265); 7: the store lives in ~/.owlbear (TD-334)
DB, TMP, MARKER, MIGRATE = "delivery.db", "delivery.db.tmp", "format", "migrate.lock"
BUSY_MS = 10_000
SCHEMA = """
CREATE TABLE changes(slug TEXT PRIMARY KEY, rev INTEGER NOT NULL, record TEXT NOT NULL, prev TEXT);
CREATE TABLE inbox(id INTEGER PRIMARY KEY, slug TEXT NOT NULL, name TEXT NOT NULL, item TEXT NOT NULL,
  UNIQUE(slug, name));
CREATE TABLE activity(id INTEGER PRIMARY KEY, slug TEXT NOT NULL, at TEXT, event TEXT NOT NULL);
CREATE INDEX activity_slug ON activity(slug, id);
CREATE TABLE now(slug TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
WATCH = (  # the watcher's reports (W1a): added to any database on open, which older runtimes ignore
    (
        "CREATE TABLE IF NOT EXISTS watch(id INTEGER PRIMARY KEY, slug TEXT NOT NULL, session TEXT NOT NULL, "
        "call_id TEXT NOT NULL, at TEXT NOT NULL, step TEXT, agent TEXT, tool TEXT, command TEXT, targets TEXT, "
        "verdict TEXT, unresolved TEXT, source TEXT, UNIQUE(slug, session, call_id))"
    ),
    "CREATE INDEX IF NOT EXISTS watch_slug ON watch(slug, id)",
)
RETRY = 0.05  # seconds between tries of a bounded write's fence
DIAGNOSTIC_EVENTS = frozenset(
    {
        "watcher-failed",
        "spotter-failed",
        "check-command-failed",
        "check-observation-failed",
        "decisions-refresh-failed",
        "ci-inventory-unread",
        "profile-not-saved",
    }
)
_local_devices: set[int] = set()


class StoreError(Exception):
    """State that cannot be used; the loop shows it as a ``state`` stop."""

    action = "Restore the previous state"
    resume = "State loads"
    said = "Delivery could not use its saved state."  # the stop's explanation; the failure is its evidence

    def stop(self, now: datetime) -> Stop:
        """Return the stop record for this error."""
        why = failure(self)
        return Stop(
            kind=ErrorKind.STATE,
            reason=why,
            explanation=self.said,
            evidence=why,
            action=self.action,
            resume=self.resume,
            at=now,
        )


class FormatTooNewError(StoreError):
    """The state was written by a newer OwlBear."""

    said = "A newer OwlBear wrote this state."
    action = "Upgrade OwlBear"
    resume = "State loads on the newer OwlBear"


class BusyError(StoreError):
    """A bounded write gave up: the fence or SQLite's write lock stayed held for its whole wait."""

    said = "Delivery could not write its state in time: another write held it for the whole wait."


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _local(root: Path) -> None:
    """Refuse a store on a network file system, where SQLite's locks do not hold (``df -l``)."""
    device = root.stat().st_dev
    if device in _local_devices:
        return
    command = ["df", "-l", str(root)]
    said = subprocess.run(  # noqa: S603 - fixed df -l query with the store root as one path operand, no shell
        command, capture_output=True, text=True, check=False, timeout=30
    )
    if said.returncode or len(said.stdout.splitlines()) < 2:  # noqa: PLR2004 - the header and the file system
        msg = f"{root} is not on a local disk, so Delivery cannot keep its database there"
        raise StoreError(msg)
    _local_devices.add(device)


class Database:
    """One store's database: its connections, the operation fence and SQLite setup."""

    def __init__(self, root: Path) -> None:
        self.root, self.path = root, root / DB
        self._threads = threading.local()
        self._ready = False

    def marker(self) -> int:
        """The regular marker's integer, or 0 when its entry is absent."""
        try:
            raw = read_regular(self.root / MARKER)
            return int(raw.decode("utf-8")) if raw is not None else 0
        except (OSError, ValueError) as exc:
            msg = "store format marker is unreadable"
            raise StoreError(msg) from exc

    def check(self) -> None:
        """Make the database usable or say why not; a new store starts empty."""
        if self._ready:
            return
        if (found := self.marker()) > STORE_FORMAT:
            msg = f"store format {found} is newer than {STORE_FORMAT}"
            raise FormatTooNewError(msg)
        if not self.path.exists():
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            _local(self.root)
            with self.fenced():
                if not self.path.exists():
                    self._build()
        _local(self.root)
        with self._shared():
            wal = self._connection().execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        if not wal:  # a crash came between publishing the database and setting WAL: set it with no operation running
            with self.fenced():
                self._wal()
        with self._shared():
            connection = self._connection()
            _watched(connection)
        self._ready = True

    @contextlib.contextmanager
    def fenced(self) -> Iterator[None]:
        """Hold ``migrate.lock`` exclusively, once every running operation has ended."""
        fd = self._lock(shared=False)
        try:
            yield
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _shared(self) -> Iterator[None]:
        fd = self._lock(shared=True)
        try:
            yield
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _shared_until(self, until: float) -> Iterator[None]:
        """Hold ``migrate.lock`` shared, tried without blocking until *until* (monotonic); else ``BusyError``."""
        while True:
            try:
                fd = self._lock(shared=True, blocking=False)
                break
            except BlockingIOError:
                if (left := until - time.monotonic()) <= 0:
                    msg = "the Delivery database is being migrated"
                    raise BusyError(msg) from None
                time.sleep(min(RETRY, left))
        try:
            yield
        finally:
            os.close(fd)

    def _lock(self, *, shared: bool, blocking: bool = True) -> int:
        dir_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return open_lock(dir_fd, blocking=blocking, shared=shared, name=MIGRATE)
        finally:
            os.close(dir_fd)

    def _connection(self) -> sqlite3.Connection:
        connection = getattr(self._threads, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=BUSY_MS / 1000, isolation_level=None)
            connection.execute(f"PRAGMA busy_timeout={BUSY_MS}")
            connection.execute("PRAGMA synchronous=FULL")
            self._threads.connection = connection
        return connection

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """One reading operation; the reads a thread starts inside it run under its hold of ``migrate.lock``.

        A list of Changes makes hundreds of reads: each hold opens and locks two files, and beside a busy thread
        every such call waits for the interpreter.
        """
        outer = not getattr(self._threads, "reading", False)
        if outer:
            self.check()
        with self._shared() if outer else contextlib.nullcontext():
            self._threads.reading = True
            try:
                yield self._connection()
            except sqlite3.Error as exc:
                msg = f"the Delivery database failed: {failure(exc)}"
                raise StoreError(msg) from exc
            finally:
                self._threads.reading = not outer

    @contextlib.contextmanager
    def write(self, wait: float | None = None) -> Iterator[sqlite3.Connection]:
        """One writing operation in one transaction, committed when the block ends without an error.

        With *wait*, it gives up after that many seconds with ``BusyError``: the fence is tried without blocking and
        the connection waits no longer for SQLite's lock. Such a write needs the database opened (``check``) before.
        """
        if wait is None:
            self.check()
        elif not self._ready:
            msg = "the Delivery database is not open yet"
            raise BusyError(msg)
        until = time.monotonic() + (wait or 0.0)
        with self._shared() if wait is None else self._shared_until(until):
            connection = self._connection()
            busy = BUSY_MS if wait is None else max(1, int((until - time.monotonic()) * 1000))
            try:
                connection.execute(f"PRAGMA busy_timeout={busy}")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            except sqlite3.Error as exc:
                msg = f"the Delivery database failed: {failure(exc)}"
                code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF  # an extended code's primary one
                held = wait is not None and code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                raise (BusyError if held else StoreError)(msg) from exc

    def _build(self) -> None:
        atomic_write(self.root / MARKER, f"{STORE_FORMAT}\n")  # every older runtime refuses the store from now on
        tmp = self.root / TMP
        tmp.unlink(missing_ok=True)
        connection = sqlite3.connect(tmp, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    connection.execute(statement)
            connection.execute("COMMIT")
        finally:
            connection.close()
        tmp.chmod(0o600)
        _fsync(tmp)
        tmp.replace(self.path)
        _fsync(self.root)
        self._wal()  # the caller holds the fence, so no operation has the database open in a transaction

    def _wal(self) -> None:
        connection = sqlite3.connect(self.path, timeout=BUSY_MS / 1000, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        finally:
            connection.close()


def _watched(connection: sqlite3.Connection) -> None:
    """Add the watcher's table to a database made before it, once; another process may add it at the same time."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'watch_slug'").fetchone():
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in WATCH:
            connection.execute(statement)
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


def put_record(connection: sqlite3.Connection, slug: str, text: str) -> None:
    """Write one Change record in the open transaction, keeping the one before as ``prev``; unchanged writes nothing."""
    row = connection.execute("SELECT record FROM changes WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        connection.execute("INSERT INTO changes VALUES (?, 1, ?, NULL)", (slug, text))
    elif row[0] != text:
        connection.execute("UPDATE changes SET prev = record, record = ?, rev = rev + 1 WHERE slug = ?", (text, slug))


def append_activity(connection: sqlite3.Connection, slug: str, line: str, keep: int | None = None) -> None:
    """Append activity, retaining whole diagnostics apart from the last *keep* ordinary events."""
    at: Any = None
    with contextlib.suppress(AttributeError, ValueError):
        entry = json.loads(line)
        at = entry.get("at")
        kind = entry.get("event")
        if isinstance(kind, str) and kind in DIAGNOSTIC_EVENTS:
            connection.execute(
                "WITH decoded AS (SELECT id, CASE WHEN json_valid(event) THEN event ELSE '{}' END AS body "
                "FROM activity WHERE slug = ?) DELETE FROM activity WHERE id IN (SELECT id FROM decoded "
                "WHERE json_extract(body, '$.event') = ? AND json_extract(body, '$.reason') = ? "
                "AND COALESCE(json_extract(body, '$.session'), '') = ? "
                "AND COALESCE(json_extract(body, '$.step'), '') = ?)",
                (slug, kind, entry["reason"], *(entry.get(key) or "" for key in ("session", "step"))),
            )
    connection.execute("INSERT INTO activity(slug, at, event) VALUES (?, ?, ?)", (slug, str(at) if at else None, line))
    if keep is not None:
        connection.execute(
            "WITH ordinary AS (SELECT id FROM activity WHERE slug = ? AND "
            "COALESCE(json_extract(CASE WHEN json_valid(event) THEN event ELSE '{}' END, '$.event'), '') "
            "NOT IN (SELECT value FROM json_each(?))) "
            "DELETE FROM activity WHERE id IN (SELECT id FROM ordinary) AND id NOT IN "
            "(SELECT id FROM ordinary ORDER BY id DESC LIMIT ?)",
            (slug, json.dumps(sorted(DIAGNOSTIC_EVENTS)), keep),
        )
