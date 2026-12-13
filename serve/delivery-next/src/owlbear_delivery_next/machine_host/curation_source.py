"""The registered project whose default branch a memory run checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_flow import worktree
from owlbear_delivery_next.workflow_steps import engine

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.git.access import Access


@dataclass(frozen=True)
class Source:
    """A project's clone, default branch and account to use for the fetch."""

    repo: Path
    branch: str
    access: Callable[[], Access]

    def fetch(self) -> str:
        """Fetch the default branch and pin its remote-tracking commit."""
        engine.fetch(self.repo, self.branch, self.access())
        return worktree.git(self.repo, "rev-parse", f"refs/remotes/origin/{self.branch}").strip()
