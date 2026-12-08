import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry, RoleModel
from owlbear_delivery_next.change_contracts.tools import Worktree
from owlbear_delivery_next.commands import cli
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.settings import carried, profile, roles
from owlbear_delivery_next.settings.config import Agent, GlobalLayer, Layer, resolve
from owlbear_delivery_next.state_store.store import Store, StoreError

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("session", "model", "effort"),
    [
        (StepKind.PLAN, "claude-opus-5.5", "high"),
        (StepKind.BUILD, "claude-opus-5.5", "medium"),
        (StepKind.CHECK, "claude-haiku-5.5", "low"),
        (StepKind.REVIEW, "gpt-6.1-sol", "xhigh"),
        ("visual-review", "gpt-6.1-sol", "xhigh"),
        ("plan-challenge", "gpt-6.1-sol", "high"),
        ("brief-challenge", "gpt-6.1-sol", "high"),
    ],
)
def test_each_session_runs_with_its_roles_model_and_effort(session, model, effort):
    assert roles.chosen(resolve(None, Layer()), session) == RoleModel(model=model, effort=effort)


def test_plan_challenge_is_the_challenger_not_the_planner():
    settings = resolve(None, Layer(agents={"planner": Agent(model="p", effort="low")}))
    assert roles.chosen(settings, StepKind.PLAN) == RoleModel(model="p", effort="low")
    assert roles.chosen(settings, "plan-challenge") == carried.MODELS["challenger"]


@pytest.mark.parametrize(
    ("instructions", "skills", "memory", "guard"),
    [(False, False, False, "strict"), (True, False, True, "standard"), (False, True, True, "lenient"),
     (True, True, False, "off")],
)  # fmt: skip
def test_the_user_config_reaches_a_step_as_set_the_project_over_global(instructions, skills, memory, guard):
    expected = roles.UserConfig(instructions=instructions, skills=skills, memory=memory, guard=guard)
    switches = {"load_user_instructions": instructions, "load_user_skills": skills, "load_user_memory": memory}
    chosen = switches | {"guard_level": guard}
    assert roles.user_config(resolve(GlobalLayer(**chosen), Layer())) == expected
    other = "off" if guard == "strict" else "strict"
    flipped = GlobalLayer(**{key: not value for key, value in switches.items()}, guard_level=other)
    assert roles.user_config(resolve(flipped, Layer(**chosen))) == expected


def test_a_project_override_wins_and_is_marked_in_the_table():
    settings = resolve(None, Layer(agents={"builder": Agent(model="m-1", effort="low")}))
    assert roles.chosen(settings, StepKind.BUILD) == RoleModel(model="m-1", effort="low")
    assert roles.chosen(settings, StepKind.REVIEW) == carried.MODELS["reviewer"]
    assert "builder: m-1 effort low (project)" in roles.table(settings)
    assert "reviewer: gpt-6.1-sol effort xhigh\n" in roles.table(settings)


def test_a_role_override_parses_a_model_with_colons():
    assert roles.parse("reviewer=vendor:model:xhigh") == ("reviewer", RoleModel(model="vendor:model", effort="xhigh"))


@pytest.mark.parametrize(
    "text",
    [
        "boss=m:high",
        "builder=m:extreme",
        "builder=:high",
        "builder=   :high",
        "builder",
        "builder=m",
    ],
)
def test_an_invalid_override_is_refused(text, capsys):
    with pytest.raises(ValueError, match=r"role must be|expected ROLE"):
        roles.parse(text)
    with pytest.raises(SystemExit) as exc:
        cli.main(["profile", "--role", text])
    assert exc.value.code == 2
    assert "--role" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("model", "effort"),
    [(" ", "high"), ("auto", "high"), ("AUTO", "low"), ("m", "extreme")],
)
def test_a_role_model_is_refused_everywhere_it_is_built(tmp_path, model, effort):
    refused = r"model must not be empty|must be named|literal_error|Input"
    with pytest.raises(ValueError, match=refused):
        RoleModel(model=model, effort=effort)
    raw = Profile().model_dump(mode="json") | {"format": 1, "roles": {"builder": {"model": model, "effort": effort}}}
    (tmp_path / "profile.json").write_text(json.dumps(raw))
    with pytest.raises(StoreError, match="cannot be migrated"):
        Store(tmp_path).read_profile()


def test_a_profile_stored_with_the_retired_runtime_switch_loads_without_it(tmp_path):
    raw = Profile().model_dump(mode="json") | {"format": 2, "runtime": "vscode"}
    (tmp_path / "profile.json").write_text(json.dumps(raw))
    assert Store(tmp_path).read_profile() == Profile()


def test_luna_low_and_haiku_medium_load_and_the_defaults_are_valid():
    assert roles.parse("builder=gpt-6-luna:low") == ("builder", RoleModel(model="gpt-6-luna", effort="low"))
    assert roles.parse("reviewer=claude-haiku-5.5:medium")[1].effort == "medium"
    assert all(RoleModel.model_validate(rm.model_dump()) == rm for rm in carried.MODELS.values())


def test_sdk_options_carry_the_model_reasoning_effort_and_context_tier():
    rm = roles.chosen(resolve(None, Layer()), StepKind.BUILD)
    cfg = sdk_adapter.Session(
        StepKind.BUILD, Path(), "s1", "m", resume=False, policy=Policy(Path()), observe=Worktree, checks=(),
        model=rm.model, effort=rm.effort, context=rm.context,
    )  # fmt: skip
    opts = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    inference = opts["inference"]
    assert (opts["model"], inference["reasoning_effort"], inference["context_tier"]) == (
        "claude-opus-5.5",
        "medium",
        None,
    )
    long = roles.chosen(resolve(None, Layer(agents={"builder": Agent(context="long")})), StepKind.BUILD)
    cfg = dataclasses.replace(cfg, context=long.context)
    opts = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    assert opts["inference"]["context_tier"] == "long_context"  # the default tier is left to the runtime, as before


@pytest.mark.parametrize("kind", sorted(sdk_adapter.ROLES))
def test_every_role_runs_autopilot_and_only_delivery_can_ask_the_owner(kind):
    cfg = sdk_adapter.Session(kind, Path(), "s1", "m", resume=True, policy=Policy(Path()), observe=Worktree, checks=())
    opts = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    # The runtime's own question tool; N10's request is ask_question.
    assert opts["tools"]["excluded_tools"] == ["ask_user"]
    assert "on_user_input_request" not in opts.get("interaction", {})
    assert opts["agents"]["selected"] == f"owlbear-{sdk_adapter.ROLES[kind]}"  # TD-169
    assert tools.ASK.name in {t.name for t in opts["tools"]["definitions"]}
    st = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None))  # noqa: SLF001
    question = {
        "question": "Which key?",
        "why": "owner's",
        "options": [
            {"label": "A", "effect": "a", "action": "continue"},
            {"label": "B", "effect": "b", "action": "continue"},
        ],
    }
    asked = st._handle(tools.ASK, SimpleNamespace(arguments=question))  # noqa: SLF001
    late = st._handle(tools.ASK, SimpleNamespace(arguments=question))  # noqa: SLF001
    assert (asked.result_type, late.result_type, st.run.ending) == ("success", "rejected", "ask")


def rules(strict: str, resolution: str) -> Profile:
    def known(v):
        return ProfileEntry(state="known", value=v, evidence="rules")

    return Profile(
        entries={profile.DEFAULT: known("main"), profile.STRICT: known(strict), profile.RESOLUTION: known(resolution)}
    )


@pytest.mark.parametrize(
    ("strict", "resolution", "expected"),
    [
        ("yes", "yes", []),
        (
            "no",
            "no",
            [
                (
                    "GitHub does not require branches to be up to date or conversation resolution on main. Delivery "
                    "checks both itself; turning them on in the repository settings closes the last gap."
                )
            ],
        ),
        (
            "yes",
            "no",
            [
                (
                    "GitHub does not require conversation resolution on main. Delivery checks this itself; turning it "
                    "on in the repository settings closes the last gap."
                )
            ],
        ),
    ],
)
def test_the_project_api_serves_a_note_for_each_rule_github_does_not_require(tmp_path, strict, resolution, expected):
    class Host:
        maintenance = None
        wake = SimpleNamespace(set=lambda: None)
        record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106
        failed = ""  # its last pass passed

    store = Store(tmp_path)
    store.write_profile(rules(strict, resolution))
    app = TestClient(
        api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert app.get("/api/next/project").json() == {"notes": expected}
    assert app.get("/api/next/project", headers={"authorization": "Bearer x"}).status_code == 401


def test_unknown_rules_give_no_note():
    assert profile.notes(Profile()) == []
