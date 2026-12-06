"""TD-99/TD-106/TD-108/TD-111: each role has its own agent file, whose tools section explains exactly what it is
granted, whose prose names only granted tools, and which each runtime offers only what that runtime may run."""

import asyncio
import re
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest

from owlbear_delivery_next.change_contracts import approval_tools, check_proposal, project_audit_tools, tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.commands import mcp_server, setup
from owlbear_delivery_next.local_system import preload
from owlbear_delivery_next.machine_host import install
from owlbear_delivery_next.runtimes import readiness, sdk_adapter, step_input, subagents
from owlbear_delivery_next.runtimes.results import Gate
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import roles
from owlbear_delivery_next.settings.config import Layer, resolve
from owlbear_delivery_next.settings.improvement import Spotter
from owlbear_delivery_next.workflow_steps import sessions

AGENTS = (
    "builder", "planner", "reviewer", "challenger", "design-judge", "preparer", "updater", "test-reviewer",
    "test-curator", "picker", "curator", "auditor", "project-auditor", "audit-verifier", "quality-judge",
)  # fmt: skip
PENDING: set[str] = {"spotter", "retro", "retro-review"}  # every worker role has its own agent file (TD-106);
# Improvement's come with their slices (item 9)
CHAT = "shaper"  # the owner's chat agent, checked with the chat (TD-93), not a worker role
SDK_TOOLS = {  # the SDK runtime's built-in tools (tools.list, runtime research P24)
    *("bash", "read_bash", "list_bash", "stop_bash", "view", "create", "edit", "glob", "grep", "web_fetch"),
    *("task", "read_agent", "list_agents", "write_agent"),
}
MEMORY_TOOLS = {"recall_memory", "save_memory", "assess_memories"}
COPILOT_MEMORY = {"store_memory", "vote_memory"}  # the runtime's own (D-01M69EQN3KZE2QSBPH1CMDFK22)
PRODUCERS = {"planner", "preparer", "builder", "updater", "test-curator"}
CURATOR_TOOLS = {  # the memory curator's (item 5 slice 3)
    "curation_threshold", "list_memories", "read_memory", "curate_memory", "delete_memory", "make_global",
    "commit_memory_batch",
}  # fmt: skip
CHAT_TOOLS = {"save_brief", "save_visual_check", "challenge_brief", "show_status", "answer_question"}  # owner chat
CHAT_TOOLS |= {"await_challenge"}  # the wait for a brief challenge that outlasts the client's tool limit (contract 3)
CHAT_TOOLS |= {"await_capture"}  # the wait for the draft's pictures of the current pages (contract 7)
CHAT_TOOLS |= {"find_decisions", "record_decision", "read_back_decision"}  # TD-419 slice 5a, not granted to the shaper
CHAT_TOOLS |= {"queue_read_back"}  # TD-427: the read-back queue, not granted to the shaper
CHAT_TOOLS |= {"retire_decision"}  # TD-450: decisions changed in a lead chat, not granted to the shaper
CHAT_TOOLS |= {"lookup_decisions"}  # TD-456, TD-459: the picker's answer, not granted to the shaper
CHAT_TOOLS |= {"await_lookup"}  # #972: the wait for a lookup that outlasts the client's tool limit, not the shaper's
CHAT_TOOLS |= {"correct_decision_origin"}  # the owner's provenance correction (2026-10-23), not the shaper's
CHAT_TOOLS |= {"complete_decision"}  # the lead's finite OwlBear completion, not granted to the shaper
CHAT_TOOLS |= {"judge_exceptions", "await_exceptions"}
CHAT_TOOLS |= {"start_code_audit"}  # project maintenance from a lead chat, not granted to the shaper
WINDOW_TOOLS = {"ask_user"}  # a window chat's structured question (live probe, TD-109)
VOCABULARY = SDK_TOOLS | MEMORY_TOOLS | CURATOR_TOOLS | CHAT_TOOLS | WINDOW_TOOLS | {s.name for s in tools.SPECS}
VOCABULARY |= {tools.FIRST_LOOK, tools.SCAN_DESIGN, tools.LOOKUP} | COPILOT_MEMORY
VOCABULARY |= {
    project_audit_tools.SET_TARGET.name,
    approval_tools.REQUEST.name,
    "judge_exceptions",
}
ALIASES = (f"{preload.MEMORY}/", f"{setup.SERVER}/")  # a server's tool is named bare or as <server>/<tool>
SHAPER_TOOLS = [  # the names a window chat's agent file grants, each verified live (TD-109)
    *("view", "glob", "grep", "web_fetch", "ask_user", "owlbear-memory/recall_memory", "owlbear-memory/save_memory"),
    *(f"{setup.SERVER}/{name}" for name in ("save_brief", "save_visual_check", "await_capture", "challenge_brief")),
    f"{setup.SERVER}/await_challenge",
    *(f"{setup.SERVER}/{name}" for name in ("show_status", "answer_question")),
]
VERBS = "submit|report|ask|recall|save|assess|scan|read|list|write|stop"
LOOKALIKE = re.compile(rf"(?:{VERBS})_[a-z_]+|[a-z_]+_(?:bash|agents?|memory|memories)")  # unknown: a tool typo
NOT_GRANTED = "Not granted:"
PLAIN = Path("/nonexistent/plain-project")  # a judge's worktree: no PDS project, so no PDS skill (#777)


def bare(name: str) -> str:
    return next((name.removeprefix(a) for a in ALIASES if name.startswith(a)), name)


def ticks(text: str) -> set[str]:
    return {bare(t) for t in re.findall(r"`([^`\n]+)`", text)}


def entries(body: str) -> list[str]:
    """The ``<tools>`` section's entries, one per tool or family, continuation lines joined."""
    section = body.split("<tools>", 1)[1].split("</tools>", 1)[0] if "<tools>" in body else ""
    return [" ".join(e.split()) for e in re.split(r"\n- ", "\n" + section.strip()) if e.strip()]


def forbidden(body: str) -> set[str]:
    return {t for e in entries(body) if e.startswith(NOT_GRANTED) for t in ticks(e)}


def prose(body: str) -> str:
    """The body without its Not granted entry, the one place a forbidden tool may be named."""
    kept, skip = [], False
    for line in body.splitlines():
        skip = line.startswith(f"- {NOT_GRANTED}") or (skip and line.startswith("  "))
        kept += [] if skip else [line]
    return "\n".join(kept)


def audit(granted: Sequence[str], body: str) -> list[str]:
    """What breaks the alignment of one agent's grants, its tools section and its prose."""
    grants = {bare(g) for g in granted}
    explained = {t for e in entries(body) if not e.startswith(NOT_GRANTED) for t in ticks(e) & VOCABULARY}
    named = ticks(prose(body))
    problems = [f"granted, not explained in <tools>: {n}" for n in sorted(grants - explained)]
    problems += [f"explained in <tools>, not granted: {n}" for n in sorted(explained - grants)]
    problems += [f"named in prose, not granted: {n}" for n in sorted((named & VOCABULARY) - grants)]
    problems += [f"unknown tool name: {n}" for n in sorted(n for n in named - VOCABULARY if LOOKALIKE.fullmatch(n))]
    return problems + [f"listed as not granted, but granted: {n}" for n in sorted(forbidden(body) & grants)]


def granted(role: str) -> list[str]:
    one_shot = role in {tools.PICKER, tools.CURATOR}  # SDK-only sessions without subagents
    launcher = [] if one_shot else [subagents.LAUNCHER]  # offered while the role's setting is on (TD-376)
    return [*preload.tools(role), *tools.results(role, ui=True), *tools.results(role, ui=False), *launcher]


def test_every_worker_role_has_its_own_agent_file_or_is_explicitly_pending() -> None:
    folder = files("owlbear_delivery_next").joinpath("agents")
    for role in set(roles.ROLES) - {CHAT}:
        assert folder.joinpath(f"owlbear-{role}.agent.md").is_file() == (role not in PENDING), role
    assert set(AGENTS) == set(roles.ROLES) - PENDING - {CHAT}
    assert {r for k, r in roles.SESSIONS.items() if "challenge" in k} == {"challenger"}
    files_ = {p.name for p in folder.iterdir()}
    hosted = set(preload.AGENT_JOBS.values())  # a hosted job's own role text, checked with its job
    assert files_ == {f"owlbear-{r}.agent.md" for r in (*AGENTS, "shaper", *hosted)}  # no agent file without a check


@pytest.mark.parametrize("role", AGENTS)
def test_each_agent_explains_exactly_its_grants_and_names_only_granted_tools(role) -> None:
    _, body = preload.agent_file(role)
    assert audit(granted(role), body) == []


def test_only_the_producing_roles_may_save_copilot_memories() -> None:
    for role in AGENTS:
        assert set(preload.tools(role)) & COPILOT_MEMORY == (COPILOT_MEMORY if role in PRODUCERS else set()), role
    assert set(shaper_file()[1]) & COPILOT_MEMORY == set()


def test_the_launcher_comes_from_the_role_setting_never_from_an_agent_file() -> None:
    assert {r for r in AGENTS if set(preload.tools(r)) & {"task", "read_agent", "list_agents", "write_agent"}} == set()


WITHIN = ("builder", "planner", "reviewer", "preparer", "test-curator", "updater")  # inside approved work


def test_roles_within_approved_work_carry_the_boundary_and_change_workers_the_lookup() -> None:
    """TD-451: each role within approved work carries a boundaries section; Change workers get the lookup."""
    for role in (*WITHIN, CHAT):
        _, body = preload.agent_file(role) if role != CHAT else ({}, shaper_file()[2])
        assert "</boundaries>" in body, role
        assert body.split("<boundaries>", 1)[1].split("</boundaries>", 1)[0].strip(), role
    assert {r for r in AGENTS if tools.LOOKUP in tools.results(r)} == set(WITHIN) - {"updater"}  # no Change


def test_judges_are_never_offered_or_told_of_a_question() -> None:
    for role in AGENTS:
        asks = tools.ASK.name in tools.results(role)
        never = {
            "challenger",
            "design-judge",
            "updater",
            "test-reviewer",
            "picker",
            "curator",
            "auditor",
            "project-auditor",
            "audit-verifier",
            "quality-judge",
        }
        assert asks == (role not in never), role
        # the updater's stops are the job's; a test reviewer only reports (TD-339); the picker only picks
        assert (tools.ASK.name in step_input.reminder(role)) == asks
    for label in tools.VERDICTS:
        role = roles.SESSIONS[label]
        assert tools.ASK.name not in tools.results(role, judging=True), label
        assert tools.ASK.name not in step_input.reminder(role, judging=True)


def test_a_misaligned_agent_fails_naming_the_unexplained_grant_and_the_prose_only_tool() -> None:
    body = "\n<tools>\n\n- Reading: `view`: open files.\n- Results: `submit_result`.\n\n</tools>\n\n"
    body += "Use `edit` to fix it.\n"
    problems = audit(["view", "grep", "submit_result"], body)
    assert problems == ["granted, not explained in <tools>: grep", "named in prose, not granted: edit"]
    assert audit(["view", "submit_result"], body.replace("`edit`", "`save_breif`")) == ["unknown tool name: save_breif"]
    assert audit(["view", "submit_result"], body.replace("`edit`", "`save_brief`")) == [
        "named in prose, not granted: save_brief"
    ]


def test_skills_may_name_tools_but_never_grant_them() -> None:
    skills = sorted(p for p in preload.directory().glob("*/SKILL.md"))
    assert {p.parent.name for p in skills} >= {n for r in AGENTS for n in preload.required(r, ui=True)}
    for path in skills:
        head = path.read_text(encoding="utf-8").split("---", 2)[1]
        assert not [ln for ln in head.splitlines() if ln.split(":", 1)[0].strip() == "tools"], path.parent.name


def _session(label: str, **fields) -> sdk_adapter.Session:
    base = {
        "kind": StepKind.REVIEW,
        "worktree": PLAIN,
        "session_id": "",
        "message": label,
        "resume": False,
        "policy": Policy(Path(), write=False),
        "observe": lambda: tools.Worktree("h", "h"),
        "checks": (),
    }
    return sdk_adapter.Session(**(base | fields))


class _Made(Exception):  # noqa: N818 - stops the round once its sessions are built
    pass


@pytest.mark.parametrize(
    ("label", "role"),
    [
        ("plan-challenge", "challenger"),
        ("brief-challenge", "challenger"),
        (StepKind.REVIEW, "reviewer"),
        ("visual-review", "reviewer"),
    ],
)
def test_a_judge_runs_as_its_labels_role(label, role, monkeypatch) -> None:
    built: list[sdk_adapter.Session] = []

    def isolated(_store, _lock, _change, source, make, _go, **_kw):
        built.extend(make(source))
        raise _Made

    monkeypatch.setattr(sessions, "isolated", isolated)
    store, settings = (
        SimpleNamespace(read_profile=lambda: None),
        resolve(None, Layer(spotter=Spotter(switch="off"))),
    )  # no database
    with pytest.raises(_Made):
        sessions.judges(store, SimpleNamespace(slug="c1"), None, PLAIN, lambda _at: [(label, _session(label))],
                        settings)  # fmt: skip
    (cfg,) = built
    assert sdk_adapter.role_of(cfg) == role
    opts = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    assert opts["agent"] == f"owlbear-{role}"
    judged = ("owlbear-acceptance-criteria", "owlbear-review-judgment")  # no code to judge (TD-166)
    expected = judged if label in {"visual-review", "brief-challenge"} else preload.REQUIRED[role]
    assert opts["custom_agents"][0]["skills"] == list(expected)
    assert [Path(d).name for d in opts["skill_directories"]] == list(expected)
    offered = {t.name for t in opts["tools"]}
    assert offered == {s.name for s in Gate(cfg, Run("s"), lambda **_: None, lambda: None).specs}
    asks = role == "reviewer" and label != "visual-review"  # the screenshot judgement answers with a verdict (TD-108)
    assert (tools.ASK.name in offered) == (tools.ASK.name in opts["custom_agents"][0]["tools"]) == asks
    reminder = step_input.reminder(role, judging=cfg.judging)
    assert (tools.ASK.name in reminder) == asks


@pytest.mark.parametrize("label", ["amendment-prepare", "amendment-revise"])
def test_an_amendment_job_runs_as_the_shaper_on_its_own_role_text(label, monkeypatch) -> None:
    """Its hosted file supplies the prose without changing what tools or skills the job gets."""
    built: list[sdk_adapter.Session] = []

    def isolated(_store, _lock, _change, source, make, _go, **_kw):
        built.extend(make(source))
        raise _Made

    monkeypatch.setattr(sessions, "isolated", isolated)
    store, settings = SimpleNamespace(read_profile=lambda: None), resolve(None, Layer(spotter=Spotter(switch="off")))
    with pytest.raises(_Made):
        sessions.judges(
            store, SimpleNamespace(slug="c1"), None, PLAIN, lambda _at: [(label, _session(label))], settings
        )
    (cfg,) = built
    assert sdk_adapter.role_of(cfg) == roles.SESSIONS[label] == CHAT
    agent = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    (own,) = agent["custom_agents"]
    meta, body = preload.agent_file(CHAT, label)
    assert (agent["agent"], own["description"]) == (meta["name"], meta["description"])
    assert own["prompt"].startswith(body.strip())  # then the delegation note while subagents are on
    assert meta["name"] == "owlbear-shaper-amendment"
    assert [ln for ln in shaper_file()[2].splitlines() if len(ln.strip()) > 20 and ln.strip() in own["prompt"]] == []
    granted_ = ["view", "glob", "grep", *tools.results(CHAT, judging=True)]
    assert own["tools"] == [*granted_, *([subagents.LAUNCHER] if cfg.subagents else [])]
    assert own["skills"] == ["owlbear-acceptance-criteria"]
    assert audit([*granted_, subagents.LAUNCHER], body) == []
    assert [to.name for _, to in install.shaper_links()] == [readiness.SHAPER, preload.CHAT]  # nothing new linked


def test_check_preparation_runs_as_the_preparer() -> None:
    cfg = _session("check", kind=StepKind.CHECK, submit=tools.RECIPE, policy=Policy(Path(), write=True))
    role = sdk_adapter.role_of(cfg)
    opts = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None)).options()  # noqa: SLF001
    assert (role, opts["agent"], opts["custom_agents"][0]["skills"]) == ("preparer", "owlbear-preparer", [])
    assert {"create", "edit", "owlbear-memory/save_memory"} <= set(opts["custom_agents"][0]["tools"])
    assert roles.SESSIONS[StepKind.CHECK] == role  # its model is the preparer's (TD-80)


def test_the_check_finder_runs_on_the_preparer_role_without_its_write_tools() -> None:
    cfg = _session(
        "find a check", kind=StepKind.CHECK, submit=check_proposal.SUBMIT, job="check-proposal", judging=True
    )
    role = sdk_adapter.role_of(cfg)
    assert roles.SESSIONS["check-proposal"] == role == "preparer"
    agent = sdk_adapter.agent(cfg.kind, role=role, job=cfg.job, judging=cfg.judging)
    assert agent["name"] == "owlbear-check-finder"
    gate = Gate(cfg, Run("s"), lambda **_: None, lambda: None)
    assert set(agent["tools"]) - {spec.name for spec in gate.specs} == {
        "bash",
        "read_bash",
        "list_bash",
        "stop_bash",
        "view",
        "glob",
        "grep",
    }
    assert tools.ASK.name not in agent["tools"]
    assert "submit_result" in agent["tools"]


def shaper_file() -> tuple[dict[str, str], list[str], str]:
    text = files("owlbear_delivery_next").joinpath("agents", readiness.SHAPER).read_text(encoding="utf-8")
    _, front, body = text.split("---", 2)
    meta = {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in front.strip().splitlines())}
    return meta, [n.strip() for n in meta["tools"].strip("[]").split(",")], body


def test_the_shaper_grants_the_live_verified_tools_and_explains_exactly_them() -> None:
    meta, grants, body = shaper_file()
    assert (meta["name"], meta["skills"]) == ("owlbear-shaper", "[owlbear-change-shaping]")
    assert grants == SHAPER_TOOLS
    assert audit(grants, body) == []
    assert forbidden(body) == {"bash", "edit", "create"}  # no terminal, no edit (TD-109)
    assert {t.name for t in asyncio.run(mcp_server.mcp.list_tools())} == CHAT_TOOLS
