"""Settings recommendations, saved overrides and the work that reads them."""

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from owlbear_delivery_next.change_contracts.inbox import Recovery
from owlbear_delivery_next.change_contracts.models import Brief, Change, Criterion, Plan, Step, StepKind, Task
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_contracts.round_records import RoundLoop
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.github.provider import Check
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.settings import carried, config, profile, roles, rounds
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, Prefs, resolve
from owlbear_delivery_next.state_store import settings_carry
from owlbear_delivery_next.state_store.store import read_layer
from owlbear_delivery_next.workflow_steps import cleanup, engine

SWITCHES = ("load_user_instructions", "load_user_skills", "load_user_memory")


@pytest.fixture
def no_base(monkeypatch):
    monkeypatch.setattr(config, "BASE", None)


@pytest.mark.usefixtures("no_base")
def test_code_recommendations_resolve_below_saved_values_with_no_test_base():
    empty = resolve(None, Layer())
    expected = config.RECOMMENDED
    for role, row in expected.agents.items():
        assert empty.agent(role).model_dump() == row.model_dump()
        for field, value in row.model_dump().items():
            assert empty.sources.get(f"agents.{role}.{field}") == (None if value is None else "default")
    assert (empty.sessions, empty.sources["sessions"]) == (expected.sessions, "default")
    assert (empty.memory, empty.prefs, empty.curator_threshold) == (expected.memory, expected.prefs, 95)
    assert {getattr(empty, key) for key in SWITCHES} == {False}
    inactive = {"agents.picker.max_rounds", "agents.planner.challenge_wait"}
    assert not inactive & empty.sources.keys()
    assert empty.model_dump()["agents"]["builder"]["model"] == "claude-opus-5.5"
    assert empty.final_review.model_dump() == empty.agent("builder").model_dump(
        include=set(config.RoundPolicy.model_fields)
    )

    builder = carried.layer().agents["builder"]
    some = resolve(GlobalLayer(agents={"builder": builder}, sessions=3), Layer())
    assert (some.agent("builder").model, some.sessions, some.sources["sessions"]) == ("claude-opus-5.5", 3, "global")
    assert some.sources["agents.builder.model"] == "global"
    assert {some.sources[f"final_review.{field}"] for field in config.RoundPolicy.model_fields} == {"builder"}
    assert roles.chosen(some, StepKind.REVIEW).model == "gpt-6.1-sol"
    assert "reviewer: gpt-6.1-sol effort xhigh" in roles.table(some)


def change(kind: StepKind) -> Change:
    return Change(
        slug="c1",
        brief=Brief(version=1, approved_version=1, challenged=1, criteria=[Criterion(id="AC-1", text="works")]),
        plan=Plan(tasks=[Task(id="t1", title="one", scope=["a"])]),
        step=Step(kind=kind, task="t1" if kind in {StepKind.BUILD, StepKind.REVIEW} else None),
    )


@pytest.mark.parametrize(("kind", "mode"), [(StepKind.REVIEW, None), (StepKind.SHAPE, "challenge")])
def test_a_saved_settings_stop_can_still_recover_the_same_step(kind, mode):
    c = change(kind)
    c.step.mode = mode
    now = datetime.now(UTC)
    old = engine.blocked(
        f"state:{kind}:settings-unset",
        "This step needs settings that are not set. Fill them in on the Settings page, then run the step again",
        "",
        now,
        "The step stopped because settings it needs were not set.",
    )
    stopped = Change.model_validate_json(loop.apply(c, old, now).model_dump_json())
    again = Recovery(at=now, action=stopped.stop.action, stop_at=stopped.stop.at)
    done, step = loop.schedule(stopped, [again], now)
    assert done.stop is None
    assert (step.kind, step.task, step.mode) == (kind, c.step.task, mode)


def _git(root, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607


@pytest.mark.usefixtures("no_base")
def test_saved_global_choices_win_and_later_values_resolve_from_code(shared_repo):
    shared = DataRepo(shared_repo[0])
    shared.global_path.write_text(carried.layer().model_dump_json())
    prefs = {f"prefs.{key}" for key in config.Prefs.model_fields}
    later = {f"agents.quality-judge.{f}" for f in ("model", "effort", "context", "minutes", "subagents")}
    later |= set(SWITCHES)
    later |= {f"memory.{name}" for name in config.MemoryValues.model_fields}
    later |= {"github_account", "agents.shaper.challenge_wait"}
    settings = resolve(read_layer(shared.global_path, GlobalLayer), Layer())
    assert {key for key, source in settings.sources.items() if source == "default"} == prefs | later | {
        "data",
        "preparations",
    }
    assert settings.agent("builder").model == carried.layer().agents["builder"].model
    assert settings.sources["agents.builder.model"] == "global"


@pytest.mark.usefixtures("no_base")
def test_partial_roles_keep_their_overrides_and_resolve_active_fields():
    fields = ("model", "effort", "context")
    shaper = carried.layer().agents["shaper"].model_dump(include={*fields, *config.RoundPolicy.model_fields})
    shaper["challenge_wait"] = 15  # the brief loop's wait before Delivery starts a missing challenge
    agents = {"shaper": config.Agent.model_validate(shaper)}
    some = resolve(GlobalLayer(agents=agents), Layer())
    assert some.agent("shaper").max_rounds is not None
    assert roles.limit(some, "amendment-prepare") == 2400
    assert roles.subagents(some, "amendment-prepare") is True
    assert some.sources["agents.shaper.challenge_wait"] == "global"
    assert some.sources["agents.shaper.minutes"] == "default"
    picker = carried.layer().agents["picker"].model_dump(include=set(fields))
    resolved = resolve(GlobalLayer(agents={"picker": config.Agent.model_validate(picker)}), Layer())
    assert resolved.agent("picker").minutes == 10
    assert resolved.agent("picker").effort == picker["effort"]
    assert resolved.agent("picker").max_rounds is None


def test_sync_leaves_corrupt_unsaved_global_untouched(shared_repo):
    shared = DataRepo(shared_repo[0])
    head = _git(shared.root, "rev-parse", "HEAD")
    shared.global_path.write_text("{ not json")
    assert "the global settings have an edit that is not saved" in settings_carry.sync(shared)
    assert (_git(shared.root, "rev-parse", "HEAD"), shared.global_path.read_text()) == (head, "{ not json")


@pytest.mark.usefixtures("no_base")
def test_a_loop_reads_only_round_values_and_a_pinned_loop_never_reads_them_again():
    rounds_only = config.Agent.model_validate(carried.layer().agents["planner"].model_dump(
        include=set(config.RoundPolicy.model_fields)))  # fmt: skip
    rounds_only.max_findings = 12
    settings = resolve(GlobalLayer(agents={"planner": rounds_only}), Layer())
    assert rounds.policy(settings, "plan", "planner").max_findings == 12

    c = change(StepKind.PLAN)
    pinned = rounds.pinned(c, "plan", settings, "planner")
    c.loops["plan"] = RoundLoop(subject="plan", policy=pinned)
    cleared = resolve(None, Layer())  # the owner cleared the planner's rounds since the loop started
    assert rounds.pinned(c, "plan", cleared, "planner") == pinned
    assert rounds.loop(c, "plan", cleared, "planner").policy == pinned
    assert rounds.pinned(change(StepKind.PLAN), "plan", cleared, "planner").max_findings == 10


@pytest.mark.usefixtures("no_base")
def test_round_values_that_do_not_hold_together_are_refused_while_the_role_is_incomplete():
    bad = config.Agent(max_rounds=3, max_findings=10, last_round_at=8, ask_owner_at=7)  # its model unset
    with pytest.raises(ValidationError, match="must be below"):
        resolve(GlobalLayer(agents={"shaper": bad}), Layer())


@pytest.mark.usefixtures("no_base")
def test_each_final_review_limit_can_override_the_builder_independently():
    some = resolve(GlobalLayer(final_review=config.FinalReview(max_rounds=5)), Layer())
    assert some.final_review.model_dump() == {
        "max_rounds": 5,
        "max_findings": 10,
        "last_round_at": 4,
        "ask_owner_at": 7,
    }
    assert some.sources["final_review.max_rounds"] == "global"
    assert some.sources["final_review.max_findings"] == "builder"


def _target_ctx(settings, checks: tuple[Check, ...]) -> tuple[engine.Ctx, SimpleNamespace]:
    declared = ProfileEntry(state="known", value="ci", evidence=f"{profile.CONFIRMED}; owner")
    gh = SimpleNamespace(observe_commit_checks=lambda _repo, _sha: checks)
    store = SimpleNamespace(settings=lambda: settings)
    ctx = engine.Ctx(store=store, lock=None, repo=Path(), profile=Profile(entries={profile.DECLARED: declared}),
                     gh=gh, now=datetime.now(UTC))  # fmt: skip
    return ctx, SimpleNamespace(merged=True, merge_commit_sha="abc123")


@pytest.mark.usefixtures("no_base")
def test_a_missing_target_check_waits_under_the_default_or_explicit_window():
    poll_only = resolve(None, Layer(prefs=Prefs(ci_poll_seconds=60)))
    running = (Check(name="ci", status="in_progress"),)
    ctx, pr = _target_ctx(poll_only, running)
    _, result = cleanup.target_check(ctx, change(StepKind.REVIEW), pr)
    assert result is not None  # still waiting on the running check, with no owner question

    ctx, pr = _target_ctx(poll_only, ())
    _, result = cleanup.target_check(ctx, change(StepKind.REVIEW), pr)
    assert result is not None
    assert "5 min" in result.reason

    windowed = resolve(None, Layer(prefs=Prefs(ci_poll_seconds=60, ci_start_window_seconds=600)))
    ctx, pr = _target_ctx(windowed, ())
    _, result = cleanup.target_check(ctx, change(StepKind.REVIEW), pr)
    assert result is not None
    assert "10 min" in result.reason
