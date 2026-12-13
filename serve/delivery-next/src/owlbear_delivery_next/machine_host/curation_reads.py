"""Snapshots of a memory folder and current read diagnostics, separate from curation's run history."""

from __future__ import annotations

from stat import S_ISDIR, S_ISLNK
from typing import TYPE_CHECKING

from owlbear_memory import MemoryEntry, MemoryState, selection

from owlbear_delivery_next.git.command_failure import failure

if TYPE_CHECKING:
    from pathlib import Path


def folders(root: Path, *, include_invalid: bool = False) -> list[str]:
    """Nonlinked project memory paths; the page also reports existing paths of the wrong type."""
    own = []
    for project in root.iterdir():
        if project.name == "memory" or project.name.startswith("."):
            continue
        try:
            if not S_ISDIR(project.lstat().st_mode):
                continue
            mode = (project / "memory").lstat().st_mode
        except FileNotFoundError:
            continue
        if not S_ISLNK(mode) and (include_invalid or S_ISDIR(mode)):
            own.append(project.name)
    return sorted(own)


def pending(store: Path, *, read_errors: dict[str, str] | None = None) -> list[MemoryEntry]:
    """Keep the readable pending entries; a current page read also reports skipped files."""
    return [entry for entry in entries(store, read_errors=read_errors) if entry.state == MemoryState.PENDING]


def entries(store: Path, *, read_errors: dict[str, str] | None = None) -> list[MemoryEntry]:
    """Read the folder once; optionally collect diagnostics for the page."""
    try:
        read = selection.stored(store)
    except (OSError, ValueError) as exc:
        if read_errors is None:
            raise
        read_errors[str(store)] = failure(exc)
        return []
    if read_errors is not None:
        read_errors.update(read.read_errors)
    return read.entries
