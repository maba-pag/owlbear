"""Decisions in the shared data repository: load, save receipts, two checkouts at once (TD-419 slice 3)."""

from __future__ import annotations

import subprocess
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from owlbear_decisions import Decision, DecisionError, Link, LinkType, Origin, Scope, State, new_id, snapshot, write
from owlbear_decisions.snapshot import Snapshot
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo, DataRepoError
from owlbear_delivery_next.state_store import (
    decision_actions,
    decision_cache,
    decision_store,
)
from owlbear_delivery_next.state_store.decision_store import (
    READ,
    SET_UP_PROJECT,
    DecisionsUnavailable,
    load,
    refresh,
    save,
)

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"


def git(cwd: Path, *args: str) -> str:
    if (cwd / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def checkout(path: Path, remote: Path | None = None) -> DataRepo:
    """A data repository checkout with one commit: a clone of *remote*, or a repository with no remote."""
    if remote is None:
        git(path.parent, "init", "-q", "-b", "main", str(path))
    else:
        git(path.parent, "clone", "-q", str(remote), str(path))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(path, "config", key, value)
    if remote is None:
        git(path, "commit", "-q", "--allow-empty", "-m", "start")
    return DataRepo(path)


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def replacing(old: Decision, **changes) -> Decision:
    return make(links=(Link(type=LinkType.REPLACES, target=old.id),), **changes)


def flagged(decision: Decision) -> Decision:
    return decision.model_copy(update={"conflict": True})


def set_up(shared: DataRepo) -> DataRepo:
    shared.claim(PROJECT, "github.com/acme/shop-site")
    return shared


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    return DataRepo(shared_repo[0])


def held(shared: DataRepo, remote: Path, path: Path) -> tuple[Decision, DataRepo]:
    """A published decision, and a second checkout of the remote cloned after it."""
    decision = make(rationale="First line.\n\nSecond line.\n\nThird line.")
    assert save(shared, decision, expected_revision=None, message="decisions: held").published
    return decision, checkout(path, remote)


@pytest.mark.parametrize(
    "kind", ["missing", "project", "plain", "head", "access", "decisions", f"{PROJECT}/decisions", PROJECT]
)
def test_authority_requires_a_readable_checkout_and_project(shared, tmp_path, kind) -> None:
    if kind == "missing":
        with pytest.raises(DecisionsUnavailable, match="no shared data repository"):
            load(None, PROJECT)
        with pytest.raises(DecisionsUnavailable, match="no shared data repository"):
            save(None, make(), expected_revision=None, message="m")
    elif kind == "project":
        with pytest.raises(DecisionsUnavailable, match="has no folder") as raised:
            load(shared, PROJECT)
        assert raised.value.action == SET_UP_PROJECT
        assert load(set_up(shared), PROJECT).snapshot.entries == ()
    elif kind in {"plain", "head"}:
        if kind == "plain":
            plain = tmp_path / "plain"
            plain.mkdir()
            shared = DataRepo(plain)
        else:
            (shared.root / ".git" / "HEAD").write_text("garbage\n")
        with pytest.raises(DecisionsUnavailable, match="Git cannot read") as raised:
            load(shared, PROJECT)
        if kind == "head":
            assert raised.value.stop(AT).kind == "state"
    elif kind == "access":
        root = shared.root
        root.parent.chmod(0)
        try:
            with pytest.raises(DecisionsUnavailable) as raised:
                load(shared, PROJECT)
        finally:
            root.parent.chmod(0o755)
        cause = raised.value.__cause__
        assert str(raised.value) == f"the shared data repository {root} cannot be read: {type(cause).__name__}: {cause}"
    else:
        if kind != PROJECT:
            set_up(shared)
        (shared.root / kind).write_text("not a folder\n")
        with pytest.raises(DecisionsUnavailable, match="not a folder") as raised:
            load(shared, PROJECT)
        assert raised.value.action == READ


@pytest.mark.parametrize("site", ["folder", "files", "save", "every", "unusable"])
def test_decision_read_and_write_adapters_preserve_complete_failure_details(
    shared, monkeypatch, whole_error, site
) -> None:
    root, decision = shared.root, make()
    if site == "unusable":
        folder = root / PROJECT / "decisions"
        folder.mkdir(parents=True)
        for n in range(4):
            (folder / f"{make().id}.md").write_text(f"nothing {n}\n")
        bad = snapshot(root, PROJECT).unreadable
        named = "; ".join(f"{f.path}: {f.message}" for f in bad)
        with pytest.raises(DecisionsUnavailable) as refused:
            load(shared, PROJECT)
        assert (len(bad), str(refused.value)) == (
            4,
            f"4 file(s) among the decisions of {PROJECT} cannot be used: {named}",
        )
        return
    if site == "every":

        def unreadable(_layers: object) -> None:
            raise OSError(whole_error)

        monkeypatch.setattr(decision_actions, "read_layers", unreadable)
        with pytest.raises(DecisionsUnavailable) as refused:
            decision_actions.every(shared)
        assert str(refused.value) == f"the decisions in {root} cannot be read: OSError: {whole_error}"
        return
    write(decision, set_up(shared).root / PROJECT)
    decision_cache.clear()

    def refused(*_args: object, **_kwargs: object) -> None:
        raise OSError(whole_error)

    patched = {"folder": "kind", "files": "snapshot", "save": "_save_all"}[site]
    monkeypatch.setattr(decision_store, patched, refused)
    act = {
        "save": lambda: decision_store.save_all(shared, [(decision, decision.revision)], message="m"),
    }.get(site, lambda: load(shared, PROJECT))
    with pytest.raises(DecisionsUnavailable) as raised:
        act()
    where = {
        "folder": f"{root / PROJECT} cannot be read",
        "files": f"the decisions in {root} cannot be read",
        "save": f"{decision.id} could not be written in {root}",
    }[site]
    assert str(raised.value) == f"{where}: OSError: {whole_error}"


@pytest.mark.parametrize("broken", ["invalid", "unreadable", f"{PROJECT}/decisions", PROJECT])
def test_unreadable_files_never_lend_partial_authority(shared, broken) -> None:
    kept, bad = make(), make()
    for decision in (kept, bad):
        write(decision, set_up(shared).root / PROJECT)
    if broken in {PROJECT, f"{PROJECT}/decisions"}:
        folder = shared.root / broken
        folder.chmod(0)
        try:
            with pytest.raises(DecisionsUnavailable, match="cannot be read"):
                load(shared, PROJECT)
        finally:
            folder.chmod(0o755)
        return
    path = shared.root / PROJECT / "decisions" / f"{bad.id}.md"
    if broken == "invalid":
        path.write_text("nothing\n")
    else:
        path.chmod(0)
    try:
        with pytest.raises(DecisionsUnavailable, match=f"{bad.id}.md: ") as raised:
            load(shared, PROJECT)
        assert raised.value.action == READ
        seen = snapshot(shared.root, PROJECT)  # the diagnostic view keeps what it could not use
        assert [e.decision.id for e in seen.entries] == [kept.id]
        assert ([f.rule for f in seen.findings], seen.complete) == (["schema"], False)
        assert load(shared, "").snapshot.complete  # this project's file does not stop the Global view
    finally:
        path.chmod(0o644)


def test_a_failed_push_is_saved_and_committed_but_not_published(tmp_path) -> None:
    local = checkout(tmp_path / "local")
    said = save(local, make(), expected_revision=None, message="decisions: notes")
    assert (said.saved, said.committed, said.published, said.active) == (True, True, False, True)
    assert "push" in said.notice


EDITED = "First line.\n\nSecond line.\n\nThird line, edited."


@pytest.mark.parametrize("moved", ["before", "during"])
def test_a_save_of_several_files_writes_all_or_none(shared_repo, shared, tmp_path, monkeypatch, moved) -> None:
    decision, second = held(shared, shared_repo[1], tmp_path / "second")
    withdrawn = decision.model_copy(update={"state": State.WITHDRAWN})
    assert save(shared, withdrawn, expected_revision=decision.revision, message="decisions: withdrawn").published
    if moved == "during":  # a rejected push retains the unpublished local commit
        monkeypatch.setattr(decision_store, "_catch_up", lambda *_: ("", False))
    successor = replacing(decision)
    retired = decision.model_copy(update={"state": State.REPLACED})

    said = decision_store.save_all(
        second, [(successor, None), (retired, decision.revision)], message="decisions: replace"
    )

    assert git(second.root, "status", "--porcelain", "--untracked-files=all") == ""
    seen = load(second, PROJECT).snapshot
    if moved == "before":
        assert [(r.id, r.saved, r.committed, r.published, r.active) for r in said] == [
            (successor.id, False, False, False, False), (decision.id, False, False, False, False)]  # fmt: skip
        assert git(second.root, "rev-parse", "HEAD") == git(shared_repo[1], "rev-parse", "main")
        assert [e.decision for e in seen.entries] == [withdrawn]
    else:
        assert [(r.id, r.saved, r.committed, r.published, r.active) for r in said] == [
            (successor.id, True, True, False, True), (decision.id, True, True, False, False)]  # fmt: skip
        assert all("the rebase was undone" in r.notice for r in said)
        assert git(second.root, "log", "-1", "--format=%s") == "decisions: replace"
        assert git(second.root, "rev-parse", "HEAD") != git(shared_repo[1], "rev-parse", "main")
        assert {e.decision.revision for e in seen.entries} == {successor.revision, retired.revision}


def test_a_write_that_fails_midway_stashes_every_file_of_the_batch(shared, monkeypatch) -> None:
    decision = make()
    assert save(set_up(shared), decision, expected_revision=None, message="m").published
    real, calls = decision_store.write, []

    def failing(d, folder, expected, **options):
        calls.append(d.id)
        if len(calls) == 2:
            real(d, folder, expected, **options)  # the rename lands, then the fsync fails
            raise OSError(5, "I/O error")
        return real(d, folder, expected, **options)

    monkeypatch.setattr(decision_store, "write", failing)
    successor, retired = replacing(decision), decision.model_copy(update={"state": State.REPLACED})
    said = decision_store.save_all(shared, [(successor, None), (retired, decision.revision)], message="m")
    assert all(not r.saved and "I/O error" in r.notice and "Git stash" in r.notice for r in said)

    assert [e.decision for e in load(shared, PROJECT).snapshot.entries] == [decision]  # neither change stays
    assert git(shared.root, "status", "--porcelain", "--untracked-files=all", "--", f"{PROJECT}/decisions") == ""


def test_a_competitor_outside_the_saving_view_is_not_active(shared) -> None:
    source = make(state=State.REPLACED)
    rival = replacing(source, title="Narrow")
    set_up(shared)
    for decision in (source, rival):
        assert save(shared, decision, expected_revision=None, message="m").published
    promoted = make(scope=Scope.GLOBAL, project="", title="Wide", links=(Link(type=LinkType.PROMOTED_FROM,
                                                                              target=source.id),))  # fmt: skip

    said = save(shared, promoted, expected_revision=None, message="decisions: promoted")  # a Global-only view

    assert (said.conflict, said.active) == (True, False)
    assert not load(shared, PROJECT).snapshot.active(rival.id)
    view = load(shared, "")
    assert [d.id for d in decision_actions.rivals(view, promoted, shared)] == [rival.id]


def test_two_promotions_of_one_source_are_a_conflict_the_owner_resolves(shared) -> None:
    source = make(state=State.REPLACED)
    promoted = (Link(type=LinkType.PROMOTED_FROM, target=source.id),)
    first, second = (make(scope=Scope.GLOBAL, project="", title=t, links=promoted) for t in ("Wide", "Wider"))
    set_up(shared)
    for decision in (source, first):
        assert save(shared, decision, expected_revision=None, message="m").published

    said = save(shared, second, expected_revision=None, message="decisions: a second promotion")
    view = load(shared, PROJECT)
    rivals = decision_actions.rivals(view, view.snapshot.get(second.id).decision)
    shown = {d.id: d.revision for d in (view.snapshot.get(second.id).decision, *rivals)}
    kept = decision_actions.keep(shared, PROJECT, second.id, shown, reason="Wider reads better.")

    assert (said.saved, said.conflict, said.active) == (True, True, False)
    assert [d.id for d in rivals] == [first.id]
    assert [r.saved for r in kept] == [True, True]
    seen = load(shared, PROJECT).snapshot
    assert (seen.get(first.id).decision.state, seen.active(second.id)) == (State.WITHDRAWN, True)


def test_the_receipt_is_read_back_under_the_lock(shared, monkeypatch) -> None:
    real, held_lock = decision_store._receipt, []  # noqa: SLF001 - spied on

    def spy(repo, *args, **options):
        with pytest.raises(DataRepoError), repo.locked(wait=0):
            pass
        held_lock.append(True)
        return real(repo, *args, **options)

    monkeypatch.setattr(decision_store, "_receipt", spy)
    assert save(shared, make(), expected_revision=None, message="m").published
    assert held_lock == [True]


def require_current_revisions(shared, second, draft, old, remote):
    """The already-cloned second checkout cannot acknowledge stale edits or replacement."""
    path = shared.root / PROJECT / "decisions" / f"{draft.id}.md"
    text, head = path.read_bytes(), git(shared.root, "rev-parse", "HEAD")
    withdrawn = draft.model_copy(update={"state": State.WITHDRAWN})
    for expected in ("0" * 64, None):
        said = save(shared, withdrawn, expected_revision=expected, message="decisions: stale")
        assert (said.saved, said.committed, said.published, said.active) == (False, False, False, False)
        assert draft.revision in said.notice
        assert path.read_bytes() == text
        assert git(shared.root, "rev-parse", "HEAD") == head
    receipt = save(shared, withdrawn, expected_revision=draft.revision, message="decisions: withdrawn")
    assert (receipt.saved, receipt.published, receipt.active) == (True, True, False)
    published = git(remote, "rev-parse", "main")
    said = save(
        second, draft.model_copy(update={"rationale": EDITED}), expected_revision=draft.revision, message="stale"
    )
    assert (said.saved, said.committed, said.published, said.active) == (False, False, False, False)
    assert withdrawn.revision in said.notice
    assert git(second.root, "rev-parse", "HEAD") == git(remote, "rev-parse", "main") == published
    assert load(second, PROJECT).snapshot.get(draft.id).decision == withdrawn
    edited = old.model_copy(update={"rationale": EDITED})
    assert save(shared, edited, expected_revision=old.revision, message="decisions: edited").published
    published = git(remote, "rev-parse", "main")
    said = decision_actions.replace(second, PROJECT, old.id, old.revision, title="", statement="Postgres.",
                                    rationale="", reason="It grew.", redecided=False)  # fmt: skip
    assert [r.saved for r in said] == [False, False]
    assert git(remote, "rev-parse", "main") == published
    assert {e.decision.id: e.decision for e in load(second, PROJECT).snapshot.entries} == {
        old.id: edited,
        draft.id: withdrawn,
    }
    assert git(second.root, "status", "--porcelain", "--untracked-files=all") == ""


def test_two_checkouts_require_current_revisions(shared_repo, shared, tmp_path) -> None:
    remote = shared_repo[1]
    draft = make(state=State.DRAFT)
    receipt = save(shared, draft, expected_revision=None, message="decisions: a draft")
    assert (receipt.saved, receipt.committed, receipt.published, receipt.active) == (True, True, True, False)
    old = make(rationale="First line.\n\nSecond line.\n\nThird line.")
    receipt = save(shared, old, expected_revision=None, message="decisions: held")
    assert (receipt.saved, receipt.committed, receipt.published, receipt.active, receipt.conflict) == (
        True,
        True,
        True,
        True,
        False,
    )
    assert (receipt.revision, receipt.notice) == (old.revision, "")
    assert receipt.commit == git(shared.root, "rev-parse", "HEAD") == git(remote, "rev-parse", "main")
    second = checkout(tmp_path / "owlbear data", remote)
    require_current_revisions(shared, second, draft, old, remote)


@pytest.mark.parametrize("race", [False, True])
def test_two_checkouts_conflict_until_the_owner_resolves_it(shared_repo, shared, tmp_path, monkeypatch, race) -> None:
    remote = shared_repo[1]
    old, second = held(shared, remote, tmp_path / "owlbear data")
    one, two = replacing(old, title="Notes in one table"), replacing(old, title="Notes in two tables")

    first_said = save(shared, one, expected_revision=None, message="decisions: one")
    with monkeypatch.context() as patched:
        if race:  # the second checkout misses the first one's push until its own push is rejected
            patched.setattr(decision_store, "_catch_up", lambda *_: ("", False))
        second_said = save(second, two, expected_revision=None, message="decisions: two")

    assert (first_said.active, first_said.conflict) == (True, False)
    assert (second_said.saved, second_said.committed, second_said.published) == (True, True, True)
    assert (second_said.active, second_said.conflict, second_said.revision) == (False, True, two.revision)
    assert second_said.commit == git(remote, "rev-parse", "main")
    assert "conflict" in second_said.notice
    subjects = git(remote, "log", "--format=%s", "main").splitlines()
    assert subjects[:2] == ["decisions: two", "decisions: one"]
    assert load(shared, PROJECT).snapshot.findings == ()  # the first checkout has not pulled yet
    assert refresh(shared) == ""
    for repo in (shared, second):
        seen = load(repo, PROJECT).snapshot
        assert {f.rule for f in seen.findings} == {"two-successors"}
        assert not any(e.decision.conflict for e in seen.entries)
        assert not seen.active(one.id)
        assert not seen.active(two.id)

    kept = decision_actions.keep(
        shared, PROJECT, two.id, {one.id: one.revision, two.id: two.revision}, reason="Keep two tables."
    )
    assert all(r.saved and r.published for r in kept)
    assert load(shared, PROJECT).snapshot.active(two.id)
    assert refresh(second) == ""
    assert load(second, PROJECT).snapshot.active(two.id)


def test_a_conflict_is_inactive_and_named_in_the_receipt(shared) -> None:
    old = make()
    for decision in (old, replacing(old)):
        save(shared, decision, expected_revision=None, message="m")
    said = save(shared, replacing(old), expected_revision=None, message="m")
    assert (said.saved, said.published, said.active, said.conflict) == (True, True, False, True)
    assert said.notice == "in conflict with another in-force successor; the owner resolves it"


@pytest.mark.parametrize("site", ["uncommitted", "rev-list", "status"])
def test_refresh_reports_uncommitted_work_instead_of_pulling(  # noqa: PLR0913, PLR0917 - its fixtures
    shared_repo, shared, tmp_path, whole_error, failing_git, site
) -> None:
    """Uncommitted work, or a count behind the remote or a status Git fails while catching up, said whole."""
    decision, second = held(shared, shared_repo[1], tmp_path / "second")
    if site == "uncommitted":
        (shared.root / PROJECT / "decisions" / f"{decision.id}.md").write_text("edited\n")
        assert refresh(shared) == f"not refreshed: 1 uncommitted file(s) in {shared.root}; the next save publishes"
        return
    assert save(second, make(), expected_revision=None, message="decisions: from the second checkout").published
    seen: list[tuple[str, ...]] = []

    def pick(args: tuple[str, ...], _until: float | None) -> bool:
        if args[:1] != (site,):
            return False
        seen.append(args)
        return True

    failing_git(whole_error, pick)
    if site == "status":
        with pytest.raises(DecisionsUnavailable) as refused:
            refresh(shared)
        assert str(refused.value) == (
            f"Git cannot read the shared data repository {shared.root}: CalledProcessError: Command "
            f"'{['git', *seen[0]]}' returned non-zero exit status 128.\n{whole_error}"
        )
        return
    said = refresh(shared)
    assert said == (
        f"not refreshed from the remote: CalledProcessError: Command '{['git', *seen[-1]]}' returned non-zero exit "
        f"status 128.\n{whole_error}"
    )
    assert [args[0] for args in seen] == [site]


def test_no_rebase_of_the_checkout_combines_two_versions_of_a_decision(shared_repo, shared, tmp_path) -> None:
    decision, second = held(shared, shared_repo[1], tmp_path / "second")
    path = second.root / PROJECT / "decisions" / f"{decision.id}.md"
    edited = decision.model_copy(update={"rationale": EDITED})
    with second.locked():
        write(edited, second.root / PROJECT, expected_revision=decision.revision)
        assert second.commit(path, "decisions: edited offline") == ""  # committed here, never pushed
    withdrawn = decision.model_copy(update={"state": State.WITHDRAWN})
    assert save(shared, withdrawn, expected_revision=decision.revision, message="decisions: withdrawn").published

    settings = second.root / PROJECT / "config.json"
    settings.write_text("{}\n")
    with second.locked():
        notice = second.publish(settings, "settings: a save of something else")

    assert "not pushed" in notice
    assert "the rebase was undone" in notice
    rel = path.relative_to(second.root).as_posix()
    assert decision_store.revision_at(second, "HEAD", rel, time.monotonic() + 5) == edited.revision
    assert not second.rebasing()


@pytest.mark.parametrize("broken", ["file", "symlink"])
def test_change_layer_paths_must_be_real_folders(shared, tmp_path, broken) -> None:
    set_up(shared)
    changes = shared.root / PROJECT / "changes"
    if broken == "file":
        changes.write_text("not a folder\n")
    else:
        elsewhere = tmp_path / "elsewhere" / "decisions"
        elsewhere.mkdir(parents=True)
        changes.mkdir()
        (changes / "20261021-090000-notes").symlink_to(elsewhere.parent)
    with pytest.raises(DecisionsUnavailable):
        load(shared, PROJECT)


def test_a_lock_that_cannot_be_opened_makes_refresh_unavailable_not_a_crash(shared, monkeypatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(DataRepo, "locked", broken)
    with pytest.raises(DecisionsUnavailable, match="Permission denied"):
        refresh(set_up(shared))


@pytest.mark.parametrize("site", ["head", "rebase-probe", "commit", "fetch", "push", "push-gone"])
def test_each_git_failure_of_a_save_is_said_whole(shared, monkeypatch, whole_error, failing_git, site) -> None:
    """The stderr Git gave, whole, in what a save raises or in its receipt's notice."""
    root = shared.root
    picks = {
        "head": lambda args, _: args == ("rev-parse", "--show-toplevel", "HEAD"),
        "rebase-probe": lambda args, until: args == ("rev-parse", "--absolute-git-dir") and until is not None,
        "commit": lambda args, _: "commit" in args[:3],
        "fetch": lambda args, _: args[:1] == ("fetch",),
    }
    ran: list[tuple[str, ...]] = []
    pick = picks.get(site, lambda args, _: args[:1] == ("push",))
    failing_git(whole_error, lambda args, until: pick(args, until) and not ran.append(args))

    def git() -> str:  # the failed command as `CalledProcessError` words it, then Git's whole stderr
        return f"CalledProcessError: Command '{['git', *ran[-1]]}' returned non-zero exit status 128.\n{whole_error}"

    if site == "push-gone":  # the rebase removed the file just written
        empty = Snapshot(root, PROJECT, (), (), ())
        monkeypatch.setattr(decision_store, "_paired", lambda *_args: decision_store.DataView(empty, "c" * 40))
    if site == "head":
        with pytest.raises(DecisionsUnavailable) as refused:
            save(shared, make(), expected_revision=None, message="decisions: notes")
        assert str(refused.value) == f"Git cannot read the shared data repository {root}: {git()}"
        return
    said = save(shared, make(), expected_revision=None, message="decisions: notes")
    pushed = f"saved and committed in {root}, but the push failed: {git()}"
    probe = f"DataRepoError: cannot tell whether a rebase is in progress in {root}: {git()}"
    expected = {
        "rebase-probe": f"{probe}, so nothing was written",
        "fetch": f"not checked against the remote: {git()}",
        "push": pushed,
        "push-gone": f"{pushed}; the file is gone",
    }.get(site)
    if site == "commit":
        rel = f"{PROJECT}/decisions/{said.id}.md"
        expected = f"not saved: {git()}; put aside in a Git stash in {root}: {rel}"
    if site == "fetch":
        assert expected in said.notice
        return
    assert said.notice == expected


@pytest.mark.parametrize("site", ["write", "preflight"])
def test_each_write_refusal_is_said_whole(shared, monkeypatch, whole_error, site) -> None:
    def refusing(*_args: object) -> None:
        raise DecisionError(whole_error)

    monkeypatch.setattr(decision_store, "write_batch" if site == "write" else "check_write", refusing)
    said = save(shared, make(), expected_revision=None, message="decisions: notes")
    expected = f"not saved: DecisionError: {whole_error}" if site == "write" else whole_error
    assert (said.saved, said.notice) == (False, expected)
