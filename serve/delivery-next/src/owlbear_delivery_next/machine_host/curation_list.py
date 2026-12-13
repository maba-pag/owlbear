"""Choose stored lessons to check and detect whether a merge calls for curation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_memory import MemoryState, has_seen_line

from owlbear_delivery_next.change_flow import worktree

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from owlbear_memory import MemoryEntry

    from owlbear_delivery_next.state_store.curation_runs import FolderRun

LIMIT = 20
STORED = {MemoryState.CURATED, MemoryState.APPROVED}


def names_path(content: str, paths: Sequence[str]) -> bool:
    """Whether a changed repository path appears in the lesson's content."""
    return any(path in content for path in paths)


def again(entries: list[MemoryEntry], prior: FolderRun, repo: Path, commit: str) -> list[str]:
    """Return all stored lessons to check, before limiting the list given to the curator."""
    stored = {e.id: e for e in entries if e.state in STORED}
    if not prior.source:
        return [e.id for e in sorted(stored.values(), key=lambda e: e.updated_at) if not has_seen_line(e.content)]
    paths = worktree.between(repo, prior.source, commit)
    changed = [e.id for e in stored.values() if names_path(e.content, paths)]
    return list(dict.fromkeys([*changed, *(eid for eid in prior.backlog if eid in stored)]))


def due(entries: list[MemoryEntry], prior: FolderRun, repo: Path, merged: str) -> bool:
    """Whether a pending revision is new, or the merged head changes a file an eligible lesson names.

    A merged head this clone does not hold makes a folder with an eligible lesson due: its paths cannot be told.
    """
    if any(e.state == MemoryState.PENDING and prior.seen.get(e.id) != e.revision for e in entries):
        return True
    if not prior.source or not merged:
        return False
    eligible = [e for e in entries if e.state in STORED | {MemoryState.PENDING}]
    if not worktree.known(repo, merged):  # another clone of the project merged it: the run's own diff finds the files
        return bool(eligible)
    paths = worktree.between(repo, prior.source, merged)
    return any(names_path(e.content, paths) for e in eligible)
