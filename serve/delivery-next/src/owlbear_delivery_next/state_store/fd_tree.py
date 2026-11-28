"""Read and publish store metadata relative to a pinned directory."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from typing import TYPE_CHECKING

from owlbear_delivery_next.state_store.database import FormatTooNewError, StoreError

if TYPE_CHECKING:
    from collections.abc import Callable

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW
QUARANTINE = ".retired-"  # where an entry whose write or check failed is kept, under a name no one else chooses


def stat_at(dfd: int, name: str) -> os.stat_result | None:
    """What *name* is under *dfd*, a link itself never followed; None when there is nothing."""
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def write_at(dfd: int, name: str, text: str, *, before_replace: Callable[[], None] | None = None) -> None:
    """Replace file *name* under *dfd* with *text*: a synced temporary entry renamed over it, then the folder synced.

    The temporary name is new and created exclusively, so no existing entry, link included, is written through.
    A failed write keeps whatever sits at the temporary name under a quarantine name and never unlinks it by name.
    *before_replace*, when supplied, must still admit the replacement after the temporary file is durable.

    Raises:
        StoreError: The file could not be written or renamed; the temporary entry is kept and named.
    """
    tmp = f".tmp-{name}-{secrets.token_hex(8)}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    except OSError as exc:
        msg = f"{name} cannot be written ({exc.strerror}): nothing was written"
        raise StoreError(msg) from exc
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as fh:
                fh.write(text.encode())
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.close(fd)
        if before_replace is not None:
            before_replace()
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except (OSError, ValueError, StoreError) as exc:
        kept = keep_entry(dfd, tmp)
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        msg = f"{name} could not be written ({detail}): {kept} was kept; move it away, then start again"
        error = FormatTooNewError if isinstance(exc, FormatTooNewError) else StoreError
        raise error(msg) from exc
    os.fsync(dfd)


def create_at(dfd: int, name: str, text: str) -> None:
    """Create file *name* under *dfd* exclusively with *text*, then sync the file and the folder.

    An existing entry, link included, is never followed or replaced: it raises FileExistsError and nothing is
    written. A write that fails after the name is created leaves that entry in place, never unlinked by name,
    and raises StoreError. The raw descriptor stays owned until finally, even if its file-object handover fails.

    Raises:
        FileExistsError: *name* already exists.
        StoreError: The file could not be created, or was not finished; what is there is kept.
    """
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    except FileExistsError:
        raise
    except OSError as exc:
        msg = f"{name} cannot be created ({exc.strerror}): nothing was written"
        raise StoreError(msg) from exc
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as fh:
                fh.write(text.encode())
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.close(fd)
        os.fsync(dfd)
    except OSError as exc:
        msg = f"{name} was not finished ({exc.strerror}): it was left in place; move it away, then start again"
        raise StoreError(msg) from exc


def keep_entry(dfd: int, name: str) -> str:
    """Rename entry *name* under *dfd* to a fresh quarantine name, synced in its folder, and return that name.

    Nothing is unlinked: whatever sits at *name*, owned or foreign, keeps its bytes under the quarantine name.
    """
    held = f"{QUARANTINE}{secrets.token_hex(8)}"
    os.rename(name, held, src_dir_fd=dfd, dst_dir_fd=dfd)
    os.fsync(dfd)
    return held


def open_file(dfd: int, name: str) -> int:
    """Open regular file *name* under *dfd* for reading; a FIFO, device or other entry is refused, never waited on.

    The open is non-blocking and the type is checked on the descriptor, so an entry swapped to a FIFO after a
    stat still cannot block the open or be read.

    Raises:
        StoreError: The entry is not a regular file; nothing was read or removed.
    """
    fd = os.open(name, FILE_FLAGS | os.O_NONBLOCK, dir_fd=dfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        msg = f"{name} is not a regular file: refusing to read it; nothing was removed"
        raise StoreError(msg)
    return fd


def _same_entry_image(before: os.stat_result, after: os.stat_result | None) -> bool:
    if after is None:
        return False
    # A read may update atime; only mutation-sensitive metadata belongs in this witness.
    stamp = before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns
    return os.path.samestat(before, after) and stamp == (
        after.st_mode,
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    )


def _same_file_image(dfd: int, name: str, fd: int, before: os.stat_result) -> bool:
    after = os.fstat(fd)
    return _same_entry_image(before, after) and _same_entry_image(after, stat_at(dfd, name))


def same_entry_image(before: os.stat_result, after: os.stat_result | None) -> bool:
    """Compare two named entry observations with the same mutation-sensitive contract as held reads."""
    return _same_entry_image(before, after)


def same_image_at(dfd: int, name: str, before: os.stat_result | None) -> bool:
    """Whether a named entry retains a previously observed image, without another content read."""
    after = stat_at(dfd, name)
    return after is None if before is None else _same_entry_image(before, after)


def read_at(dfd: int, name: str) -> str | None:
    """The stable text of regular file *name*, or None only when absent at open; changed entries raise OSError."""
    try:
        fd = os.open(name, FILE_FLAGS | os.O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError(errno.EINVAL, f"{name} is not a regular file")
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        if not _same_file_image(dfd, name, fd, before):
            raise OSError(errno.ESTALE, f"{name} changed while it was read")
        return b"".join(chunks).decode()
    finally:
        os.close(fd)


def ident(st: os.stat_result) -> list[int]:
    """A folder's identity: its device and inode."""
    return [st.st_dev, st.st_ino]
