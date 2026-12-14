"""Profile repair and publication, and consent when settings are unset."""

import contextlib
import json
import os
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from owlbear_delivery_next.change_contracts.inbox import IntentItem
from owlbear_delivery_next.change_contracts.models import Change, Exit, Part, Question, Step, StepKind
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.commands import setup
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo, DataRepoError
from owlbear_delivery_next.runtimes import readiness
from owlbear_delivery_next.settings import config, profile
from owlbear_delivery_next.settings.config import Agent, Layer, Prefs
from owlbear_delivery_next.state_store import profile_repair, profile_share, roles_move
from owlbear_delivery_next.state_store import store as store_module
from owlbear_delivery_next.state_store.store import Store, StoreError

from .test_config_api import client
from .test_config_pending_supersede import refuse_config_once

AUTH = {"authorization": "Bearer " + "t"}
NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)


def confirmed(value: str) -> ProfileEntry:
    return ProfileEntry(state="known", value=value, evidence=f"{profile.CONFIRMED}; owner")


@pytest.fixture
def local(tmp_path: Path, monkeypatch) -> Store:
    monkeypatch.setattr(config, "BASE", None)  # the test-only base layer would supply the unset values
    return Store(tmp_path / "store")


def clone_profile(remote: Path, tmp_path: Path, project: str = "shop-site") -> tuple[Store, Profile]:
    return clone_as(remote, tmp_path, "fresh", project)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args]
        subprocess.run(git, cwd=root, check=True, capture_output=True)  # noqa: S603
    return root


def fold_intent(store: Store, intent: str):
    store.put_inbox("c1", IntentItem(at=NOW, intent=intent))
    with store.lock("c1") as lock:
        return store.fold(lock, "c1", NOW)


@pytest.mark.parametrize("intent", ["pause", "abandon"])
def test_pause_or_abandon_folds_without_merge_preferences(repo, monkeypatch, intent):
    monkeypatch.setattr(config, "BASE", None)
    store = Store.open(repo)
    with store.lock("c1") as lock:
        store.write(lock, Change(slug="c1", step=Step(kind=StepKind.BUILD)))
    change, _ = fold_intent(store, intent)
    if intent == "pause":
        assert loop.open_question(change) is None
    else:
        assert change.intent.abandoned_at is not None


def test_an_explicit_no_still_closes_an_open_consent_question(repo, monkeypatch):
    monkeypatch.setattr(config, "BASE", None)
    store = Store.open(repo)
    notice = store.save(
        store.config_path,
        Layer,
        lambda cur: cur.model_copy(update={"prefs": Prefs(ask_before_merge=False)}),
        "owner",
    )
    assert notice == ""
    assert store.read_config().prefs.ask_before_merge is False  # the owner's explicit No is the effective value
    asked = Question(
        step=StepKind.MERGE,
        text="merge?",
        headline="merge?",
        parts=[Part(label="Head", text="abc")],
        cause=loop.CONSENT,
    )
    result = StepResult(exit=Exit.ASK, question=asked)
    change = loop.apply(Change(slug="c1", step=Step(kind=StepKind.MERGE)), result, NOW)
    with store.lock("c1") as lock:
        store.write(lock, change)
    change, _ = fold_intent(store, "resume")
    assert change.questions[0].answer.option == loop.OBSOLETE


# Finding 4: a failed completion publication is retried, both automatically and from Settings


# Finding 4: the owner's config deletion is published before a retried completion marker


def test_an_explicit_settings_edit_after_the_deleted_config_recreates_it(shared_repo, tmp_path):
    root, remote = shared_repo
    store = Store(tmp_path / "store", DataRepo(root), "shop-site")
    assert store.save(store.config_path, Layer, lambda _cur: Layer(prefs=Prefs(ci_poll_seconds=45)), "seed") == ""
    store.config_path.unlink()

    c = client(store, tmp_path / "global" / "config.json", headers=AUTH)
    first = c.get("/api/next/config").json()
    layer = first["project"] | {"prefs": {"ci_poll_seconds": 60}}
    body = {"rev": first["project_rev"], "layer": layer}
    assert c.put("/api/next/config/project", json=body).status_code == 200
    assert store.config_path.exists()
    fresh, _ = clone_profile(remote, tmp_path)
    assert fresh.read_config().prefs.ci_poll_seconds == 60


def test_an_ordinary_profile_save_keeps_refused_facts_for_a_retry(shared_repo, tmp_path, monkeypatch):
    root, remote = shared_repo
    first = Store(tmp_path / "store", DataRepo(root), "shop-site")
    assert first.write_profile(Profile(entries={profile.POLL: confirmed("45")})) == ""
    second, previous = clone_as(remote, tmp_path, "second")
    late = Profile(version=2, entries={profile.POLL: confirmed("45"), profile.WINDOW: confirmed("30")})
    refuse_config_once(monkeypatch, second)
    assert "saved and committed" in second.write_profile(late, previous=previous)
    assert second.read_profile().entries[profile.WINDOW].value == "30"
    _, remote_before = clone_as(remote, tmp_path, "before")
    assert profile.WINDOW not in remote_before.entries
    saved = second.read_profile()
    assert second.write_profile(saved, previous=saved) == ""
    fresh, published = clone_profile(remote, tmp_path)
    assert published.version == 2
    assert published.entries[profile.WINDOW].value == "30"
    assert published.entries[profile.POLL].value == "45"
    assert not fresh.config_path.exists()


UNREADABLE = json.dumps({"format": profile_repair.PROFILE_FORMAT, "models": {}})


def test_ordinary_save_refuses_an_unreadable_saved_profile(local: Store) -> None:
    local.root.mkdir(parents=True, exist_ok=True)
    (local.root / "profile.json").write_text(UNREADABLE)
    before = (local.root / "profile.json").read_text()
    with pytest.raises(StoreError):
        local.write_profile(Profile(version=2))
    assert (local.root / "profile.json").read_text() == before


def test_setup_repairs_an_unreadable_local_profile(repo: Path, tmp_path_factory, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "profile.json").write_text(UNREADABLE)
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert "cannot be read" in capsys.readouterr().out
    assert store.read_profile().confirmed_at is not None
    assert not store.config_path.exists()


def test_confirmed_local_repair_leaves_no_receipt(repo: Path, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / profile_share.PROFILE).write_text(UNREADABLE)
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    saved = store.read_profile()
    assert saved.confirmed_at is not None
    assert profile_repair.pending(store) is None
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert not store.config_path.exists()


def shared_project(repo: Path, shared_repo, monkeypatch) -> Store:
    """The project *repo* in a shared repository (OWLBEAR_DATA), its clone's local folder created."""
    data, _remote = shared_repo
    monkeypatch.setenv("OWLBEAR_DATA", str(data))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(repo)
    assert store.shared is not None
    store.root.mkdir(parents=True, exist_ok=True)
    return store


@pytest.fixture
def repair_store(request, repo: Path, monkeypatch) -> Store:
    monkeypatch.setattr(config, "BASE", None)
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    if request.param == "shared":
        return shared_project(repo, request.getfixturevalue("shared_repo"), monkeypatch)
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    return store


def test_confirmed_shared_repair_keeps_the_unreadable_private_source(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    (store.root / profile_share.PROFILE).write_text(UNREADABLE)
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert "discards the unreadable profile" in capsys.readouterr().out
    assert Store.open(repo).read_profile().confirmed_at is not None
    assert not store.config_path.exists()
    assert (store.root / profile_share.PROFILE).exists()


BAD_EFFORT = '{"format": 1, "roles": {"reviewer": {"model": "r-1", "effort": "bogus"}}}'


@pytest.mark.parametrize("repair_store", ["local", "shared"], indirect=True)
def test_changed_private_source_during_repair_confirmation_is_not_overwritten(repo: Path, repair_store, capsys) -> None:
    store = repair_store
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT if store.shared else UNREADABLE)
    newer = (
        '{"format": 1, "roles": {"planner": {"model": "p-2", "effort": "bogus"}}}'
        if store.shared
        else Profile(version=2).model_dump_json()
    )

    def changed_then_yes(_question: str) -> str:
        source.write_text(newer)
        return "y"

    assert setup.run(repo, [], yes=False, local_files="no", ask=changed_then_yes) == 1
    assert "changed while you answered; nothing was saved" in capsys.readouterr().out
    assert source.read_text() == newer
    if store.shared:
        assert not profile_share.path(store).exists()
    assert not store.config_path.exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert profile_repair.pending(store) is None


def test_shared_repair_write_failure_keeps_the_source_and_retries_after_repair(
    repo: Path, shared_repo, monkeypatch
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    raw = '{"format": 1, "models": {}}'
    source.write_text(raw)
    real_write = Store.write_profile
    failing = [True]

    def refused_write(self, *args, **kwargs):
        if failing[0]:
            msg = "fetch failed"
            raise StoreError(msg)
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Store, "write_profile", refused_write)
    with pytest.raises(StoreError, match="fetch failed"):
        setup.run(repo, [], yes=True, local_files="no")
    assert source.read_text() == raw
    assert not profile_share.path(store).exists()
    assert not store.config_path.exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    failing[0] = False
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert Store.open(repo).read_profile().confirmed_at is not None
    assert (store.root / profile_share.ROLES_MOVED).exists()


def test_shared_repair_success_lets_a_fresh_open_and_readiness_run(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    raw = UNREADABLE
    source.write_text(raw)
    assert setup.run(repo, [], yes=False, local_files="no", ask=lambda _q: "y") == 0
    assert "cannot be read" in capsys.readouterr().out
    fresh = Store.open(repo)
    published = fresh.read_profile()
    assert published is not None
    assert published.confirmed_at is not None
    assert source.read_text() == raw
    assert (store.root / profile_share.ROLES_MOVED).exists()
    assert not store.config_path.exists()
    # Keep the published profile when readiness rechecks it.
    monkeypatch.setattr(profile, "detect", lambda _repo, _gh, prev: prev)
    checks = readiness.ready(fresh, repo)
    assert [check for check in checks if not check.ok] == []
    assert Store.open(repo).read_profile() == published
    assert not store.config_path.exists()


GOOD_ROLES = Profile(version=2).model_dump_json()


def probed_repair(monkeypatch) -> list[str]:
    """Record every profile probe and profile write; a refused repair makes neither."""
    calls: list[str] = []

    def detect(*_a: object) -> Profile:
        calls.append("detect")
        return Profile(version=1)

    def write(_self, *_a: object, **_k: object) -> str:
        calls.append("write")
        return ""

    monkeypatch.setattr(profile, "detect", detect)
    monkeypatch.setattr(Store, "write_profile", write)
    return calls


def test_shared_repair_source_fixed_during_the_first_read_is_inspected_again(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    calls = probed_repair(monkeypatch)
    real_read = Store.read_profile

    def fixed_then_read(self: Store) -> Profile | None:
        source.write_text(GOOD_ROLES)  # the bytes behind the captured refusal change before the digest is taken
        return real_read(self)

    monkeypatch.setattr(Store, "read_profile", fixed_then_read)
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert "discards the unreadable profile" not in capsys.readouterr().out
    assert calls == ["detect", "write"]
    assert source.read_text() == GOOD_ROLES
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert not store.config_path.exists()


def test_shared_repair_source_changed_while_the_writer_lock_is_awaited_is_refused(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    real_writer = profile_share._writer  # noqa: SLF001 - the writer lock itself is what the probe sits in
    armed: list[bool] = []

    @contextlib.contextmanager
    def changed_at_entry(st: Store, *, create: bool = True):
        if armed:
            armed.clear()
            source.write_text(GOOD_ROLES)  # changed after the pre-save digest, before the writer lock is taken
        with real_writer(st, create=create):
            yield

    real_write = Store.write_profile

    def armed_write(self: Store, prof: Profile, **kwargs: object) -> str:
        armed.append(True)
        try:
            return real_write(self, prof, **kwargs)
        finally:
            armed.clear()

    monkeypatch.setattr(profile_share, "_writer", changed_at_entry)
    monkeypatch.setattr(Store, "write_profile", armed_write)
    try:
        code: object = setup.run(repo, [], yes=True, local_files="no")
    except StoreError as exc:
        code = exc
    assert "Profile v" not in capsys.readouterr().out
    assert source.read_text() == GOOD_ROLES
    assert not profile_share.path(store).exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert not store.config_path.exists()
    assert code != 0


def shared_only_damaged(store: Store, raw: str) -> Path:
    """The shared profile, unreadable, with no profile in the clone: the only old bytes are the shared ones."""
    target = profile_share.path(store)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(raw)
    return target


def test_shared_only_damaged_target_is_repaired_without_a_source_to_retire(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    shared_only_damaged(store, UNREADABLE)
    assert not (store.root / profile_share.PROFILE).exists()
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert "Profile v" in capsys.readouterr().out
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert Store.open(repo).read_profile().confirmed_at is not None


@pytest.mark.parametrize("private", [None, GOOD_ROLES], ids=["absent-private", "readable-private"])
def test_changed_shared_target_during_repair_confirmation_is_not_overwritten(
    repo: Path, shared_repo, monkeypatch, capsys, private
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    if private is not None:
        (store.root / profile_share.PROFILE).write_text(private)
        seed_reviewer(store)
    target = shared_only_damaged(store, UNREADABLE)
    newer = OTHER_READABLE

    def newer_then_yes(_question: str) -> str:
        target.write_text(newer)
        return "y"

    assert setup.run(repo, [], yes=False, local_files="no", ask=newer_then_yes) != 0
    assert "Profile v" not in capsys.readouterr().out
    assert target.read_text() == newer
    assert not (store.root / profile_repair.RECEIPT).exists()
    if private is None:
        assert not store.config_path.exists()
    else:
        assert (store.root / profile_share.PROFILE).read_text() == private
        assert "r-2" in store.config_path.read_text()


@pytest.mark.parametrize("private", [None, GOOD_ROLES], ids=["absent-private", "readable-private"])
def test_changed_shared_target_while_waiting_for_writer_is_not_overwritten(
    repo: Path, shared_repo, monkeypatch, capsys, private
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    if private is not None:
        (store.root / profile_share.PROFILE).write_text(private)
        seed_reviewer(store)
    target = shared_only_damaged(store, UNREADABLE)
    newer = OTHER_READABLE
    real_writer = profile_share._writer  # noqa: SLF001 - the writer lock itself is what the probe sits in
    armed: list[bool] = []

    @contextlib.contextmanager
    def changed_at_entry(st: Store, *, create: bool = True):
        if armed:
            armed.clear()
            target.write_text(newer)  # the shared target changes while the approval waits for the writer lock
        with real_writer(st, create=create):
            yield

    real_write = Store.write_profile

    def armed_write(self: Store, prof: Profile, **kwargs: object) -> str:
        armed.append(True)
        try:
            return real_write(self, prof, **kwargs)
        finally:
            armed.clear()

    monkeypatch.setattr(profile_share, "_writer", changed_at_entry)
    monkeypatch.setattr(Store, "write_profile", armed_write)
    assert setup.run(repo, [], yes=True, local_files="no") != 0
    assert "Profile v" not in capsys.readouterr().out
    assert target.read_text() == newer
    assert not (store.root / profile_repair.RECEIPT).exists()
    if private is None:
        assert not store.config_path.exists()
    else:
        assert (store.root / profile_share.PROFILE).read_text() == private
        assert "r-2" in store.config_path.read_text()


def test_shared_only_target_readable_before_observation_is_not_treated_as_the_approved_bad_source(
    repo: Path, shared_repo, monkeypatch, whole_error
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    target = shared_only_damaged(store, UNREADABLE)
    note = "while reading the shared profile END"

    def healed_then_unreadable(_self: Store) -> Profile:
        target.write_text(GOOD_ROLES)  # the open-time error is stale: the shared file reads by the time it is observed
        exc = StoreError(whole_error)
        exc.add_note(note)
        raise exc

    monkeypatch.setattr(Store, "read_profile", healed_then_unreadable)
    with pytest.raises(StoreError) as refused:
        setup.run(repo, [], yes=True, local_files="no")
    earlier = f"StoreError: {whole_error}\n{note}"
    assert str(refused.value) == (
        f"the shared profile could not be read ({earlier}) and can be read now; run setup again to review it"
    )
    assert target.read_text() == GOOD_ROLES
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert not store.config_path.exists()


def test_shared_only_sync_failure_keeps_the_approved_repair_and_resumes_without_reconfirming(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    raw = UNREADABLE
    target = shared_only_damaged(store, raw)
    with monkeypatch.context() as offline:
        offline.setattr(DataRepo, "pull", lambda *_a, **_k: "the shared repository could not be reached")
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    receipt = json.loads((store.root / profile_repair.RECEIPT).read_text())
    assert receipt["source"] == profile_share.ABSENT
    assert target.read_text() == raw
    capsys.readouterr()
    assert setup.run(repo, [], yes=False, local_files="no", ask=lambda _q: pytest.fail("no reconfirmation")) == 0
    assert "Profile v" in capsys.readouterr().out
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()


PRIVATE_READABLE = GOOD_ROLES


@pytest.mark.parametrize(
    ("repair_store", "observed"),
    [
        ("local", ('{"format": 1, "models": {}}', None)),
        ("shared", ('{"format": 1, "models": {}}', None)),
        ("shared", (BAD_EFFORT, None)),
        ("shared", (None, UNREADABLE)),
        ("shared", (PRIVATE_READABLE, UNREADABLE)),
    ],
    indirect=["repair_store"],
    ids=["local-models", "shared-private-models", "shared-private-bad-effort", "shared-only", "readable-private"],
)
def test_declined_repair_keeps_observed_sources_and_targets(
    repo: Path, repair_store, observed, monkeypatch, capsys
) -> None:
    store = repair_store
    private, target = observed
    source = store.root / profile_share.PROFILE
    if private is not None:
        source.write_text(private)
    if private == PRIVATE_READABLE:
        seed_reviewer(store)
    if target is not None:
        shared_only_damaged(store, target)
    monkeypatch.setattr(Store, "write_profile", lambda *_a, **_k: pytest.fail("no profile write before confirmation"))
    assert setup.run(repo, [], yes=False, local_files="no", ask=lambda _q: "n") == 1
    out = capsys.readouterr().out
    assert "cannot be read" in out
    assert "discards the unreadable profile" in out
    if private == BAD_EFFORT:
        assert str(source) in out
    assert (source.read_text() if source.exists() else None) == private
    if store.shared:
        shared = profile_share.path(store)
        assert (shared.read_text() if shared.exists() else None) == target
    assert not (store.root / profile_repair.RECEIPT).exists()
    if private == PRIVATE_READABLE:
        assert "r-2" in store.config_path.read_text()
    else:
        assert not store.config_path.exists()
        assert not (store.root / profile_share.ROLES_MOVED).exists()


def seed_reviewer(store: Store) -> None:
    assert (
        store.save(
            store.config_path,
            Layer,
            lambda _cur: Layer(
                agents={"reviewer": Agent(model="r-2", effort="max")},
            ),
            "reviewer override",
        )
        == ""
    )


def test_shared_damaged_target_is_repaired_while_the_readable_private_profile_stays_byte_for_byte(
    repo: Path, shared_repo, monkeypatch
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    (store.root / profile_share.PROFILE).write_text(PRIVATE_READABLE)
    seed_reviewer(store)
    (store.root / profile_share.ROLES_MOVED).write_text("existing marker")
    shared_only_damaged(store, UNREADABLE)
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert (store.root / profile_share.PROFILE).read_text() == PRIVATE_READABLE
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert "r-2" in store.config_path.read_text()
    assert (store.root / profile_share.ROLES_MOVED).exists()
    assert profile_share.path(store).exists()


def readable_private_repaired(repo: Path, shared_repo, monkeypatch, before_snapshot):
    """A readable private profile beside a shared target that needs confirmed repair.

    *before_snapshot* runs once the repair has published, right before its final observation of the old profile.
    """
    store = shared_project(repo, shared_repo, monkeypatch)
    private, marker = store.root / profile_share.PROFILE, store.root / profile_share.ROLES_MOVED
    seed_reviewer(store)
    marker.write_text("existing marker")
    # The damaged target is already published by the time setup observes it.
    target = shared_only_damaged(store, UNREADABLE)
    subprocess.run(  # noqa: S603 - Fixture Git add argv with target operands; no shell.
        [resolve_git_executable(), "-C", str(target.parent), "add", "--", target.name], check=True
    )
    subprocess.run(  # noqa: S603 - Fixture Git commit argv with target operands; no shell.
        [resolve_git_executable(), "-C", str(target.parent), "commit", "-q", "-m", "damaged target"], check=True
    )
    subprocess.run(  # noqa: S603 - Fixture Git push argv with target operands; no shell.
        [resolve_git_executable(), "-C", str(target.parent), "push", "-q", "origin", "HEAD"], check=True
    )
    private.write_text(PRIVATE_READABLE)
    assert private.read_bytes() == PRIVATE_READABLE.encode()
    Store.open(repo)
    assert private.read_bytes() == PRIVATE_READABLE.encode()
    assert marker.exists()
    config_before, marker_before = store.config_path.read_bytes(), marker.read_bytes()
    armed: list[bool] = []
    hits: list[Path] = []
    real_write, real_snapshot = Store.write_profile, roles_move.snapshot

    def armed_write(self: Store, prof: Profile, **kwargs: object) -> str:
        try:
            return real_write(self, prof, **kwargs)
        finally:
            armed.append(True)

    def observed(old: Path):
        if armed and old == private:
            armed.clear()
            hits.append(old)
            before_snapshot(private)
        return real_snapshot(old)

    monkeypatch.setattr(Store, "write_profile", armed_write)
    monkeypatch.setattr(roles_move, "snapshot", observed)
    return store, private, marker, config_before, marker_before, hits


def test_readable_private_repair_keeps_its_config_marker_and_source_bytes(repo: Path, shared_repo, monkeypatch) -> None:
    store, private, marker, config_before, marker_before, hits = readable_private_repaired(
        repo, shared_repo, monkeypatch, lambda _p: None
    )
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert len(hits) == 1
    assert private.read_bytes() == PRIVATE_READABLE.encode()
    assert store.config_path.read_bytes() == config_before
    assert marker.read_bytes() == marker_before
    assert not (store.root / profile_repair.RECEIPT).exists()


OTHER_READABLE = Profile(version=3).model_dump_json()


@pytest.mark.parametrize("raw", [OTHER_READABLE, UNREADABLE], ids=["readable-other", "unreadable"])
def test_old_source_replaced_before_final_observation_is_never_retired(
    repo: Path, shared_repo, monkeypatch, capsys, raw: str
) -> None:
    store, private, marker, config_before, marker_before, hits = readable_private_repaired(
        repo, shared_repo, monkeypatch, lambda p: p.write_text(raw)
    )
    assert setup.run(repo, [], yes=True, local_files="no") != 0
    assert len(hits) == 1
    assert "run setup again to review it" in capsys.readouterr().out
    assert private.read_text() == raw
    assert store.config_path.read_bytes() == config_before
    assert marker.read_bytes() == marker_before
    assert (store.root / profile_repair.RECEIPT).exists()


def test_old_source_unreadable_at_final_observation_keeps_the_approved_repair(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    real_read = Path.read_bytes

    def deny_next_private_read(private: Path) -> None:
        def denied(self: Path) -> bytes:
            if self != private:
                return real_read(self)
            monkeypatch.setattr(Path, "read_bytes", real_read)
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "read_bytes", denied)

    store, private, marker, config_before, marker_before, hits = readable_private_repaired(
        repo, shared_repo, monkeypatch, deny_next_private_read
    )
    assert setup.run(repo, [], yes=True, local_files="no") != 0
    assert len(hits) == 1
    assert "could not read the old profile" in capsys.readouterr().out
    assert store.config_path.read_bytes() == config_before
    assert private.read_bytes() == PRIVATE_READABLE.encode()
    assert marker.read_bytes() == marker_before
    assert (store.root / profile_repair.RECEIPT).exists()


@pytest.mark.parametrize("repair_store", ["local", "shared"], indirect=True)
def test_bad_overlay_does_not_authorize_readable_profile_replacement(repo: Path, repair_store, monkeypatch) -> None:
    store = repair_store
    (store.root / profile_share.PROFILE).write_text(PRIVATE_READABLE)
    if store.shared:
        shared = profile_share.path(store)
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(GOOD_ROLES)
    seed_reviewer(store)
    overlay = store.root / profile_share.LOCAL
    overlay.write_text("{not json")
    monkeypatch.setattr(Store, "write_profile", lambda *_a, **_k: pytest.fail("a readable profile is never replaced"))
    with pytest.raises(StoreError, match="reads now"):
        setup.run(repo, [], yes=True, local_files="no")
    if store.shared:
        assert shared.read_text() == GOOD_ROLES
    assert (store.root / profile_share.PROFILE).read_text() == PRIVATE_READABLE
    assert overlay.read_text() == "{not json"
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert "r-2" in store.config_path.read_text()


@pytest.mark.parametrize("unreadable", ["profile", "stat", "overlay-open", "overlay"])
def test_a_profile_that_reads_now_says_the_earlier_error_whole(
    repo: Path, tmp_path_factory, monkeypatch, whole_error, unreadable
) -> None:
    """#971: setup's refusal names the profile read's whole error, its notes too, from the profile or the overlay."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    source = store.root / profile_share.PROFILE
    source.write_text(PRIVATE_READABLE)
    overlay = store.root / profile_share.LOCAL
    overlay.write_text("{}")
    note = "while reading the profile of this clone"
    error = OSError(whole_error)
    error.add_note(note)
    real_parse, real_stat, real_open = store_module._parse, Path.stat, profile_share.os.open  # noqa: SLF001

    def parse(text, name, *rest):
        if unreadable == "overlay" and name == "profile.local":
            raise error
        return real_parse(text, name, *rest)

    def stat(self, *args, **kwargs):
        if unreadable == "stat" and self == source:
            monkeypatch.setattr(Path, "stat", real_stat)  # once: the later reads find the file again
            raise error
        return real_stat(self, *args, **kwargs)

    def opened(name, *args, **kwargs):
        if unreadable == "overlay-open" and Path(name) == overlay:
            raise error
        return real_open(name, *args, **kwargs)

    def read(_source):
        raise error

    monkeypatch.setattr(profile_share, "_parse", parse)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(profile_share.os, "open", opened)
    if unreadable == "profile":
        monkeypatch.setattr(profile_share, "_read", read)
    why = f"OSError: {whole_error}\n{note}"
    said = {
        "profile": f"the profile could not be read: {why}",
        "stat": f"the profile is unreadable: {source}: {why}",
        "overlay-open": f"this clone's profile facts are unreadable: {overlay}: {why}",
        "overlay": f"this clone's profile facts are unreadable: {overlay}: {why}",
    }[unreadable]
    with pytest.raises(StoreError) as refused:
        setup.run(repo, [], yes=True, local_files="no")
    assert str(refused.value) == (
        f"the saved profile could not be read (StoreError: {said}) and reads now; nothing was replaced; run setup again"
    )


def test_an_unreadable_profile_s_whole_error_is_said_before_its_replacement_is_offered(
    repo: Path, tmp_path_factory, monkeypatch, capsys, whole_error
) -> None:
    """#971: setup names the profile read's whole error, its type and notes too, when it offers a replacement."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / profile_share.PROFILE).write_text('{"format": 1, "models": {}}')
    note = "while reading the profile of this clone"

    def read(_source):
        exc = OSError(whole_error)
        exc.add_note(note)
        raise exc

    monkeypatch.setattr(profile_share, "_read", read)
    assert setup.run(repo, [], yes=False, local_files="no", ask=lambda _q: "n") == 1
    why = f"StoreError: the profile could not be read: OSError: {whole_error}\n{note}"
    said = f"The saved profile cannot be read ({why}); detecting a new one.\n"
    out = capsys.readouterr().out
    assert out.startswith(said) or f"\n{said}" in out


def refuse_publish(monkeypatch) -> None:
    notice = "saved, but not pushed: the shared repository refused the push"
    monkeypatch.setattr(DataRepo, "publish", lambda *_a, **_k: notice)


def test_a_refused_repair_publication_stays_pending_and_the_next_setup_publishes_it(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    with monkeypatch.context() as refused:
        refuse_publish(refused)
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    assert "Profile v" not in capsys.readouterr().out  # the refused publication is visible and retires nothing
    assert source.read_text() == BAD_EFFORT
    assert (store.root / profile_repair.RECEIPT).exists()
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert setup.run(repo, [], yes=False, local_files="no") == 0  # the staged replacement is published, not asked again
    assert "Profile v" in capsys.readouterr().out
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert (store.root / profile_share.ROLES_MOVED).exists()


def test_a_refused_repair_is_not_resumed_once_the_old_profile_changed(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    config_before = store.config_path.read_bytes() if store.config_path.exists() else None
    with monkeypatch.context() as refused:
        refuse_publish(refused)
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert (store.config_path.read_bytes() if store.config_path.exists() else None) == config_before
    source.write_text(GOOD_ROLES)
    capsys.readouterr()
    assert setup.run(repo, [], yes=True, local_files="no") == 1
    out = capsys.readouterr().out
    assert "changed while you answered" in out
    assert "Profile v" not in out
    assert source.read_text() == GOOD_ROLES
    assert not (store.root / profile_repair.RECEIPT).exists()
    assert (store.config_path.read_bytes() if store.config_path.exists() else None) == config_before
    assert not (store.root / profile_share.ROLES_MOVED).exists()


def refused_repair_receipt(repo: Path, shared_repo, monkeypatch, capsys) -> tuple[Store, Path]:
    """A shared repair whose publication was refused: the replacement stays staged in the private receipt."""
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    with monkeypatch.context() as refused:
        refuse_publish(refused)
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    capsys.readouterr()
    return store, store.root / profile_repair.RECEIPT


def test_a_newer_shared_profile_is_not_overwritten_by_a_staged_repair(
    repo: Path, shared_repo, monkeypatch, capsys, tmp_path
) -> None:
    _data, remote = shared_repo
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    with monkeypatch.context() as refused:
        refuse_publish(refused)
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    capsys.readouterr()
    assert (store.root / profile_repair.RECEIPT).exists()
    owner, _ = clone_as(remote, tmp_path, "owner", store.name)
    newer = Profile(version=3, confirmed_at=NOW)  # distinct from the staged replacement, which is version 2
    owner.write_profile(newer)  # a newer shared profile lands while the local source is unchanged
    assert source.read_text() == BAD_EFFORT
    code: object
    try:
        code = setup.run(repo, [], yes=False, local_files="no")
    except StoreError as exc:
        code = exc
    out = capsys.readouterr().out
    assert str(store.root / profile_repair.RECEIPT) in out
    assert "remove" in out
    assert (store.root / profile_repair.RECEIPT).exists()
    _, landed = clone_profile(remote, tmp_path / "after", store.name)
    assert landed == newer
    assert code == 1


def test_a_staged_repair_cannot_publish_into_a_different_shared_repository(
    repo: Path, shared_repo, monkeypatch, capsys, tmp_path
) -> None:
    _store, receipt = refused_repair_receipt(repo, shared_repo, monkeypatch, capsys)
    other_remote = tmp_path / "other.git"
    other_root = tmp_path / "other-data"
    subprocess.run(  # noqa: S603 - Fixture Git init argv with other_remote operands; no shell.
        [resolve_git_executable(), "init", "-q", "--bare", "-b", "main", str(other_remote)], check=True
    )
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with other_remote/other_root operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(other_remote), str(other_root)], check=True
    )
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        subprocess.run(  # noqa: S603 - Fixture Git config argv with key/other_root/value operands; no shell.
            [resolve_git_executable(), "-C", str(other_root), "config", key, value], check=True
        )
    subprocess.run(  # noqa: S603 - Fixture Git commit argv with other_root operands; no shell.
        [resolve_git_executable(), "-C", str(other_root), "commit", "-q", "--allow-empty", "-m", "start"], check=True
    )
    subprocess.run(  # noqa: S603 - Fixture Git push argv with other_root operands; no shell.
        [resolve_git_executable(), "-C", str(other_root), "push", "-q", "-u", "origin", "HEAD"], check=True
    )
    monkeypatch.setenv("OWLBEAR_DATA", str(other_root))
    (tmp_path / "before").mkdir()
    (tmp_path / "after").mkdir()
    _, before_landed = clone_profile(other_remote, tmp_path / "before")
    assert before_landed is None
    before = receipt.read_bytes()
    code: object
    try:
        code = setup.run(repo, [], yes=False, local_files="no")
    except StoreError as exc:
        code = exc
    _, landed = clone_profile(other_remote, tmp_path / "after")
    assert landed is None
    assert receipt.read_bytes() == before
    assert isinstance(code, StoreError)
    assert "another shared repository" in str(code)
    assert str(receipt) in str(code)


def test_a_stale_repair_receipt_does_not_clear_a_newer_pending_receipt(repo: Path, shared_repo, monkeypatch) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    digest = profile_share.config_digest(source)
    first = profile_repair.stage(store, Profile(version=1, confirmed_at=NOW), digest, "absent")
    receipt = store.root / profile_repair.RECEIPT
    newer = profile_repair.Receipt(
        format=1,
        id="b" * 32,
        scope=profile_repair.scope(store),
        source=digest,
        target="absent",
        profile=Profile(version=2, confirmed_at=NOW),
    )

    def replace_then_fail(_self: Store, _prof: Profile, **_kwargs: object) -> str:
        receipt.write_text(newer.model_dump_json())  # a newer confirmed replacement is staged while this one fails
        msg = "the old profile changed"
        raise profile_share.SourceChangedError(msg)

    monkeypatch.setattr(Store, "write_profile", replace_then_fail)
    with pytest.raises(profile_share.SourceChangedError):
        profile_repair.publish(store, first, resumed=False)
    assert receipt.read_text() == newer.model_dump_json()


def stage_confirmed(store: Store, version: int = 1) -> profile_repair.Receipt:
    """Stage a confirmed replacement against the current old profile and the absent shared profile."""
    digest = profile_share.config_digest(store.root / profile_share.PROFILE)
    return profile_repair.stage(store, Profile(version=version, confirmed_at=NOW), digest, "absent")


def test_a_failed_sync_keeps_the_confirmed_replacement_and_a_healthy_retry_publishes_it(
    repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    receipt = store.root / profile_repair.RECEIPT
    with monkeypatch.context() as offline:

        def pull_fails(*_args: object) -> str:
            msg = "fetch failed"
            raise DataRepoError(msg)

        offline.setattr(DataRepo, "pull", pull_fails)
        assert setup.run(repo, [], yes=True, local_files="no") == 1
    out = capsys.readouterr().out
    assert "could not be synced" in out
    assert str(receipt) in out
    assert "run setup again" in out
    assert receipt.exists()
    assert source.read_text() == BAD_EFFORT
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert setup.run(repo, [], yes=False, local_files="no") == 0  # healthy again: published without a new ask
    assert "Profile v" in capsys.readouterr().out
    assert not receipt.exists()
    assert (store.root / profile_share.ROLES_MOVED).exists()


def confirmed_profile(**changes: object) -> dict:
    return Profile(version=1, confirmed_at=NOW).model_dump(mode="json") | changes


def pending_receipt(store: Store, profile: dict) -> Path:
    """A pending repair receipt as an older build staged it: its embedded profile as given, unmigrated."""
    digest = profile_share.config_digest(store.root / profile_share.PROFILE)
    receipt = store.root / profile_repair.RECEIPT
    body = {
        "format": 1, "id": "a" * 32, "scope": profile_repair.scope(store), "source": digest, "target": "absent",
        "profile": profile,
    }  # fmt: skip
    receipt.write_text(json.dumps(body))
    return receipt


def test_a_pending_repair_receipt_with_an_old_profile_is_refused_and_kept(repo: Path, shared_repo, monkeypatch) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    receipt = pending_receipt(store, confirmed_profile(format=4, runtime="vscode"))
    before = receipt.read_bytes()

    with pytest.raises(StoreError, match="malformed or from another version") as refused:
        profile_repair.pending(store)
    assert "unsupported format 4; OwlBear v2.56 is the last version that reads it" in str(refused.value.__cause__)
    assert receipt.read_bytes() == before
    assert source.read_text() == BAD_EFFORT
    assert not profile_share.path(store).exists()


@pytest.mark.parametrize(
    "raw",
    [
        confirmed_profile(format=profile_repair.PROFILE_FORMAT + 1),
        confirmed_profile(colour="red"),
        confirmed_profile(confirmed_at=None),
        {k: v for k, v in confirmed_profile().items() if k != "format"},
        confirmed_profile(format=4.5),
        confirmed_profile(format=4.0),
        confirmed_profile(format=True),
        confirmed_profile(format="4"),
    ],
    ids=[
        "future-format",
        "unknown-field",
        "unconfirmed",
        "no-format",
        "fractional-format",
        "float-format",
        "boolean-format",
        "string-format",
    ],
)
def test_a_pending_repair_receipt_that_is_future_or_malformed_is_still_refused_and_kept(
    repo: Path, shared_repo, monkeypatch, raw: dict
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    (store.root / profile_share.PROFILE).write_text(BAD_EFFORT)
    receipt = pending_receipt(store, raw)
    before = receipt.read_bytes()

    with pytest.raises(StoreError, match="malformed or from another version"):
        profile_repair.pending(store)
    assert receipt.read_bytes() == before


@pytest.mark.parametrize("replacement", ["new-id", "same-id-new-profile"])
def test_replaced_receipt_id_or_profile_is_refused_before_storage_changes(
    repo: Path, shared_repo, monkeypatch, tmp_path, replacement
) -> None:
    _data, remote = shared_repo
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    first = stage_confirmed(store, version=1)
    receipt = store.root / profile_repair.RECEIPT
    newer = profile_repair.Receipt(
        format=1,
        id="b" * 32 if replacement == "new-id" else first.id,
        scope=profile_repair.scope(store),
        source=first.source,
        target="absent",
        profile=Profile(version=2, confirmed_at=NOW),
    )
    receipt.write_text(newer.model_dump_json())
    before = receipt.read_bytes()
    real_write = Store.write_profile
    writes: list[str] = []

    def spy(self: Store, *args: object, **kwargs: object) -> str:
        writes.append("write")
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Store, "write_profile", spy)
    with pytest.raises(StoreError, match="replaced or removed"):
        profile_repair.publish(store, first, resumed=False)
    assert writes == ["write"]
    assert receipt.read_bytes() == before
    assert source.read_text() == BAD_EFFORT
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    _, landed = clone_profile(remote, tmp_path / "after", store.name)
    assert landed is None


def test_a_receipt_replaced_during_publication_is_not_retired(repo: Path, shared_repo, monkeypatch) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    first = stage_confirmed(store, version=1)
    receipt = store.root / profile_repair.RECEIPT
    newer = profile_repair.Receipt(
        format=1,
        id="c" * 32,
        scope=profile_repair.scope(store),
        source=first.source,
        target="absent",
        profile=Profile(version=2, confirmed_at=NOW),
    )
    real_write = Store.write_profile

    def replace_after_write(self: Store, *args: object, **kwargs: object) -> str:
        notice = real_write(self, *args, **kwargs)
        receipt.write_text(newer.model_dump_json())  # a newer confirmed replacement lands after this publication
        return notice

    monkeypatch.setattr(Store, "write_profile", replace_after_write)
    with pytest.raises(StoreError, match="replaced or removed"):
        profile_repair.publish(store, first, resumed=False)
    assert not (store.root / profile_share.ROLES_MOVED).exists()
    assert source.read_text() == BAD_EFFORT
    assert receipt.read_text() == newer.model_dump_json()


@pytest.mark.parametrize(
    "damage", ["fifo", "directory", "symlink", "empty_source", "bad_target", "blank_scope", "no-format"]
)
def test_an_unreadable_or_invalid_receipt_is_refused_by_name_before_any_change(
    damage: str, repo: Path, shared_repo, monkeypatch, capsys
) -> None:
    if damage == "no-format":
        store = shared_project(repo, shared_repo, monkeypatch)
        (store.root / profile_share.PROFILE).write_text(BAD_EFFORT)
        stage_confirmed(store)
        receipt = store.root / profile_repair.RECEIPT
    else:
        store, receipt = refused_repair_receipt(repo, shared_repo, monkeypatch, capsys)
    if damage == "fifo":
        receipt.unlink()
        os.mkfifo(receipt)
    elif damage == "directory":
        receipt.unlink()
        receipt.mkdir()
    elif damage == "symlink":
        elsewhere = receipt.parent / "elsewhere.json"
        elsewhere.write_bytes(receipt.read_bytes())
        receipt.unlink()
        receipt.symlink_to(elsewhere)
    elif damage == "no-format":
        data = json.loads(receipt.read_text())
        del data["format"]
        receipt.write_text(json.dumps(data))
    else:
        key, value = {"empty_source": ("source", ""), "bad_target": ("target", ""), "blank_scope": ("scope", "")}[
            damage
        ]
        data = json.loads(receipt.read_text())
        data[key] = value
        receipt.write_text(json.dumps(data))
    source_before = (store.root / profile_share.PROFILE).read_bytes()
    target = profile_share.path(store)
    target_before = target.read_bytes() if target.exists() else None
    receipt_before = receipt.read_bytes() if damage == "no-format" else None
    calls = probed_repair(monkeypatch)
    with pytest.raises(StoreError) as info:
        setup.run(repo, [], yes=False, local_files="no")
    assert str(receipt) in str(info.value)
    assert calls == []
    assert (store.root / profile_share.PROFILE).read_bytes() == source_before
    assert (target.read_bytes() if target.exists() else None) == target_before
    if damage == "no-format":
        assert receipt.read_bytes() == receipt_before
        _, landed = clone_profile(shared_repo[1], repo.parent / "after", store.name)
        assert landed is None


# Finding 6: a legacy claim is won only by its own published nonce, never by an equal absent basis


def other_logical_store(store: Store, tmp_path: Path, name: str) -> Store:
    """A second logical shared repository (another origin, no network) on the same private root."""
    other = tmp_path / name
    subprocess.run(  # noqa: S603 - Fixture Git init argv with other operands; no shell.
        [resolve_git_executable(), "init", "-q", "-b", "main", str(other)], check=True
    )
    origin = f"https://github.com/acme/{name}.git"
    subprocess.run(  # noqa: S603 - Fixture Git remote argv with origin/other operands; no shell.
        [resolve_git_executable(), "-C", str(other), "remote", "add", "origin", origin], check=True
    )
    return Store(store.root, DataRepo(other), store.name)


def stage_in_thread(store: Store, digest: str) -> tuple[threading.Thread, dict[str, object]]:
    """Stage a second confirmed replacement on another thread, keeping its outcome instead of raising it."""
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["receipt"] = profile_repair.stage(store, Profile(version=2, confirmed_at=NOW), digest, "absent")
        except StoreError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def test_a_second_logical_repair_waits_for_the_first_stage_on_the_same_private_root(
    repo: Path, shared_repo, monkeypatch, tmp_path
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    digest = profile_share.config_digest(source)
    other = other_logical_store(store, tmp_path, "other-data")
    real_atomic_write = profile_repair.atomic_write
    seen: dict[str, object] = {}

    def stage_second_while_first_writes(path: Path, text: str) -> None:
        if "thread" not in seen:
            thread, outcome = stage_in_thread(other, digest)
            thread.join(0.5)
            seen.update(thread=thread, outcome=outcome, blocked=thread.is_alive())
        real_atomic_write(path, text)

    monkeypatch.setattr(profile_repair, "atomic_write", stage_second_while_first_writes)
    first = stage_confirmed(store, version=1)
    thread = seen["thread"]
    assert isinstance(thread, threading.Thread)
    assert seen["blocked"] is True  # the second stage waits for the first receipt's lock
    thread.join(5)
    assert not thread.is_alive()
    error = seen["outcome"]["error"]  # type: ignore[index]
    assert isinstance(error, StoreError)
    assert "already pending" in str(error)
    pending_receipt = profile_repair.pending(store)
    assert pending_receipt is not None
    assert pending_receipt.id == first.id


def test_a_second_logical_repair_waits_while_the_first_publication_finishes_on_the_same_private_root(
    repo: Path, shared_repo, monkeypatch, tmp_path
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    digest = profile_share.config_digest(source)
    first = stage_confirmed(store, version=1)
    other = other_logical_store(store, tmp_path, "other-data")
    real_retire = roles_move.retire_source
    seen: dict[str, object] = {}

    def stage_second_while_first_finishes(retiring: Store) -> None:
        thread, outcome = stage_in_thread(other, digest)
        thread.join(0.5)
        seen.update(thread=thread, outcome=outcome, blocked=thread.is_alive())
        real_retire(retiring)

    monkeypatch.setattr(roles_move, "retire_source", stage_second_while_first_finishes)
    profile_repair.publish(store, first, resumed=False)
    thread = seen["thread"]
    assert isinstance(thread, threading.Thread)
    assert seen["blocked"] is True  # the second stage waits for the first receipt's lock while it finishes
    thread.join(5)
    assert not thread.is_alive()
    assert "error" not in seen["outcome"]  # type: ignore[operator]
    second = seen["outcome"]["receipt"]  # type: ignore[index]
    assert isinstance(second, profile_repair.Receipt)
    assert second.id != first.id
    assert profile_repair.pending(other) == second  # the second logical repository sees its own receipt
    assert (store.root / profile_share.ROLES_MOVED).exists()


@pytest.mark.parametrize("failing", ["fstat", "read"])
def test_a_receipt_read_failure_closes_its_descriptor_once_and_names_the_receipt(
    repo: Path, shared_repo, monkeypatch, failing: str
) -> None:
    store = shared_project(repo, shared_repo, monkeypatch)
    source = store.root / profile_share.PROFILE
    source.write_text(BAD_EFFORT)
    stage_confirmed(store, version=1)
    receipt = store.root / profile_repair.RECEIPT
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(path: object, *args: object, **kwargs: object) -> int:
        fd = real_open(path, *args, **kwargs)  # type: ignore[arg-type]
        if os.fspath(path) == str(receipt):  # type: ignore[arg-type]
            opened.append(fd)
        return fd

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def fault(*_args: object) -> object:
        msg = "disk fault"
        raise OSError(msg)

    # Patched only around the read: pytest's own output capture calls os.fstat once the test body ends.
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", spy_open)
        patch.setattr(os, "close", spy_close)
        patch.setattr(os, failing, fault)
        with pytest.raises(StoreError) as caught:
            profile_repair._read(store)  # noqa: SLF001 - the descriptor lifetime is the probe's subject
    assert str(receipt) in str(caught.value)
    assert len(opened) == 1
    assert closed.count(opened[0]) == 1


def clone_as(remote: Path, tmp_path: Path, name: str, project: str = "shop-site") -> tuple[Store, Profile]:
    """A separate checkout of *remote* named *name*, another clone of the same shared record with its own identity."""
    second = tmp_path / name
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with remote/second operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(remote), str(second)], check=True, capture_output=True
    )
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        subprocess.run(  # noqa: S603 - Fixture Git config argv with key/second/value operands; no shell.
            [resolve_git_executable(), "-C", str(second), "config", key, value], check=True
        )
    fresh = Store(tmp_path / f"{name}-store", DataRepo(second), project)
    return fresh, fresh.read_profile()
