"""A rejected decision push catches up without losing existing history; dirty divergence refuses safely."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from owlbear_decisions import Decision, Origin, Scope, State, new_id
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.state_store.decision_store import save

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"
OWNER = "notes.txt"


def git(cwd: Path, *args: str) -> str:
    if (cwd / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def is_ancestor(root: Path, older: str, newer: str) -> bool:
    ran = subprocess.run(  # noqa: S603 - Fixture Git merge-base argv with newer/older operands; no shell.
        [resolve_git_executable(), "merge-base", "--is-ancestor", older, newer], cwd=root, check=False
    )
    return ran.returncode == 0


def checkout(path: Path, remote: Path) -> DataRepo:
    git(path.parent, "clone", "-q", str(remote), str(path))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(path, "config", key, value)
    return DataRepo(path)


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def owner_commit(root: Path, text: str) -> str:
    """An unpublished owner commit in the local checkout."""
    (root / OWNER).write_text(text)
    git(root, "add", OWNER)
    git(root, "commit", "-q", "-m", "owner: notes")
    return git(root, "rev-parse", "HEAD")


def tree_bytes(root: Path) -> dict[str, bytes]:
    files = (p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


@pytest.mark.parametrize("dirty", [False, True], ids=["rejected-push", "dirty-divergence"])
def test_publication_floor_preserves_owner_history_or_refuses_dirty_divergence(
    shared_repo, tmp_path, monkeypatch, dirty
) -> None:
    root, remote = shared_repo
    owner = owner_commit(root, "owner words\n")
    other = checkout(tmp_path / "other", remote)
    if dirty:
        (root / OWNER).write_text("owner edit not committed\n")
        (other.root / "rewritten.txt").write_text("rewritten\n")
        git(other.root, "add", "rewritten.txt")
        git(other.root, "commit", "-q", "-m", "rewritten")
        git(other.root, "push", "-q", "origin", "HEAD:main")
        before, published = tree_bytes(root), git(remote, "rev-parse", "main")
        shared = DataRepo(root)
        receipt = save(shared, make(), expected_revision=None, message="decisions: notes")
        assert not receipt.saved
        assert tree_bytes(root) == before
        assert git(root, "rev-parse", "HEAD") == owner
        assert git(remote, "rev-parse", "main") == published
        return
    real_commit, moved = DataRepo.commit, []

    def move_remote_first(self, paths, message, until=None):
        if not moved:  # another checkout pushes after catch-up and before the push
            moved.append(True)
            (other.root / "elsewhere.txt").write_text("other\n")
            git(other.root, "add", "elsewhere.txt")
            git(other.root, "commit", "-q", "-m", "elsewhere")
            git(other.root, "push", "-q", "origin", "HEAD")
        return real_commit(self, paths, message, until)

    monkeypatch.setattr(DataRepo, "commit", move_remote_first)
    said = save(DataRepo(root), make(), expected_revision=None, message="decisions: notes")

    assert moved == [True]
    assert (said.saved, said.committed, said.published) == (True, True, True), said.notice
    assert git(root, "log", "--format=%s").splitlines().count(git(root, "show", "-s", "--format=%s", owner)) == 1
    assert (root / OWNER).read_text() == "owner words\n"
    assert git(root, "rev-parse", "HEAD") == git(remote, "rev-parse", "main")
    assert git(root, "status", "--porcelain") == ""
