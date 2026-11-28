"""Locate a project's Delivery state in ``~/.owlbear/projects/<id>/`` by its Git clone id."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.local_system.git_files import git_common_dir
from owlbear_delivery_next.state_store import fd_tree, format_marker
from owlbear_delivery_next.state_store.database import MARKER, STORE_FORMAT, FormatTooNewError, StoreError

if TYPE_CHECKING:
    from collections.abc import Iterator

STORE_DIR = "owlbear-delivery"
PROJECTS = "projects"
MACHINE = "machine.json"  # the registry (``state_store.registry``); read here only to tell a project from leftovers
CLONE_ID = "clone-id"
MOVE_RECORD = "move.json"
CLONE_METADATA = {CLONE_ID, MARKER, MOVE_RECORD, "prepare.json"}


def pin(folder: Path) -> int | None:
    """Pin a clone folder without following links; return None only when absent."""
    try:
        return os.open(folder, fd_tree.DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"{folder} cannot be opened as a directory: {failure(exc)}"
        raise StoreError(msg) from exc


def clone_dir(cwd: Path) -> Path:
    """The clone's own Delivery folder: its id and the marker."""
    return git_common_dir(cwd) / STORE_DIR


def clone_id(folder: Path) -> str | None:
    """The id written into the clone's folder, or None when there is none."""
    fd = pin(folder)
    if fd is None:
        return None
    try:
        found = _clone_id_at(folder, fd)
        _same_folder(folder, fd)
        return found
    finally:
        os.close(fd)


def _clone_id_at(folder: Path, folder_fd: int) -> str | None:
    try:
        text = fd_tree.read_at(folder_fd, CLONE_ID)
    except (OSError, UnicodeError) as exc:
        msg = f"{folder / CLONE_ID} is unreadable: {failure(exc)}"
        raise StoreError(msg) from exc
    if text and not text.endswith("\n"):
        msg = f"{folder / CLONE_ID} is incomplete: its write was cut short; nothing was changed"
        raise StoreError(msg)
    return (text or "").strip() or None


def _pin(folder: Path) -> int:
    fd = pin(folder)
    if fd is None:
        msg = f"{folder} disappeared before its project could be opened"
        raise StoreError(msg)
    return fd


def _durable_id(folder: Path, folder_fd: int) -> str | None:
    """The id on disk, adopted only once its file and folder are synced and the file is still the one read.

    Complete bytes alone prove nothing: a file whose sync failed reads the same, so it is synced again first.
    """
    path = folder / CLONE_ID
    try:
        fd = os.open(CLONE_ID, fd_tree.FILE_FLAGS | os.O_NONBLOCK, dir_fd=folder_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"{path} is unreadable: {failure(exc)}; nothing was changed"
        raise StoreError(msg) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            msg = f"{path} is unreadable: it is not a regular file; nothing was changed"
            raise StoreError(msg)
        held = fd_tree.ident(os.fstat(fd))
        try:
            text = b"".join(iter(lambda: os.read(fd, 1 << 16), b"")).decode()
            os.fsync(fd)
            os.fsync(folder_fd)
        except (OSError, ValueError) as exc:
            msg = f"{path} could not be made durable ({failure(exc)}): nothing was registered; it is kept"
            raise StoreError(msg) from exc
    finally:
        os.close(fd)
    now = fd_tree.stat_at(folder_fd, CLONE_ID)
    if now is None or fd_tree.ident(now) != held:
        msg = f"{path} was replaced while its id was made durable: nothing was registered; both are kept"
        raise StoreError(msg)
    if text and not text.endswith("\n"):
        msg = f"{path} is incomplete: its write was cut short; nothing was changed"
        raise StoreError(msg)
    return text.strip() or None


def _ensure_at(folder: Path, folder_fd: int) -> str:
    """The clone's id: reused when present, else created once, exclusively; never rewritten or replaced."""
    if found := _durable_id(folder, folder_fd):
        return found
    with contextlib.suppress(FileExistsError):  # another opener's id came first; it is read below
        fd_tree.create_at(folder_fd, CLONE_ID, secrets.token_hex(8) + "\n")
    if found := _durable_id(folder, folder_fd):
        return found
    msg = f"{folder / CLONE_ID} is empty: remove it, then start again"
    raise StoreError(msg)


def _same_folder(folder: Path, folder_fd: int) -> None:
    """Refuse unless the logical folder still names the pinned one: its id is not this clone's otherwise."""
    try:
        now = folder.stat(follow_symlinks=False)
    except OSError:
        now = None
    if now is None or fd_tree.ident(now) != fd_tree.ident(os.fstat(folder_fd)):
        msg = f"{folder} was replaced while its id was made durable: nothing was registered; both are kept"
        raise StoreError(msg)


def ensure_id(folder: Path) -> str:
    """The clone's id, created once when missing; see ``_ensure_at``, and refused if the folder was swapped."""
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = _pin(folder)
    try:
        found = _ensure_at(folder, fd)
        _same_folder(folder, fd)
        return found
    finally:
        os.close(fd)


def home(pid: str) -> Path:
    """The project's folder in ``~/.owlbear``."""
    return local_home.root() / PROJECTS / pid


def checkout(pid: str) -> Path | None:
    """The clone the machine's registry lists for project *pid*; None when it lists none or cannot be read."""
    try:
        machine = json.loads((local_home.root() / MACHINE).read_text())
    except OSError, ValueError:
        return None
    projects = machine.get("projects") if isinstance(machine, dict) else None
    found = [p.get("path") for p in projects or () if isinstance(p, dict) and p.get("id") == pid]
    return Path(found[0]) if found and isinstance(found[0], str) else None


def registered(pid: str) -> bool | None:
    """Whether the machine's registry lists project *pid*; None when it cannot be read. Creates nothing."""
    try:
        machine = json.loads((local_home.root() / MACHINE).read_text())
    except FileNotFoundError:
        return False
    except OSError, ValueError:
        return None
    projects = machine.get("projects") if isinstance(machine, dict) else None
    if not isinstance(projects, list):
        return None
    return any(isinstance(p, dict) and p.get("id") == pid for p in projects)


def _marker_at(folder: Path, folder_fd: int) -> int | None:
    try:
        text = fd_tree.read_at(folder_fd, MARKER)
        return None if text is None else int(text)
    except (OSError, ValueError) as exc:
        msg = f"{folder / MARKER} is unreadable: {failure(exc)}"
        raise StoreError(msg) from exc


def _phase(folder_fd: int) -> str | None:
    text = fd_tree.read_at(folder_fd, MOVE_RECORD)
    if text is None:
        return None
    record = json.loads(text)
    phase = record.get("phase") if isinstance(record, dict) else None
    return phase if isinstance(phase, str) else "unknown"


def _holds_state(names: list[str], metadata: set[str]) -> bool:
    return any(name not in metadata and not name.endswith(".lock") and not name.startswith(".tmp-") for name in names)


def _home_exists(target: Path) -> bool:
    try:
        return _holds_state([entry.name for entry in target.iterdir()], set())
    except FileNotFoundError:
        return False


def _admit_home(folder: Path, folder_fd: int, pid: str | None) -> bool:
    """Refuse an old or unfinished store. True means the clone holds only a retained source."""
    target = home(pid) if pid else None
    has_home = target is not None and _home_exists(target)
    try:
        phase = _phase(folder_fd)
    except (OSError, ValueError) as exc:
        msg = f"Store move record {folder / MOVE_RECORD} is unreadable: {failure(exc)}."
        if has_home:
            msg += f" Cannot open {target} without a finished move. OwlBear v1.337 or older finishes the move."
        raise StoreError(msg) from exc
    if has_home and phase == "switched":
        return True
    if has_home and phase is not None:
        msg = (
            f"Unfinished store move in {folder / MOVE_RECORD} (phase {phase!r}); the copy at {target} "
            "is not the current store. OwlBear v1.337 or older finishes the move."
        )
        raise StoreError(msg)
    if not has_home and (phase is not None or _holds_state(os.listdir(folder_fd), CLONE_METADATA)):
        msg = f"Legacy store found in {folder}. OwlBear v1.337 or older moves it to the home folder."
        raise StoreError(msg)
    return False


def check_clone(folder: Path, folder_fd: int, pid: str | None) -> int | None:
    """Check whether the clone may open. None means its retained source marker is ignored."""
    if _admit_home(folder, folder_fd, pid):
        return None
    marker = _marker_at(folder, folder_fd) or 0
    if marker > STORE_FORMAT:
        msg = f"{folder / MARKER} has format {marker}, newer than {STORE_FORMAT}"
        raise FormatTooNewError(msg)
    return marker


def current(cwd: Path) -> Path | None:
    """Locate the clone's home store even if its format prevents opening it."""
    folder = clone_dir(cwd)
    folder_fd = pin(folder)
    if folder_fd is None:
        return None
    try:
        pid = _clone_id_at(folder, folder_fd)
        _admit_home(folder, folder_fd, pid)
        _same_folder(folder, folder_fd)
        return home(pid) if pid else None
    finally:
        os.close(folder_fd)


def _make_dir(parent_fd: int, name: str) -> None:
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        os.fsync(parent_fd)


@contextlib.contextmanager
def _home_directory(target: Path, *, create: bool) -> Iterator[int]:
    """Pin each component from the OwlBear home to the project without following links."""
    root = local_home.root()
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as held:
        fd = None
        pinned = []
        for folder in (root, root / PROJECTS, target):
            entry = folder if fd is None else folder.name
            if create and fd is not None:
                _make_dir(fd, folder.name)
            try:
                fd = os.open(entry, fd_tree.DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                msg = f"{folder} cannot be opened as a directory: {failure(exc)}"
                raise StoreError(msg) from exc
            held.callback(os.close, fd)
            pinned.append((folder, fd))
        yield fd
        for folder, fd in pinned:
            try:
                same = os.path.samestat(folder.lstat(), os.fstat(fd))
            except OSError as exc:
                msg = f"{folder} cannot be checked after format validation: {failure(exc)}"
                raise StoreError(msg) from exc
            if not same:
                msg = f"{folder} was replaced during format validation"
                raise StoreError(msg)


@contextlib.contextmanager
def observe_home(target: Path) -> Iterator[None]:
    """Keep the home directory and marker observation through the caller's remaining checks."""
    with contextlib.ExitStack() as held:
        try:
            fd = held.enter_context(_home_directory(target, create=False))
        except FileNotFoundError:
            yield
            try:
                target.lstat()
            except FileNotFoundError:
                return
            except OSError as exc:
                msg = f"{target} cannot be checked after format validation: {failure(exc)}"
                raise StoreError(msg) from exc
            msg = f"{target} appeared during format validation"
            raise StoreError(msg) from None
        try:
            image = fd_tree.stat_at(fd, MARKER)
            text = fd_tree.read_at(fd, MARKER)
            if text is not None:
                format_marker.supported_format(text)
        except (OSError, UnicodeError) as exc:
            msg = f"{target / MARKER} is unreadable: {failure(exc)}"
            raise StoreError(msg) from exc
        except StoreError as exc:
            msg = f"{target / MARKER}: {exc}"
            raise StoreError(msg) from exc
        yield
        if not fd_tree.same_image_at(fd, MARKER, image):
            msg = f"{target / MARKER} changed during format validation"
            raise StoreError(msg)


def check_home(target: Path) -> None:
    """Validate a present home marker without creating or changing it."""
    with observe_home(target):
        pass


def _init_home(target: Path) -> None:
    """Create the normal home folder and its marker, keeping an existing supported format."""
    with _home_directory(target, create=True) as fd:
        try:
            format_marker.ensure_home(fd)
        except StoreError as exc:
            msg = f"{target / MARKER}: {exc}"
            raise type(exc)(msg) from exc


def located(cwd: Path) -> Path:
    """Open or initialize the clone's home store. Never copy or move clone state."""
    folder = clone_dir(cwd)
    folder.mkdir(mode=0o700, exist_ok=True)
    folder_fd = _pin(folder)
    try:
        marker = check_clone(folder, folder_fd, _clone_id_at(folder, folder_fd))
        pid = _ensure_at(folder, folder_fd)
        target = home(pid)

        def recheck() -> None:
            _same_folder(folder, folder_fd)
            if check_clone(folder, folder_fd, pid) != marker:
                msg = f"{folder / MARKER} changed during store opening; the marker was kept"
                raise StoreError(msg)

        recheck()
        _init_home(target)
        if marker is not None and marker != STORE_FORMAT:
            fd_tree.write_at(folder_fd, MARKER, f"{STORE_FORMAT}\n", before_replace=recheck)
        return target
    finally:
        os.close(folder_fd)
