"""The ownership and endings of OwlBear's SDK sessions, read by spend reconciliation."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.local_system import local_home

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from owlbear_delivery_next.runtimes.session_result import Run

LOCK = 10.0  # seconds a lock is waited for


# The register stays in the old Retro directory so spend can find existing session records.
def root() -> Path:
    """Where session registration records are kept on this machine."""
    return local_home.root() / "retro"


def state() -> Path:
    """The runtime's own session records, read at call time (a test replaces HOME)."""
    return Path.home() / ".copilot" / "session-state"


def _private(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    return folder


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """An exclusive lock on *path* across processes, waited for at most ``LOCK`` seconds."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        until = time.monotonic() + LOCK
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > until:
                    msg = f"{path.name} stayed locked"
                    raise TimeoutError(msg) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def note(event: dict[str, Any]) -> bool:
    """Append one line to the manifest under its lock; whether it was written. A failure is told, never raised."""
    try:
        folder = _private(root())
        with _locked(folder / "manifest.lock"):
            fd = os.open(folder / "manifest.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as out:
                out.write(json.dumps(event | {"at": _now()}) + "\n")
    except (OSError, TimeoutError) as exc:
        sys.stderr.write(f"retro chatlogs: manifest not written ({exc})\n")
        return False
    return True


def registered(session: str, who: dict[str, Any]) -> bool:
    """Note *session* as OwlBear's own before it is created, and read it back: no session of ours runs unnoted."""
    if session in own():  # ``around`` noted it already
        return True
    note({"event": "started", "session": session, **who})
    return session in own()


UNNOTED = "the session could not be noted as OwlBear's own in Retro's manifest, so it was not created"


class UnnotedError(RuntimeError):
    """A session OwlBear would create could not be noted as its own: it is not created."""


def claimed(session: str, who: dict[str, Any], replaces: str = "") -> str:
    """*session* (a new id when empty: what the SDK would choose), ``registered`` before it is created.

    A replacement names the session it *replaces*.

    Raises:
        UnnotedError: It could not be noted, so it must not be created.
    """
    session = session or str(uuid.uuid4())
    if not registered(session, who | ({"replaces": replaces} if replaces and replaces != session else {})):
        raise UnnotedError(UNNOTED)
    return session


def owner(kind: str, role: str, job: str, worktree: Path) -> dict[str, str]:
    """Whose session it is: its kind, role and job, and the folder it ran in (a worktree names project and Change)."""
    return {"kind": kind, "role": role, "job": job, "worktree": str(worktree)}


def own() -> set[str]:
    """Every session id the manifest names."""
    path = root() / "manifest.jsonl"
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        exc.add_note(f"reading Retro's ownership manifest {path}")
        raise
    found = set()
    for line in lines:
        with suppress(ValueError, AttributeError, KeyError, TypeError):
            found.add(str(json.loads(line)["session"]))
    return found


async def around(
    session: str,
    who: dict[str, str],
    step: Awaitable[Run],
    current: Callable[[], str],
) -> Run:
    """Run the step between its manifest lines, recording an interrupted ending if it raises."""
    note({"event": "started", "session": session, **who})
    try:
        done = await step
    except BaseException:
        active = current() or session
        if active != session:  # a replacement was under way: its owner line too
            note({"event": "started", "session": active, "replaces": session, **who})
        note({"event": "ended", "session": active, "ending": "interrupted", "provisional": True})
        raise
    actual = done.session_id or session
    if actual != session:  # a replacement session: its own owner line, naming the one it replaces
        note({"event": "started", "session": actual, "replaces": session, **who})
    confirmed = done.termination is not None and done.termination.confirmed
    await asyncio.to_thread(
        note, {"event": "ended", "session": actual, "ending": done.ending, "provisional": not confirmed}
    )
    return done
