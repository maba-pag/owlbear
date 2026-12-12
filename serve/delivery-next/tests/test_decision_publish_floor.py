"""Save admission distinguishes an active rebase from an idle detached checkout."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from owlbear_decisions import Decision as Rule
from owlbear_decisions import Origin, Scope, State, new_id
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
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/checkout/clone/commit argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def checkout(path: Path, remote: Path) -> DataRepo:
    git(path.parent, "clone", "-q", str(remote), str(path))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(path, "config", key, value)
    return DataRepo(path)


def owner_commit(root: Path, text: str) -> str:
    """An unpublished owner commit in the local checkout."""
    (root / OWNER).write_text(text)
    git(root, "add", OWNER)
    git(root, "commit", "-q", "-m", "owner: notes")
    return git(root, "rev-parse", "HEAD")


def make(**changes) -> Rule:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Rule(**{**fields, **changes})


def tree_bytes(root: Path) -> dict[str, bytes]:
    files = (p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def recorded_git(monkeypatch) -> list[str]:
    """Every Git subcommand the public writers run from here on."""
    commands: list[str] = []
    real_git = DataRepo.git

    def recording(self, *args, **kwargs):
        commands.append(args[0] if args else "")
        return real_git(self, *args, **kwargs)

    monkeypatch.setattr(DataRepo, "git", recording)
    return commands


@pytest.mark.parametrize("active", [True, False], ids=["paused-rebase", "idle-detached"])
def test_rebase_admission_distinguishes_detached_head_from_active_operation(shared_repo, monkeypatch, active) -> None:
    root, _ = shared_repo
    owner_commit(root, "owner words\n")
    if not active:
        git(root, "checkout", "-q", "--detach")
        assert not (root / ".git" / "rebase-merge").exists()
        assert DataRepo(root).rebasing() is False
        return
    paused = subprocess.run(  # noqa: S603 - Fixed rebase --exec false HEAD~1 argv deliberately pauses the fixture rebase; no shell=True.
        [resolve_git_executable(), "rebase", "--exec", "false", "HEAD~1"], cwd=root, check=False, capture_output=True
    )
    assert paused.returncode != 0
    assert (root / ".git" / "rebase-merge").is_dir()
    assert DataRepo(root).rebasing() is True
    shared = DataRepo(root)
    head, before = git(root, "rev-parse", "HEAD"), tree_bytes(root)
    commands = recorded_git(monkeypatch)

    receipt = save(shared, make(), expected_revision=None, message="decisions: notes")

    assert not receipt.saved
    assert "rebase is in progress" in receipt.notice
    assert "nothing was written" in receipt.notice
    assert not {"fetch", "push", "pull", "rebase", "commit", "rebase --abort"} & set(commands)
    assert git(root, "rev-parse", "HEAD") == head
    assert tree_bytes(root) == before
    assert (root / OWNER).read_text() == "owner words\n"
    assert (root / ".git" / "rebase-merge").is_dir()
