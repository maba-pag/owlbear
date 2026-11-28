"""Validate the authoritative home store's format and create a missing marker without replacing an existing one."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING

from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.state_store import fd_tree
from owlbear_delivery_next.state_store.database import MARKER, STORE_FORMAT, FormatTooNewError, StoreError

if TYPE_CHECKING:
    from pathlib import Path


def supported_format(text: object) -> int:
    """A format marker this runtime opens: an ASCII integer from 1 through STORE_FORMAT; anything else is refused.

    A newer format raises FormatTooNewError, so the stop tells the owner to upgrade rather than to restore.
    """
    digits = text.strip() if isinstance(text, str) else ""
    if not (digits.isascii() and digits.isdigit()):
        msg = f"format marker {text!r} is not a supported store format: refusing it; nothing was changed"
        raise StoreError(msg)
    try:
        value = int(digits)
    except ValueError as exc:
        msg = "format marker is not a readable integer: refusing it; nothing was changed"
        raise StoreError(msg) from exc
    if value > STORE_FORMAT:
        msg = f"store format {value} is newer than {STORE_FORMAT}"
        raise FormatTooNewError(msg)
    if value < 1:
        msg = f"format {value} is not a supported store format (1 to {STORE_FORMAT}): refusing it"
        raise StoreError(msg)
    return value


def check_home(folder: Path) -> None:
    """Validate a present home marker without creating or changing it."""
    path = folder / MARKER
    try:
        fd = os.open(folder, fd_tree.DIR_FLAGS)
    except FileNotFoundError:
        return
    except OSError as exc:
        msg = f"{folder} cannot be opened as a directory: {failure(exc)}"
        raise StoreError(msg) from exc
    try:
        text = fd_tree.read_at(fd, MARKER)
        if text is not None:
            supported_format(text)
        same = os.path.samestat(folder.lstat(), os.fstat(fd))
    except (OSError, UnicodeError) as exc:
        msg = f"{path} is unreadable: {failure(exc)}"
        raise StoreError(msg) from exc
    except StoreError as exc:
        msg = f"{path}: {exc}"
        raise StoreError(msg) from exc
    finally:
        os.close(fd)
    if not same:
        msg = f"{folder} was replaced during format validation"
        raise StoreError(msg)


def ensure_home(tfd: int) -> None:
    """Keep and sync a supported marker; exclusively create the current format when absent.

    A collision adopts only a supported regular file, never replacing or unlinking the entry. Reads are no-follow
    and non-blocking; the file and folder are synced before admission, then the marker is checked again.
    """
    try:
        text = fd_tree.read_at(tfd, MARKER)
    except (OSError, UnicodeError) as exc:
        msg = f"the format marker is unreadable: {exc}"
        raise StoreError(msg) from exc
    if text is None:
        with contextlib.suppress(FileExistsError):
            fd_tree.create_at(tfd, MARKER, f"{STORE_FORMAT}\n")
    else:
        supported_format(text)
    _durable_marker(tfd)


def _durable_marker(tfd: int) -> None:
    """Sync the supported regular marker actually read, then refuse if its name or bytes changed during the sync.

    The raw descriptor stays owned until finally, including when its file-object handover fails.
    """
    try:
        fd = fd_tree.open_file(tfd, MARKER)
        try:
            with os.fdopen(fd, "rb", closefd=False) as marker:
                held = fd_tree.ident(os.fstat(marker.fileno()))
                text = marker.read().decode()
                supported_format(text)
                os.fsync(marker.fileno())
                os.fsync(tfd)
                current = fd_tree.read_at(tfd, MARKER)
                if current is not None:
                    supported_format(current)
                now = fd_tree.stat_at(tfd, MARKER)
                if current != text or now is None or fd_tree.ident(now) != held:
                    msg = "the format marker changed while it was made durable"
                    raise StoreError(msg)
        finally:
            os.close(fd)
    except (OSError, UnicodeError) as exc:
        msg = f"the format marker could not be made durable ({exc}); it is kept"
        raise StoreError(msg) from exc
