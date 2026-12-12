"""Stable-HEAD landing proofs and authority reads, including an ordinary pull that stops in a conflicting rebase.

The public save, Finish and read paths use disposable remotes and clones under tmp_path. Injected races move the owner's
HEAD or start a rebase marker during collection and blocking probes; failed rebase probes remain unknown. Every Git
mutation targets a path under tmp_path.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, snapshot, write
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.state_store import (
    decision_cache,
    decision_store,
)
from owlbear_delivery_next.state_store.decision_store import DecisionsUnavailable, save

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


def inside_tmp(path: Path, tmp_path: Path) -> Path:
    """Every Git mutation in this module targets a disposable repository under the test's tmp_path."""
    assert path.resolve().is_relative_to(tmp_path.resolve()), f"{path} is outside {tmp_path}"
    return path


def make() -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**fields)


def owner_commit(root: Path, text: str) -> str:
    """An owner commit that is not pushed: the batch's head once the batch begins."""
    (root / OWNER).write_text(text)
    git(root, "add", OWNER)
    git(root, "commit", "-q", "-m", "owner: notes")
    return git(root, "rev-parse", "HEAD")


def tree_bytes(root: Path) -> dict[str, bytes]:
    files = (p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def checkout_state(shared: DataRepo) -> tuple:
    """HEAD, index, rebase metadata and files, none of which an ordinary reader may change."""
    admin = shared.root / git(shared.root, "rev-parse", "--absolute-git-dir")
    rebases = {name: tree_bytes(admin / name) for name in ("rebase-merge", "rebase-apply") if (admin / name).exists()}
    return git(shared.root, "rev-parse", "HEAD"), (admin / "index").read_bytes(), rebases, tree_bytes(shared.root)


@pytest.fixture
def readable(shared_repo, seed_once) -> DataRepo:
    shared = DataRepo(shared_repo[0])

    def seed() -> None:
        assert save(shared, make(), expected_revision=None, message="decisions: seed").published

    seed_once("stable-head", seed)
    return shared


@pytest.fixture
def conflicting_replacement(readable, shared_repo, tmp_path) -> tuple[DataRepo, Decision, Decision]:
    shared, remote = readable, shared_repo[1]
    old = decision_store.load(shared, PROJECT).snapshot.entries[0].decision
    second = inside_tmp(tmp_path / "second", tmp_path)
    git(tmp_path, "clone", "-q", str(remote), str(second))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(second, "config", key, value)
    successor = make().model_copy(
        update={"statement": "Notes live in PostgreSQL.", "links": (Link(type=LinkType.REPLACES, target=old.id),)}
    )
    write(old.model_copy(update={"state": State.REPLACED}), shared.root / PROJECT, old.revision)
    write(successor, shared.root / PROJECT, None)
    git(shared.root, "add", "--", f"{PROJECT}/decisions")
    git(shared.root, "commit", "-q", "-m", "decisions: complete replacement")
    seen = snapshot(shared.root, PROJECT)
    assert seen.complete
    assert not seen.findings
    assert seen.active(successor.id)
    assert not seen.active(old.id)
    write(
        old.model_copy(update={"rationale": "The remote owner edited the predecessor."}), second / PROJECT, old.revision
    )
    git(second, "add", "--", f"{PROJECT}/decisions")
    git(second, "commit", "-q", "-m", "decisions: edit predecessor")
    git(second, "push", "-q")
    return shared, old, successor


def test_a_conflicting_ordinary_pull_keeps_the_committed_rules_readable(conflicting_replacement) -> None:
    shared, old, successor = conflicting_replacement
    head, _, rebases, files = checkout_state(shared)
    index = git(shared.root, "ls-files", "--stage")

    assert "the rebase was undone" in shared.pull()
    assert not shared.rebasing()
    seen = decision_store.load(shared, PROJECT).snapshot
    assert seen.complete
    assert not seen.findings
    assert not seen.active(old.id)
    assert seen.active(successor.id)
    after, _, remaining_rebases, remaining_files = checkout_state(shared)
    assert (after, remaining_rebases, remaining_files) == (head, rebases, files)
    assert git(shared.root, "ls-files", "--stage") == index


@pytest.mark.parametrize(
    ("project", "reader"),
    [("", decision_store.load), (PROJECT, decision_store.load)],
    ids=["global", "project"],
)
def test_both_readers_keep_healthy_authority(readable, reader, project) -> None:
    seen = reader(readable, project)
    if isinstance(seen, decision_store.DataView):
        assert seen.commit == git(readable.root, "rev-parse", "HEAD")
        seen = seen.snapshot
    assert seen.complete
    assert not seen.findings
    assert len(seen.entries) == bool(project)
    assert all(seen.active(entry.decision.id) for entry in seen.entries)


@pytest.mark.parametrize(
    ("warmth", "marker", "when", "reader"),
    [  # a marker before the read refuses before any cache use, so warmth matters only during collection
        ("cold", "rebase-merge", "before", decision_store.load),
        ("cold", "rebase-apply", "before", decision_store.load),
        ("cold", "rebase-merge", "during", decision_store.load),
        ("cold", "rebase-apply", "during", decision_store.load),
        ("warm", "rebase-merge", "during", decision_store.load),
        ("warm", "rebase-apply", "during", decision_store.load),
    ],
    ids=[
        "cold-merge-before-load",
        "cold-apply-before-load",
        "cold-merge-during-load",
        "cold-apply-during-load",
        "warm-merge-during-load",
        "warm-apply-during-load",
    ],
    indirect=["warmth"],
)
def test_an_active_rebase_before_or_during_collection_refuses_both_readers(
    readable, warmth, marker, when, reader
) -> None:
    shared, project = readable, PROJECT
    warmth.ready(shared, project)
    path = shared.root / git(shared.root, "rev-parse", "--git-path", marker)
    held = []

    def started() -> None:
        path.mkdir()
        held.append(checkout_state(shared))

    def during(target, name):  # a kept snapshot is never parsed: the marker begins at its fingerprint instead
        real = getattr(target, name)

        def collect(root, project):
            seen = real(root, project)
            started()
            return seen

        warmth.monkeypatch.setattr(target, name, collect)

    if when == "before":
        started()
    else:
        during(*((decision_cache, "fingerprint") if warmth.warm else (decision_store, "snapshot")))

    with pytest.raises(DecisionsUnavailable, match="rebase"):
        reader(shared, project)

    assert len(held) == 1
    assert checkout_state(shared) == held[0]  # HEAD is unchanged even when the marker began during collection
    assert warmth.parses == ([] if when == "before" else warmth.collected(project))


@pytest.mark.parametrize(
    ("warmth", "when", "reader"),
    [  # the first probe fails before any cache use, so warmth matters only after collection
        ("cold", 1, decision_store.load),
        ("cold", 2, decision_store.load),
        ("warm", 2, decision_store.load),
    ],
    ids=["cold-before-load", "cold-after_collection-load", "warm-after_collection-load"],
    indirect=["warmth"],
)
def test_an_unknown_rebase_at_either_probe_refuses_both_readers(
    readable, warmth, failing_rebase_probe, when, reader
) -> None:
    warmth.ready(readable, PROJECT)
    calls = failing_rebase_probe.arm(lambda n: n == when)
    before = checkout_state(readable)
    with pytest.raises(DecisionsUnavailable) as raised:
        reader(readable, PROJECT)
    first = "a rebase is active or unknown, so the decisions are unavailable; resolve it in Git first"
    later = "the decisions or rebase state changed while they were read, so they are not settled; read them again"
    said = failing_rebase_probe.said(readable.root)
    assert (str(raised.value), raised.value.action) == (
        (f"{first}: {said}", decision_store.REPAIR) if when == 1 else (f"{later}: {said}", decision_store.READ)
    )
    assert len(calls) == when
    assert checkout_state(readable) == before
    assert warmth.parses == ([] if when == 1 else warmth.collected(PROJECT))


def test_terminal_head_check_follows_the_rebase_probe(readable, warmth) -> None:
    warmth.ready(readable, PROJECT)
    real, calls, moved = DataRepo.rebasing, [], []

    def checked(shared, *args, **kwargs):
        result = real(shared, *args, **kwargs)
        calls.append(shared.root)
        if len(calls) == 2:
            owner_commit(shared.root, "owner moved HEAD during the rebase probe\n")
            moved.append(checkout_state(shared))
        return result

    warmth.monkeypatch.setattr(DataRepo, "rebasing", checked)
    got = decision_store.load(readable, PROJECT)
    assert got.commit == git(readable.root, "rev-parse", "HEAD")
    assert len(moved) == 1
    assert checkout_state(readable) == moved[0]
    assert warmth.parses == [*warmth.collected(PROJECT), PROJECT]
