"""Find, clone and describe this machine's shared data checkout at ``~/.owlbear/data``."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from owlbear_delivery_next.git import command_failure
from owlbear_delivery_next.local_system import git_run, local_home
from owlbear_delivery_next.local_system.data_repo import VIEW, DataRepo, DataRepoError, _git, _top, remote_identity
from owlbear_delivery_next.local_system.storage_io import atomic_write, open_lock

if TYPE_CHECKING:
    from collections.abc import Iterator

CLONE_SECONDS, INVENTORY_SECONDS = 900, 20
HELD = "refs/owlbear/curation"  # a refused memory curation run's edits, never pushed (#746)
CLONING = ".data-clone-"  # a clone in progress beside its place; never published, so a leftover one goes
# A clone address rather than a folder: a scheme (https://, ssh://, file://) or scp's user@host:path
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://|^[^/\s@]+@[^/\s:]+:")


class BusyError(DataRepoError):
    """Another process holds the clone request lock."""


def pointer() -> Path:
    """The clone request and its last failure, in ``data.json``."""
    return local_home.root() / local_home.POINTER


def default() -> Path:
    """The shared repository's place, ``~/.owlbear/data``."""
    return local_home.root() / local_home.DATA


def is_url(target: str) -> bool:
    """Whether *target* is a clone address rather than a folder."""
    return bool(_URL.match(target))


@contextlib.contextmanager
def pointer_lock() -> Iterator[None]:
    """Hold ``data.lock`` for the whole setup operation; refuse contention at once."""
    home = local_home.root()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            lock = open_lock(home_fd, blocking=False, name=local_home.DATA_LOCK)
        except BlockingIOError:
            msg = "another `owlbear data` or clone of the shared repository is running; try again when it ends"
            raise BusyError(msg) from None
    finally:
        os.close(home_fd)
    try:
        yield
    finally:
        os.close(lock)


def _parse(path: Path) -> dict[str, str] | None:
    """A pointer file's record; None when there is none, an error when it holds no record."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        msg = f"{path} names no repository: {command_failure.failure(exc)}"
        raise DataRepoError(msg) from exc
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        msg = f"{path} names no repository"
        raise DataRepoError(msg)
    return data


def _write(record: dict[str, str]) -> None:
    """Replace the pointer with *record*, atomically; the caller holds `pointer_lock`."""
    try:
        atomic_write(pointer(), json.dumps(record) + "\n")
    except OSError as exc:
        msg = f"the pointer {pointer()} could not be written: {command_failure.failure(exc)}"
        raise DataRepoError(msg) from exc


def stored() -> dict[str, str] | None:
    """Read the pending clone request, ignoring completed records."""
    record = _parse(pointer())
    return None if record is not None and "repository" in record else record


def locate() -> DataRepo | None:
    """The host's view when passed down, otherwise the shared checkout at ``~/.owlbear/data``."""
    if (view := os.environ.get(VIEW)) is not None:
        return DataRepo(Path(view)) if view else None
    return _configured()


def _configured() -> DataRepo | None:
    """`locate` for this machine as configured, whatever view a process was given."""
    record = stored()
    place = default()
    if place.exists():
        if _top(place.resolve(), diagnose=True) != place.resolve():
            msg = f"{place}, OwlBear's place for the shared repository, is not a git repository's top folder"
            raise DataRepoError(msg)
        return DataRepo(place.resolve())
    if record is not None:
        raise DataRepoError(_unready(pointer(), record))
    return None


def _unready(path: Path, record: dict[str, str]) -> str:
    """Why a clone request has no checkout yet."""
    failed = f": {record['failed']}" if record.get("failed") else ""
    if remote := record.get("remote"):
        return f"the shared repository {remote} is not cloned yet{failed}"
    return f"{path} names no repository"


def _origin(root: Path) -> str:
    return _git(root, "config", "--get", "remote.origin.url").stdout.strip()


def _same(url: str, other: str) -> bool:
    return bool(url and other) and remote_identity(url) == remote_identity(other)


def provision(url: str | None = None, *, clone: bool = True, show: bool = False) -> tuple[DataRepo | None, str]:
    """Use the checkout at ``~/.owlbear/data`` or clone the supplied or pending URL into that place."""
    try:
        with pointer_lock():
            for leftover in local_home.root().glob(f"{CLONING}*"):
                shutil.rmtree(leftover, ignore_errors=True)
            place = default()
            if place.exists():
                return _adopt(place, url)
            record = stored() or {}
            wanted = url or record.get("remote", "")
            if not wanted:
                return None, ""
            if not clone:
                return None, f"the shared repository {wanted} is not cloned yet"
            if record != {"remote": wanted}:
                _write({"remote": wanted})
            return _clone(wanted, place, show=show)
    except OSError as exc:  # a folder or file OwlBear could not use: said like any other failure, never a crash
        msg = f"the shared repository could not be set up: {command_failure.failure(exc)}"
        raise DataRepoError(msg) from exc


def _adopt(place: Path, url: str | None) -> tuple[DataRepo, str]:
    root = place.resolve()
    if _top(root) != root:
        msg = f"{place} is not a git repository's top folder; move it away, then try again"
        raise DataRepoError(msg)
    if stored() is not None:
        pointer().unlink()
    if url is None:
        return DataRepo(root), ""
    have = _origin(root)
    if not _same(url, have):
        msg = (
            f"{place} is a checkout of {remote_identity(have) if have else 'no remote'}, not of "
            f"{remote_identity(url)}; nothing was changed"
        )
        raise DataRepoError(msg)
    return DataRepo(root), f"already uses {root}, a checkout of {remote_identity(url)}"


def _clone(url: str, place: Path, *, show: bool) -> tuple[DataRepo, str]:
    """Clone *url* beside *place*, publish it by renaming, then remove the request."""
    home = local_home.root()
    try:
        temp = Path(tempfile.mkdtemp(prefix=CLONING, dir=home))
    except OSError as exc:
        _failed(url, f"no folder to clone into in {home}: {command_failure.failure(exc)}")
    done = git_run.run(
        home, "clone", *([] if show else ["--quiet"]), "--", url, str(temp), until=None, cap=CLONE_SECONDS, show=show
    )
    why = "" if done.returncode == 0 else command_failure.failed(done)
    if not why and place.exists():
        why = f"{place} changed while cloning; this clone was discarded"
    if not why:
        try:
            temp.rename(place)
        except OSError as exc:
            why = f"the clone could not be renamed to {place}: {command_failure.failure(exc)}"
    if why:
        shutil.rmtree(temp, ignore_errors=True)
        _failed(url, why)
    pointer().unlink()
    return DataRepo(place.resolve()), f"cloned {url} into {place}"


def _failed(url: str, why: str) -> NoReturn:
    """Keep *why* in the clone request for the next try to show, then raise it."""
    _write({"remote": url, "failed": why})
    msg = f"cloning {url} failed: {why}"
    raise DataRepoError(msg)


def worktrees(root: Path) -> list[Path]:
    """The checkout's linked worktrees, not its main one."""
    listed = _git(root, "worktree", "list", "--porcelain").stdout.splitlines()
    return [Path(line.removeprefix("worktree ")) for line in listed if line.startswith("worktree ")][1:]


def inventory(shared: DataRepo) -> list[str]:
    """What only this checkout holds, as lines; none when everything in it is published.

    Uncommitted files, memory included; commits on any local branch no remote has; stashes; a held publication; the
    edits of refused memory curation runs; and its linked worktrees, which live elsewhere.
    """
    until, root = time.monotonic() + INVENTORY_SECONDS, shared.root
    status = _git(root, "status", "--porcelain=v1", "-uall", until=until)
    ahead = _git(root, "rev-list", "--count", "--branches", "--not", "--remotes", until=until)
    stashes = _git(root, "stash", "list", until=until)
    curated = _git(root, "for-each-ref", "--format=%(refname)", HELD, until=until)
    if failed := next((d for d in (status, ahead, stashes, curated) if d.returncode), None):
        return [f"{root} cannot be read: {command_failure.failed(failed)}"]
    lines = []
    if files := status.stdout.splitlines():
        untracked = sum(f.startswith("??") for f in files)
        lines.append(f"{len(files)} file(s) not committed, {untracked} of them never added")
    if (count := ahead.stdout.strip()) not in {"", "0"}:
        lines.append(f"{count} commit(s) on local branches that no remote has")
    if stashed := stashes.stdout.splitlines():
        lines.append(f"{len(stashed)} stash(es)")
    if runs := curated.stdout.splitlines():
        lines.append(f"{len(runs)} refused memory curation run(s) held under {HELD}")
    lines += [f"linked worktree: {p}" for p in worktrees(root)]
    return lines


@dataclass(frozen=True)
class Described:
    """The usable shared checkout or the reason it is unavailable."""

    root: Path | None
    problem: str = ""

    @property
    def line(self) -> str:
        """One line describing the state of shared data."""
        if self.problem:
            return f"shared data: problem: {self.problem}"
        if self.root is None:
            return "shared data: none; settings stay in each clone (`owlbear data URL` sets one)"
        return f"shared data: {self.root}"


def describe() -> Described:
    """Describe the machine checkout without a process view, network access or lock."""
    try:
        found = _configured()
    except DataRepoError as exc:
        return Described(None, command_failure.failure(exc))
    return Described(found.root if found else None)
