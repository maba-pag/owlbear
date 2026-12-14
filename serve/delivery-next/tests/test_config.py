import json
import subprocess
import threading

import pytest
from pydantic import ValidationError

from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.profile_record import PROFILE_FORMAT, Profile, ProfileEntry, RoleModel
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.settings import carried, roles
from owlbear_delivery_next.settings.config import CONFIG_FORMAT, Agent, GlobalLayer, Layer, resolve
from owlbear_delivery_next.state_store import profile_share, project_home, roles_move
from owlbear_delivery_next.state_store import store as store_mod
from owlbear_delivery_next.state_store.store import Store, StoreError, read_layer, update_layer


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(  # noqa: S603 - Fixture Git init argv with literal operands; no shell.
        [resolve_git_executable(), "init", "-q"], cwd=root, check=True
    )
    return root


def test_each_field_is_layered_and_only_none_inherits_while_lists_replace():
    defaults = resolve(None, Layer())
    assert (defaults.widths, defaults.pr_labels, defaults.pr_marker) == ([1280, 1920, 2400], [], True)
    glob = GlobalLayer(
        agents={"builder": Agent(model="g-1", effort="high"), "reviewer": Agent(context="long")},
        widths=[1280, 1920],
        pr_labels=["owlbear"],
        pr_marker=True,
    )
    proj = Layer(agents={"builder": Agent(effort="low")})
    eff = resolve(glob, proj)

    b = eff.agents["builder"]
    assert (b.model, b.effort, b.context) == ("g-1", "low", "default")
    assert eff.widths == [1280, 1920]
    assert eff.agents["reviewer"].model == carried.MODELS["reviewer"].model
    assert eff.sources["agents.builder.model"] == "global"
    assert eff.sources["agents.builder.effort"] == "project"
    assert eff.sources["agents.reviewer.model"] == "default"
    assert (eff.agents["reviewer"].context, eff.pr_labels, eff.pr_marker) == ("long", ["owlbear"], True)
    mine = resolve(glob, Layer(pr_labels=["release:minor"], pr_marker=False))
    assert (mine.pr_labels, mine.pr_marker, mine.sources["pr_labels"]) == (["release:minor"], False, "project")
    proj = Layer(agents={"reviewer": Agent(context="default")}, pr_labels=[], pr_marker=False)
    eff = resolve(glob, proj)
    assert (eff.agents["reviewer"].context, eff.pr_labels, eff.pr_marker) == ("default", [], False)
    assert resolve(GlobalLayer(pr_marker=False), Layer()).sources["pr_marker"] == "global"


@pytest.mark.parametrize(
    "raw",
    [
        {"agents": {"builder": {"model": "auto"}}},
        {"agents": {"builder": {"model": " "}}},
        {"agents": {"boss": {"effort": "low"}}},
        {"agents": {"builder": {"effort": "extreme"}}},
        {"agents": {"builder": {"context": 400_000}}},
        {"agents": {"builder": {"categories": ["teleport"]}}},
        {"agents": {"builder": {"runtime": "cloud"}}},
        {"runtimes": {"cloud": True}},
        {"widths": []},
        {"widths": [1000]},
        {"widths": [2401]},
        {"visible": True},
        {"curator_threshold": 90},
        {"colour": "red"},
        {"agents": {"builder": {"context": True}}},
        {"runtimes": {"sdk": "false"}},
        {"format": 99},
        {"agents": {"builder": {"minutes": 0}}},
        {"agents": {"builder": {"minutes": 481}}},
        {"agents": {"builder": {"minutes": "40"}}},
        {"pr_labels": ["a", "a"]},
        {"pr_labels": [""]},
        {"pr_labels": [" release:minor"]},
        {"pr_labels": ["x" * 51]},
        {"pr_marker": "off"},
    ],
)
def test_a_layer_refuses_anything_it_cannot_apply(raw):
    with pytest.raises(ValidationError):
        Layer.model_validate(raw)


def test_the_curators_threshold_is_95_percent_at_first_and_set_only_globally():
    """TD-400 and the owner's 2026-10-22 answer: one global value, on the Settings page."""
    assert (resolve(None, Layer()).curator_threshold, resolve(None, Layer()).sources["curator_threshold"]) == (
        95, "default"
    )  # fmt: skip
    eff = resolve(GlobalLayer(curator_threshold=90), Layer())
    assert (eff.curator_threshold, eff.sources["curator_threshold"]) == (90, "global")
    for wrong in (49, 101):
        with pytest.raises(ValidationError):
            GlobalLayer(curator_threshold=wrong)


def test_session_time_limits_are_doubled_by_default_and_set_per_role_globally_or_per_project():
    """TD-286: planner 30, preparer 30, builder 40, reviewer 20 minutes; each a role setting."""
    base = resolve(None, Layer())
    assert {r: base.agents[r].minutes for r in ("planner", "preparer", "builder", "reviewer")} == {
        "planner": 30, "preparer": 30, "builder": 40, "reviewer": 20
    }  # fmt: skip
    glob = GlobalLayer(agents={"builder": Agent(minutes=60), "reviewer": Agent(minutes=25)})
    eff = resolve(glob, Layer(agents={"builder": Agent(minutes=90)}))

    assert (eff.agents["builder"].minutes, eff.agents["reviewer"].minutes) == (90, 25)
    assert (eff.sources["agents.builder.minutes"], eff.sources["agents.reviewer.minutes"]) == ("project", "global")
    assert roles.limit(eff, StepKind.BUILD) == 5400.0
    assert roles.limit(eff, "design-review") == 20 * 60.0
    assert roles.limit(eff, "plan-challenge") == 20 * 60.0


def test_a_project_layer_round_trips_and_concurrent_saves_are_never_lost(repo, monkeypatch):
    store = Store.open(repo)
    assert store.read_config() == Layer()
    entered, other_read = threading.Event(), threading.Event()
    original = store_mod.read_layer

    def spy(path, model):
        layer = original(path, model)
        if threading.current_thread() is second:
            other_read.set()  # the second writer now holds its snapshot
        return layer

    def slow(cur: Layer) -> Layer:
        entered.set()
        other_read.wait(1)  # without the lock the other writer reads the stale layer here
        return cur.model_copy(update={"widths": [1280]})

    monkeypatch.setattr(store_mod, "read_layer", spy)
    first = threading.Thread(target=owner_save, args=(store, slow))
    second = threading.Thread(
        target=owner_save,
        args=(store, lambda cur: cur.model_copy(update={"agents": {"builder": Agent(effort="low")}})),
    )
    first.start()
    assert entered.wait(5)
    second.start()
    first.join(5)
    second.join(5)

    got = store.read_config()
    assert (got.widths, got.agents["builder"].effort) == ([1280], "low")
    assert roles.chosen(store.settings(), StepKind.BUILD).effort == "low"


def test_an_invalid_save_writes_nothing(repo):
    store = Store.open(repo)
    owner_save(store, lambda cur: cur.model_copy(update={"widths": [1280]}))
    saved = (store.root / "config.json").read_bytes()
    for bad in ({"widths": [999]}, {"format": 99}):
        with pytest.raises(ValidationError):
            owner_save(store, lambda cur, bad=bad: cur.model_copy(update=bad))
    assert (store.root / "config.json").read_bytes() == saved


def test_the_global_layer_is_read_and_saved_where_the_caller_says(tmp_path):
    path = tmp_path / "global" / "config.json"
    assert read_layer(path, GlobalLayer) == GlobalLayer()
    update_layer(path, GlobalLayer, lambda cur: cur.model_copy(update={"pr_marker": False}))
    assert read_layer(path, GlobalLayer).pr_marker is False
    path.write_text(json.dumps({"format": 99}))
    with pytest.raises(StoreError, match="newer"):
        read_layer(path, GlobalLayer)


def test_a_stored_layer_from_before_the_window_runtime_loads_without_its_settings(tmp_path):
    path = tmp_path / "global" / "config.json"
    path.parent.mkdir(parents=True)
    old = {
        "format": 12,
        "widths": [1600],
        "runtimes": {"sdk": True, "window": False},
        "visible": True,
        "agents": {"builder": {"model": "g-1", "runtime": "window", "visible": False, "categories": ["browser"]}},
    }
    path.write_text(json.dumps(old))

    layer = read_layer(path, GlobalLayer)
    assert (layer.format, layer.widths, layer.agents["builder"]) == (CONFIG_FORMAT, [1600], Agent(model="g-1"))
    assert not {"runtimes", "visible"} & set(layer.model_dump())


@pytest.mark.parametrize(
    "retired",
    [
        {"runtimes": {"cloud": True}},
        {"visible": "yes"},
        {"agents": {"builder": {"runtime": "vscode"}}},
        {"agents": {"builder": {"categories": ["teleport"]}}},
    ],
)
def test_a_retired_window_setting_the_format_never_allowed_is_refused_not_dropped(tmp_path, retired):
    path = tmp_path / "global" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"format": 14, "widths": [1600]} | retired))

    with pytest.raises(StoreError, match=f"cannot be migrated to format {CONFIG_FORMAT}"):
        read_layer(path, GlobalLayer)


@pytest.mark.parametrize("damaged", [b"", b'{"format": 1, "agents": {"builder": {"model": "x\xff"}}}'])
def test_an_existing_layer_that_is_empty_or_not_utf8_is_refused_not_read_as_defaults(tmp_path, damaged):
    path = tmp_path / "config.json"
    path.write_bytes(damaged)
    with pytest.raises(StoreError, match="unreadable"):
        read_layer(path, Layer)


def owner_save(store: Store, change) -> str:
    """The owner's current-revision save, as the settings page makes it."""
    return store.save(store.config_path, Layer, change, "owner")


def _old_profile(root, roles_: object) -> None:
    root.mkdir(parents=True, exist_ok=True)
    raw = {
        "format": 1,
        "version": 3,
        "confirmed_at": "2026-10-01T10:00:00Z",
        "entries": {"rules": {"state": "unknown", "value": "", "evidence": "HTTP 403"}},
        "roles": roles_,
        "runtime": "vscode",
    }
    (root / "profile.json").write_text(json.dumps(raw))


@pytest.mark.parametrize("existing", [False, True], ids=["inherited-width", "own-width"])
def test_owner_role_overrides_resolve_and_clears_survive_reopening(repo, existing):
    store = Store.open(repo)
    store.write_profile(
        Profile(
            version=3,
            entries={
                "rules": ProfileEntry(state="unknown", value="", evidence="HTTP 403"),
            },
        )
    )
    owner_save(
        store,
        lambda _cur: Layer(
            agents={
                "builder": Agent(model="own" if existing else "m-1", effort="low"),
                "reviewer": Agent(model="r-1", effort="max"),
            },
            widths=[1600] if existing else None,
        ),
    )
    assert roles.chosen(store.settings(), StepKind.BUILD) == RoleModel(model="own" if existing else "m-1", effort="low")
    assert roles.chosen(store.settings(), StepKind.REVIEW) == RoleModel(model="r-1", effort="max")
    if existing:
        assert store.read_config().widths == [1600]
    assert roles.chosen(store.settings(), StepKind.PLAN) == carried.MODELS["planner"]
    saved = store.config_path.read_bytes()
    prof = Store.open(repo).read_profile()
    assert (prof.format, prof.version, prof.entries["rules"].evidence) == (PROFILE_FORMAT, 3, "HTTP 403")
    assert store.config_path.read_bytes() == saved
    owner_save(store, lambda _cur: Layer())
    fresh = Store.open(repo)
    assert roles.chosen(fresh.settings(), StepKind.REVIEW) == carried.MODELS["reviewer"]
    assert roles.chosen(fresh.settings(), StepKind.BUILD) == carried.MODELS["builder"]


def test_an_owner_clear_survives_a_fresh_reopen(repo):
    store = Store.open(repo)
    owner_save(store, lambda _cur: Layer(agents={"reviewer": Agent(model="r-1", effort="max")}))
    owner_save(store, lambda _cur: Layer())
    cleared = store.config_path.read_bytes()
    fresh = Store.open(repo)
    assert roles.chosen(fresh.settings(), StepKind.REVIEW) == carried.MODELS["reviewer"]
    assert fresh.config_path.read_bytes() == cleared


@pytest.mark.parametrize("bad", [{"builder": {"model": "auto", "effort": "low"}}, None])  # a bad role, not a mapping
def test_invalid_old_roles_are_refused_and_the_profile_is_kept(repo, bad):
    root = project_home.located(repo)
    _old_profile(root, bad)
    original = (root / "profile.json").read_bytes()
    with pytest.raises(StoreError, match="role overrides are invalid"):
        roles_move.roles_of(original, root / "profile.json")

    assert (root / "profile.json").read_bytes() == original
    assert not (root / "config.json").exists()
    assert not (root / profile_share.ROLES_MOVED).exists()


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        *[
            (json.dumps({"format": 1, "roles": bad}).encode(), "role overrides are invalid")
            for bad in (
                {"reviewer": {"model": "r-1"}},  # no effort
                {"boss": {"model": "m", "effort": "low"}},
                {"builder": {"model": "m", "effort": "low", "extra": 1}},
                [],
                False,
                0,
                "",
            )
        ],
        (b'{"format": 999, "roles": {"reviewer": {"model": "r-1", "effort": "max"}}}', None),
        (b'[{"format": 1, "roles": {}}]', None),
        (b'{"roles": {"reviewer": {"model": "r-1", "effort": "max"}}}', None),
        (b'{"format": 1, "roles": {}, "runtime": "unknown"}', None),
        (b'{"format": 1.5, "roles": {"reviewer": {"model": "r-1", "effort": "max"}}}', None),
        (b'{"format": true, "roles": {"reviewer": {"model": "r-1", "effort": "max"}}}', None),
        (
            b'{"format": "1", "roles": {"builder": {"model": "m-1", "effort": "low"}}}',
            r"state of profile\.json is unreadable",
        ),
    ],
)
def test_invalid_old_profile_roles_are_reported_without_changes(repo, raw, reason):
    root = Store.open(repo).root
    (root / "profile.json").write_bytes(raw)
    with pytest.raises(StoreError, match=reason):
        roles_move.roles_of(raw, root / "profile.json")
    root = project_home.located(repo)
    assert (root / "profile.json").read_bytes() == raw
    assert not (root / profile_share.ROLES_MOVED).exists()
    assert not (root / "config.json").exists()


def test_invalid_local_role_effort_says_the_source_remedy(shared_repo):
    repo, _remote = shared_repo
    legacy = Store.open(repo).root
    _old_profile(legacy, {"reviewer": {"model": "r-1", "effort": "bogus"}})
    with pytest.raises(StoreError) as caught:
        roles_move.roles_of((legacy / "profile.json").read_bytes(), legacy / "profile.json")
    assert "role overrides are invalid" in str(caught.value)
    assert "then reopen" in str(caught.value)

    root = project_home.located(repo)
    assert not (root / profile_share.ROLES_MOVED).exists()
    assert not (root / "config.json").exists()


def test_opening_a_current_profile_creates_no_settings(repo):
    store = Store.open(repo)
    (store.root / "profile.json").write_text(Profile().model_dump_json())
    assert Store.open(repo).read_profile() == Profile()
    assert not store.config_path.exists()
