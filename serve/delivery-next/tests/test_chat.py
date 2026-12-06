import asyncio
import contextlib
import json
import os
import shlex
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import brief_review, chat_contract, tool_schema, tools
from owlbear_delivery_next.change_contracts.brief_review import BriefRead
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    Change,
    Exit,
    Intent,
    Option,
    Outcome,
    Part,
    Question,
    Step,
    StepKind,
)
from owlbear_delivery_next.change_contracts.preparation import Preparation
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.visual_records import VisualResult
from owlbear_delivery_next.change_flow import brief_snapshot, loop
from owlbear_delivery_next.change_flow.shaping_capture import CAPTURING
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import chat_client, mcp_server, setup, setup_checks
from owlbear_delivery_next.commands.chat_client import NOT_RUNNING, NOT_SERVED, OWLBEAR_DOWN, Chat, OwlBear
from owlbear_delivery_next.git.access import Access
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github.account import AccountMissing
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.project_host import answers, api, brief_routes, launches, pages
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import ahp, challenge_input, copilot_cli, readiness, step_input, vscode_adapter
from owlbear_delivery_next.runtimes.vscode_contract import Outcome as Outcome_
from owlbear_delivery_next.settings import carried, profile
from owlbear_delivery_next.settings.config import Agent, Layer
from owlbear_delivery_next.state_store import briefs, work_block
from owlbear_delivery_next.state_store.database import StoreError, put_record
from owlbear_delivery_next.state_store.store import Lock, Store

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
BRIEF = {
    "title": "Add farewell",
    "outcome": "farewell(name) says goodbye in the app package.",
    "criteria": ["farewell('Ada') returns 'Bye, Ada!'"],
    "scope": ["packages/app"],
}


class Host:
    maintenance = None
    wake = SimpleNamespace(set=lambda: None)
    draining = staticmethod(lambda: False)
    closed = staticmethod(lambda: False)
    updating = staticmethod(lambda: "")
    launching = threading.Lock()
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106 - test token

    def activity(self, _slug):
        return Activity(host_up=True)


def client(store):
    host = Host()
    host.repo = store.root
    app = api.create_app(store, "t", host)
    return TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer t"})


@pytest.fixture
def repo(tmp_path):
    subprocess.run(  # noqa: S603 - Fixture Git init argv with literal operands; no shell.
        [resolve_git_executable(), "init", "-q"], cwd=tmp_path, check=True
    )
    return tmp_path


def raw(store: Store, slug: str, text: str) -> None:
    """A Change record as stored, damaged or of an older format."""
    with store.db.write() as db:
        put_record(db, slug, text)


def test_an_unloadable_change_keeps_its_handle_from_a_new_brief(tmp_path):
    store = Store(tmp_path)
    raw(store, "old", '{"format": 0, "slug": 5, "handle": "c1"}')
    assert client(store).post("/api/next/briefs", json=BRIEF).json()["change"] == "c2"


def test_a_handle_once_issued_is_never_issued_again(tmp_path):
    store, c = Store(tmp_path), client(Store(tmp_path))
    assert [c.post("/api/next/briefs", json=BRIEF).json()["change"] for _ in range(2)] == ["c1", "c2"]
    raw(store, "add-farewell-2", '{"handle": "c')  # truncated
    raw(store, "odd", '{"format": 0, "handle": "x999"}')  # not a handle the host issues
    assert c.post("/api/next/briefs", json=BRIEF).json()["change"] == "c3"
    with store.db.write() as db:  # a restore or loss leaves only c1 readable
        db.execute("DELETE FROM changes WHERE slug IN ('add-farewell-2', 'add-farewell-3')")
    assert (store.issued(), c.post("/api/next/briefs", json=BRIEF).json()["change"]) == (3, "c4")


def test_brief_errors_name_each_field(tmp_path):
    c = client(Store(tmp_path))
    bad = {
        **BRIEF,
        "outcome": "short",
        "criteria": [],
        "person_checks": [{"name": "Look!", "steps": ["a"], "expect": "b"}],
    }
    r = c.post("/api/next/briefs", json=bad)
    assert r.status_code == 422
    assert [e.split(":")[0] for e in r.json()["errors"]] == ["outcome", "criteria", "person_checks[0].name"]
    r = c.post("/api/next/briefs", json={**BRIEF, "scope": ["../elsewhere"]})
    assert r.json()["errors"] == ['scope[0]: ../elsewhere is not repository-relative - e.g. "packages/app"']
    assert c.post("/api/next/briefs", json={**BRIEF, "change": "c7"}).json()["errors"][0].startswith("change: c7")


def read_clean(c):
    version = c.brief.version
    c.brief_read = BriefRead(
        policy=RoundPolicy(), snapshot=brief_snapshot.snapshot(c), verdicts=[Verdict(round=1, version=version)]
    )
    c.brief.challenged = version


def test_a_saved_brief_waits_for_approval_of_its_exact_version(tmp_path):
    store = Store(tmp_path)
    c = client(store)
    saved = c.post("/api/next/briefs", json=BRIEF).json()
    assert (saved["change"], saved["next"].endswith("after: http://127.0.0.1:9/#token=tok")) == ("c1", True)
    assert "challenge_brief (change c1, version 1)" in saved["next"]
    assert api.link(Host.record.model_copy(update={"token": ""})) is None  # a starting host has no link yet
    slug = store.slugs()[0]
    assert loop.next_step(store.read(slug), NOW) is None
    revised = {**BRIEF, "change": "c1", "criteria": ["farewell('Ada') returns 'Bye bye, Ada!'"]}
    assert c.post("/api/next/briefs", json=revised).json()["version"] == 2
    assert store.read(slug).brief.criteria[0].version == 2
    assert c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 1}).status_code == 409
    unchallenged = c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 2})
    assert (unchallenged.status_code, "needs its first challenge" in unchallenged.json()["detail"]) == (409, True)
    with store.lock(slug) as lock:
        change = store.read(slug)
        read_clean(change)
        store.write(lock, change)
    assert c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 2}).json() == {
        "accepted": "brief-approval"
    }
    with store.lock(slug) as lock:
        change, step = store.fold(lock, slug, NOW)
        assert (change.brief.approved_version, step.kind) == (2, StepKind.PLAN)
        store.write(lock, change)
    assert c.post("/api/next/briefs", json=revised).status_code == 409


DECIDED = [
    {"question": "Which wording?", "answer": "'Bye, Ada!'", "origin": "decided", "reason": ""},
    {"question": "Where does it live?", "answer": "packages/app/farewell.ts", "origin": "autonomous", "reason": "Near"},
]
RECIPE = {"command": "npm run dev -- --port {port}", "directory": ".", "ready_url": "http://127.0.0.1:{port}/"}


def test_decisions_and_non_goals_stay_on_the_brief_version_reach_the_workers_and_are_read_back(repo, chat_replied):
    store = Store.open(repo)
    c = client(store)
    problem = "Leaving the app shows nothing.\nHis example: after `quit` the prompt just returns."
    body = {**BRIEF, "problem": problem, "non_goals": ["No translations"], "decisions": DECIDED}
    assert c.post("/api/next/briefs", json=body).status_code == 200
    states = [{"name": "home", "path": "/", "expect": "Bye"}]
    visual = {"change": "c1", "ui": True, "states": states, "recipe": RECIPE}
    assert c.post("/api/next/briefs/visual", json=visual).status_code == 200
    change = store.read(store.slugs()[0])
    brief = change.brief
    assert (brief.version, brief.non_goals) == (2, ["No translations"])
    assert [d.model_dump(include={"question", "answer", "origin", "reason"}) for d in brief.decisions] == DECIDED
    shown = [
        step_input.plan(change, Profile(), Path("/w"), {}),
        challenge_input.brief_challenge(change, Path("/w"), reviewer="route"),
    ]
    for text in [shown[0], "\n".join(step_input.brief(change))]:  # planner, challenger, reviewers
        assert "Non-goals:\n- No translations" in text
        assert "- Which wording? -> 'Bye, Ada!' (decided)\n- Where does it live?" in text
        assert "> Leaving the app shows nothing.\n> His example: after `quit` the prompt just returns.\n>" in text
        assert text.index("> Leaving the app") < text.index("> farewell(name) says goodbye")  # the problem comes first
    assert "Non-goals:\n- Non-goals 1: No translations" in shown[1]
    assert all(d["question"] in shown[1] and d["answer"] in shown[1] for d in DECIDED)
    assert problem in shown[1]
    assert shown[1].index("Problem: Leaving the app") < shown[1].index("Outcome: farewell")
    read_back = hosted(store, chat_replied).show_status("c1")["brief"]
    assert read_back["decisions"] == [{**d, "scope": "change"} for d in DECIDED]  # what the shaper sends again
    assert (read_back["non_goals"], read_back["version"]) == (["No translations"], 2)
    assert read_back["problem"] == problem  # the visual save sent none and kept it
    bad = {**body, "decisions": [{"question": "Which?", "answer": "this", "origin": "guessed"}]}
    assert c.post("/api/next/briefs", json=bad).json()["errors"][0].startswith("decisions")
    unreasoned = {**body, "decisions": [{**DECIDED[1], "reason": " "}]}
    errors = c.post("/api/next/briefs", json=unreasoned).json()["errors"]
    assert [e.split(":", 1)[0] for e in errors] == ["decisions[0].reason"]  # an autonomous choice says why


def _long(head: str, size: int, end: str) -> str:
    return head.ljust(size - len(end), "x") + end


def test_a_saved_brief_reaches_the_workers_whole(repo):
    """#962: every brief field save_brief or an amendment stores reaches the step inputs whole, never cut."""
    store = Store.open(repo)
    question = "Which states may the greeting show? " + "q" * 240 + " end of question"
    answer = "Home and checkout. " + "x" * 400 + " Never on the payment page."
    decided = [{"question": question, "answer": answer, "origin": "decided"}]
    assert answer.index("Never") > 400  # past the old cut
    outcome = _long("Farewell everywhere. ", 2000, " OUTCOME-END")
    criterion = _long("farewell('Ada') returns 'Bye, Ada!' ", 500, " CRITERION-END")
    non_goal = _long("No translations ", 300, " NONGOAL-END")
    steps = [_long(f"Step {n}: open the farewell page ", 45, f"S{n}-END") for n in range(1, 11)]
    assert criterion.index("CRITERION-END") > 400  # past the old cut
    assert len(" / ".join(steps)) > 400
    checks = [{"name": "walk", "steps": steps, "expect": "Walk ends"}]
    states = [{"name": "home", "path": "/", "expect": "Bye"}]
    body = {**BRIEF, "outcome": outcome, "criteria": [criterion], "non_goals": [non_goal], "decisions": decided}
    saved = hosted(store).save_brief(body | {"person_checks": checks, "ui": True, "visual": states, "recipe": RECIPE})
    assert saved["saved"] is True
    change = store.read(store.slugs()[0])

    for text in (step_input.plan(change, Profile(), Path("/w"), {}), "\n".join(step_input.brief(change))):
        assert f"- {' '.join(question.split())} -> {answer} (decided)" in text
    challenge = challenge_input.brief_challenge(change, Path("/w"), reviewer="route")
    assert f"Outcome: {outcome}" in challenge
    assert f"- AC-1: {criterion}" in challenge
    assert f"- Non-goals 1: {non_goal}" in challenge
    assert all(f"\n  - {s}\n" in challenge for s in steps)
    assert "(cut)" not in challenge

    # an amendment stores an expectation up to 2000 characters, and a step has no length cap
    expect, state = (_long(f"{w} shows ", 900, f" {w}-END") for w in ("EXPECT", "VISUAL"))
    step = _long("Step 1 ", 1600, " LONGSTEP-END")
    change.checks[0].expect, change.brief.visual[0].expect, change.checks[0].steps[0] = expect, state, step
    shown = {
        "plan": step_input.plan(change, Profile(), Path("/w"), {}),
        "check": step_input.check(change, change.checks[0], Path("/w"), []),
        "visual": step_input.visual(change, [("home", 1280, "a.png")]),
        "challenge": challenge_input.brief_challenge(change, Path("/w"), reviewer="route"),
    }
    wanted = {"plan": [expect], "check": [expect, f"> {step}"], "visual": [state], "challenge": [expect, step, state]}
    assert {k: [w for w in wanted[k] if w not in v] for k, v in shown.items()} == {k: [] for k in shown}
    assert [k for k, v in shown.items() if "(cut)" in v] == []


def test_what_the_owner_stated_himself_is_recorded_and_survives_a_visual_save_and_a_revision(repo):
    store = Store.open(repo)
    c = client(store)
    checks = [
        {"name": "feel", "steps": ["Flip five times"], "expect": "No stutter", "owner": True},
        {"name": "copy", "steps": ["Read the label"], "expect": "It says Flip", "covers": ["AC-2"]},
    ]
    body = {**BRIEF, "criteria": [*BRIEF["criteria"], "farewell('') returns 'Bye!'"], "specified": ["AC-2"]}
    body |= {"person_checks": checks}
    assert c.post("/api/next/briefs", json=body).status_code == 200
    states = [
        {"name": "home", "path": "/", "expect": "Bye", "owner": True},
        {"name": "copy", "path": "/", "expect": "!"},  # named like a check the owner did not state
    ]
    visual = {"change": "c1", "ui": True, "states": states, "recipe": RECIPE}
    assert c.post("/api/next/briefs/visual", json=visual).status_code == 200
    slug, owned = store.slugs()[0], ["AC-2", "screen:home", "check:feel"]
    assert store.read(slug).brief.specified == owned
    assert c.get(f"/api/next/changes/{slug}").json()["brief"]["specified"] == owned
    assert c.post("/api/next/briefs", json={**body, "change": "c1"}).status_code == 200  # keeps the visual check
    assert store.read(slug).brief.specified == owned
    read_back = hosted(Store.open(repo)).show_status("c1")["brief"]  # what a resumed chat resaves
    assert read_back["specified"] == ["AC-2"]
    assert read_back["states"] == [states[0], states[1] | {"owner": False}]
    assert read_back["person_checks"] == [
        checks[0] | {"covers": ["AC-1", "AC-2"], "visual": False, "served": True},
        checks[1] | {"owner": False, "visual": False, "served": True},
    ]
    assert [p.procedure for p in store.read(slug).checks] == [1, 1]  # the visual check's resave kept what they cover
    unknown = c.post("/api/next/briefs", json={**body, "specified": ["AC-3"]}).json()["errors"]
    assert unknown == ["specified[0]: AC-3 names no criterion of this brief - use one of AC-1, AC-2"]
    checks[1]["covers"] = ["AC-3"]
    unknown = c.post("/api/next/briefs", json=body).json()["errors"]
    assert unknown == ["person_checks[1].covers: AC-3 names no criterion of this brief - use one of AC-1, AC-2"]


def test_a_brief_with_clicks_waits_for_its_capture_and_a_declared_test_preparation_before_approval(tmp_path):
    """D-01M61V2GR0C6JV2R6KJ0WR4PNB: the expectations are written against the current pages, so approval waits."""
    store = Store(tmp_path)
    c = client(store)
    states = [{"name": "dark", "path": "/", "expect": "Dark"}]
    steps = [{"state": "dark", "do": "click", "target": "Dark mode"}]
    recipe = {"command": "npm run preview -- --port {port}", "directory": ".", "ready_url": "http://127.0.0.1:{port}/"}
    ui = {"ui": True, "visual": states, "steps": steps, "recipe": recipe}
    assert c.post("/api/next/briefs", json=BRIEF | ui).status_code == 200
    slug = store.slugs()[0]
    with store.lock(slug) as lock:
        change = store.read(slug)
        read_clean(change)
        store.write(lock, change)
    capturing = c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 1})
    assert (capturing.status_code, capturing.json()["detail"]) == (409, f"brief v1 cannot be approved yet: {CAPTURING}")
    with store.lock(slug) as lock:  # the capture ended with its reason, as the runner writes it
        change = store.read(slug)
        ended = VisualResult(head="", tree="", findings=["dark: its steps need a test preparation"], at=NOW)
        change.shaped = change.shaped.model_copy(update={"result": ended})
        store.write(lock, change)
    refused = c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 1})
    assert (refused.status_code, "dark" in refused.json()["detail"]) == (409, True)
    option = Preparation(id="fixtures", kind="data-only", seed="npm run seed", cleanup="npm run drop")
    assert (
        store.save(
            store.config_path,
            Layer,
            lambda layer: layer.model_copy(update={"preparations": [option]}),
            "setup",
            owner=True,
        )
        == ""
    )
    assert c.post(f"/api/next/changes/{slug}/approve-brief", json={"version": 1}).status_code == 200


def test_plan_checks_come_from_the_profile():
    plan, _ = tool_schema.parse(
        tools.PlanResult, {"tasks": [{"title": "t", "goal": "AC-1", "scope": ["/x"], "checks": ["make"]}]}
    )
    assert tools.check_plan(plan, tools.Worktree("a", "a"), ["npm test"]) == [
        'tasks[0].checks: "make" is not a check of the project profile - use one of "npm test"',
        "tasks[0].scope: /x is not repository-relative",
    ]


def test_plan_scopes_stay_within_the_approved_brief():
    tasks = [{"title": "t", "goal": "AC-1", "scope": s, "checks": ["make"]} for s in ([".", "packages/app/src"],)]
    tasks += [{"title": "t", "goal": "AC-1", "scope": [s], "checks": ["make"]} for s in ("packages", ".github/ci.yml")]
    plan, _ = tool_schema.parse(tools.PlanResult, {"tasks": tasks})
    outside = "is outside the approved brief scope packages/app; keep to the brief or report_wrong_premise to widen it"
    assert tools.check_plan(plan, tools.Worktree("a", "a"), ["make"], ["packages/app"]) == [
        f"tasks[0].scope: . {outside}",
        f"tasks[1].scope: packages {outside}",
        f"tasks[2].scope: .github/ci.yml {outside}",
    ]
    assert tools.check_plan(plan, tools.Worktree("a", "a"), ["make"], []) == []


def hosted(store: Store, replied=lambda *_a: None) -> Chat:
    """The chat tools of the clone of *store*, calling its host in-process as a chat does (chat contract 1)."""
    http, chat = client(store), Chat(Path(), store.root)

    def call(method: str, path: str, body: object = None) -> tuple[int, object]:
        r = http.request(method, f"/api/next{path}", json=body, headers={chat_contract.HEADER: str(chat_contract.CHAT)})
        if r.status_code == 200:
            replied(method, path, r.json())
        return r.status_code, r.json()

    chat.call = call
    return chat


ROW_FIELDS = {
    "slug",
    "handle",
    "step",
    "line",
    "action",
    "actor",
    "error",
    "stopped",
    "title",
    "now",
    "step_time",
    "quiet",
    "credits",
    "overlaps",
    "decisions",
    "progress",
    "spend",
    "pullback",
    "release_look",
    "tool_use",
    "watcher",
    "question",
}


def shown(monkeypatch, chat: Chat, change: str = "") -> dict:
    """What the public show_status tool answers through *chat*."""
    monkeypatch.setattr(mcp_server, "_STATE", {"chat": chat})
    return asyncio.run(mcp_server.mcp.call_tool("show_status", {"change": change})).structured_content


def test_chat_refuses_recovery_decisions(repo, chat_replied, monkeypatch):
    store = Store.open(repo)
    closed = [
        Option(id="abandon", label="Abandon: close it", next="abandon", short="Abandon", effect="The Change ends."),
        Option(id="reopen", label="Reopen", short="Reopen", effect="Delivery reopens the PR."),
    ]
    was = Part(label="Pull request", text="#7, closed on GitHub")
    headline = "The PR was closed: end the Change or reopen it?"
    shaped = {"headline": headline, "parts": [was], "details": "Closed by you."}
    change = Change(
        slug="greet",
        handle="c1",
        questions=[
            Question(id="q1", step=StepKind.BUILD, text="Which language?", options=[Option(id="o1", label="German")]),
            Question(
                id="q2", step=StepKind.MERGE, text="The PR was closed", cause=loop.PR_CLOSED, options=closed, **shaped
            ),
        ],
        outcome=Outcome(exit=Exit.ASK, question="q2", reason="The PR was closed", who="you", at=NOW),
    )
    with store.lock("greet") as lock:
        store.write(lock, change)
    chat = hosted(store, chat_replied)
    refused = chat.answer_question("c1.q2", "abandon", "", {"kind": "event"})
    assert (refused["answered"], refused["error"].startswith(answers.T6)) == (False, True)
    down = {"answered": False, "error": NOT_RUNNING.format(repo=repo)}
    assert Chat(repo, store.root).answer_question("c1.q1", "o1", "", {"kind": "event"}) == down
    unknown = chat.answer_question("c9.q1", "o1", "", {"kind": "event"})
    assert unknown == {"answered": False, "error": "question: c9.q1 is not a question id; show_status gives them"}
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)
    status = shown(monkeypatch, chat, "c1")
    assert set(status) == {"running", "changes_page", "changes", "brief"}
    assert status["running"]
    assert status["changes"][0]["line"].endswith("waiting for you: The PR was closed: end the Change or reopen it?")
    asked = status["changes"][0]["question"]
    assert list(asked) == ["id", "headline", "parts", "options", "details", "cause", "answer_in"]
    assert (asked["parts"], asked["details"]) == ([was.model_dump()], "Closed by you.")
    assert (asked["cause"], asked["answer_in"]) == (loop.PR_CLOSED, "changes-page")
    assert asked["options"] == [
        {"id": "abandon", "label": "Abandon", "effect": "The Change ends."},
        {"id": "reopen", "label": "Reopen", "effect": "Delivery reopens the PR."},
    ]
    assert set(status["changes"][0]) == ROW_FIELDS  # exactly what a chat's row holds: no page-only part
    every = shown(monkeypatch, chat)  # every Change: the page's details stay out
    assert set(every) == {"running", "changes_page", "changes"}
    [listed] = every["changes"]
    assert (listed["question"]["id"], {"progress", "spend", "tool_use", "pullback"} & set(listed)) == ("c1.q2", set())
    assert set(listed) == ROW_FIELDS - {"progress", "spend", "tool_use", "pullback"}
    c = client(store)
    body = {"question": "q2", "option": "abandon", "channel": "chat"}
    assert c.post("/api/next/changes/greet/answers", json=body).status_code == 403
    unchosen = c.post("/api/next/changes/greet/answers", json=body | {"option": None, "channel": "status-view"})
    assert (unchosen.status_code, "choose one of" in unchosen.json()["detail"]) == (422, True)
    assert c.post("/api/next/changes/greet/answers", json=body | {"channel": "status-view"}).status_code == 200
    raw(store, "broken", '{"format": 0, "slug": 5, "handle": "c2"}')  # an unloadable row keeps its fields too
    unloadable = [set(r) for r in shown(monkeypatch, hosted(store))["changes"] if r["slug"] == "broken"]
    assert unloadable == [{"slug", "line", "action", "actor", "error", "stopped"}]


def test_a_host_running_without_this_project_says_so_and_owlbears_clone_is_never_told_to_add_itself(repo, monkeypatch):
    machine = HostRecord(url="http://127.0.0.1:9/", token="t", pid=9, started_at=NOW, code=CURRENT)  # noqa: S106
    found = {local_home.root(): machine}
    monkeypatch.setattr(chat_client.host, "running_at", lambda root, _m=None: found.get(root))
    chat, served = Chat(repo, repo / "home"), NOT_SERVED.format(repo=repo)
    assert chat.find_decisions("x", "all", include_retired=False) == {"found": False, "error": served}
    assert chat.show_status()["message"] == served
    monkeypatch.setattr(chat_client.host, "running_at", lambda _root, _m=None: None)
    assert chat.show_status()["message"] == NOT_RUNNING.format(repo=repo)
    own = OwlBear(repo).find_decisions("x", "all", include_retired=False)
    assert (own["error"], "add this project" in own["error"]) == (OWLBEAR_DOWN, False)


REPO_VIEW = f"gh repo view --json {readiness.REPO_FIELDS}"
READY = {
    "gh --version": (0, "gh version 2.102.0"),
    REPO_VIEW: (0, '{"nameWithOwner": "o/r", "viewerPermission": "ADMIN", "isEmpty": false}'),
    "copilot --version": (0, "1.0.95"),
    "git config user.name": (0, "Ada"),
    "git config user.email": (0, "ada@example.com"),
    "git config --bool commit.gpgsign": (1, ""),
}
GPG = "gpg --batch --yes --pinentry-mode error -u ABC --clearsign -o /dev/null /dev/null"


SIGNED = SimpleNamespace(
    access=lambda: Access("ada", "the setting names it", "github.com", "tok-ada", "gh"), unset=False
)


def _lacking() -> Access:
    msg = "gh holds no account ada on github.com"
    raise AccountMissing(msg)


def failed(table, network=None, writer=SIGNED):
    probe = lambda argv, _env=None: table.get(" ".join(argv), (0, ""))  # noqa: E731
    checks = readiness.readiness("github.com", probe, network, "copilot", writer)
    return [(c.name, c.fix) for c in checks if not c.ok]


def test_readiness_gives_one_concrete_fix_per_failure():
    assert failed(READY) == []
    assert failed(READY, writer=SimpleNamespace(access=_lacking, unset=False)) == [
        ("github sign-in", readiness.SIGN_IN.format(host="github.com"))
    ]
    tls = failed(READY, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    assert [n for n, _ in tls] == ["network"]
    assert "SSL_CERT_FILE" in tls[0][1]
    read_only = '{"nameWithOwner": "o/r", "viewerPermission": "READ"}'
    assert [n for n, _ in failed(READY | {REPO_VIEW: (0, read_only)})] == ["repository"]
    locked = {"git config --bool commit.gpgsign": (0, "true"), "git config user.signingkey": (0, "ABC"), GPG: (2, "")}
    assert [n for n, _ in failed(READY | locked)] == ["commit signing"]
    assert failed(READY | locked | {GPG: (0, "")}) == []


def test_copilot_cli_skips_vscode_shim_and_names_it_when_alone(tmp_path, monkeypatch):
    shim, real = tmp_path / copilot_cli.SHIM, tmp_path / "bin"
    for folder in (shim, real):
        folder.mkdir()
        (folder / "copilot").write_text("#!/bin/sh\n", encoding="utf-8")
        (folder / "copilot").chmod(0o755)
    monkeypatch.delenv("COPILOT_CLI_PATH", raising=False)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{real}")
    assert copilot_cli.cli_path() == str(real / "copilot")
    monkeypatch.setenv("PATH", str(shim))
    with pytest.raises(FileNotFoundError, match=r"only VS Code's shim .*brew install --cask copilot-cli"):
        copilot_cli.cli_path()
    checks = readiness.readiness(
        "github.com", lambda argv, _env=None: READY.get(" ".join(argv), (0, "")), None, None, SIGNED
    )
    [check] = [c for c in checks if c.name == "copilot cli"]
    assert not check.ok
    assert check.detail == f"not found: only VS Code's shim {shim / 'copilot'}, which is not the CLI"


def test_an_unusable_ssh_signing_key_is_a_failed_check_with_one_fix(tmp_path):
    ssh = {"git config --bool commit.gpgsign": (0, "true"), "git config gpg.format": (0, "ssh")}
    ssh |= {"ssh-add -L": (0, "ssh-ed25519 AAAAkey ada")}
    (tmp_path / "bad.pub").write_text("not a key")
    for key in (tmp_path / "missing", tmp_path / "bad.pub"):
        [(name, fix)] = failed(READY | ssh | {"git config user.signingkey": (0, str(key))})
        assert (name, fix.startswith("Set `git config user.signingkey`")) == ("commit signing", True)
    assert failed(READY | ssh | {"git config user.signingkey": (0, "key::ssh-ed25519 AAAAkey")}) == []


def test_no_local_write_without_consent(repo):
    asked = []
    path = repo / ".vscode" / "tasks.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": "2.0.0", "tasks": [{"label": "build"}, {"label": setup.TASK}]}))
    no = setup.consent(repo, path, setup.without_task, "Remove?", lambda q: asked.append(q) or "", yes=False)
    assert (no.startswith("not written"), asked, setup.has_task(path)) == (True, ["Remove? [y/N] "], True)
    assert setup.consent(repo, path, setup.without_task, "Remove?", lambda _q: "y", yes=False).startswith("written")
    assert (json.loads(path.read_text())["tasks"], setup.has_task(path)) == ([{"label": "build"}], False)
    jsonc = repo / ".mcp.json"
    jsonc.write_text("// mine\n{}")
    said = setup.consent(repo, jsonc, lambda d: d, "Write?", lambda _q: "y", yes=True)
    assert f"{jsonc} cannot be read: JSONDecodeError:" in said
    assert jsonc.read_text() == "// mine\n{}"


def test_an_untracked_write_is_excluded_once_and_the_exclude_file_is_created(repo):
    exclude = repo / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)
    path = repo / ".mcp.json"
    for _ in range(2):
        said = setup.consent(repo, path, lambda d: d | {"a": 1}, "Write?", lambda _q: "", yes=True)
        assert said.startswith("written")
    assert exclude.read_text() == "/.mcp.json\n"
    exclude.write_text("# mine\n*.log\n/.mcp.json\n")
    setup.consent(repo, repo / ".vscode" / "tasks.json", lambda d: d, "Write?", lambda _q: "", yes=True)
    assert exclude.read_text() == "# mine\n*.log\n/.mcp.json\n/.vscode/tasks.json\n"
    git = ["git", "status", "--porcelain"]
    status = subprocess.run(git, cwd=repo, capture_output=True, text=True, check=True)  # noqa: S603
    assert status.stdout == ""


def test_a_tracked_file_is_left_untouched_with_the_manual_alternative(repo):
    path = repo / ".mcp.json"
    path.write_text("{}\n")
    subprocess.run(  # noqa: S603 - Fixture Git add argv with literal operands; no shell.
        [resolve_git_executable(), "add", ".mcp.json"], cwd=repo, check=True
    )
    said = setup.consent(repo, path, lambda d: d | {"a": 1}, "Write?", lambda _q: "y", yes=True)
    assert said.startswith("not written")
    assert "tracked" in said
    assert path.read_text() == "{}\n"
    assert ".mcp.json" not in (repo / ".git" / "info" / "exclude").read_text()


def test_an_untracked_link_to_a_tracked_file_is_refused_and_its_target_untouched(repo, tmp_path):
    (repo / "real.json").write_text("{}\n")
    subprocess.run(  # noqa: S603 - Fixture Git add argv with literal operands; no shell.
        [resolve_git_executable(), "add", "real.json"], cwd=repo, check=True
    )
    (repo / ".mcp.json").symlink_to("real.json")
    said = setup.consent(repo, repo / ".mcp.json", lambda d: d | {"a": 1}, "Write?", lambda _q: "y", yes=True)
    assert said.startswith("not written")
    assert "symbolic link" in said
    assert (repo / "real.json").read_text() == "{}\n"
    (tmp_path / "elsewhere").mkdir()
    (repo / ".vscode").symlink_to(tmp_path / "elsewhere")
    linked = setup.consent(repo, repo / ".vscode" / "tasks.json", lambda d: d, "Write?", lambda _q: "y", yes=True)
    assert "symbolic link" in linked
    assert not (tmp_path / "elsewhere" / "tasks.json").exists()


def test_a_file_tracked_while_the_owner_answers_is_not_written(repo):
    path = repo / ".mcp.json"
    path.write_text("{}\n")

    def answer(_q):
        subprocess.run(  # noqa: S603 - Fixture Git add argv with literal operands; no shell.
            [resolve_git_executable(), "add", ".mcp.json"], cwd=repo, check=True
        )
        return "y"

    said = setup.consent(repo, path, lambda d: d | {"a": 1}, "Write?", answer, yes=False)
    assert (said.startswith("not written"), "tracked" in said) == (True, True)
    assert path.read_text() == "{}\n"


def command(prompt: str, repo: Path) -> str:
    return f"cd {shlex.quote(str(repo))} && " + shlex.join(["code", "chat", "-m", "owlbear-shaper", prompt])


PROMPT = api.START_PROMPT + api.PICKER_NOTE.format(model="claude-opus-5.5", effort="medium")
SHAPER = carried.layer().agents["shaper"]  # module level runs before the carried-settings fixture


@pytest.mark.parametrize(
    ("ending", "warning", "state"),
    [
        (Outcome_("started", session="copilotcli:/s0"), "", {"state": "open"}),
        (Outcome_("started"), "could not remove it", {"state": "open", "warning": "could not remove it"}),
        (Outcome_("model-unavailable", "the agent host does not list m"), "", {"state": "failed"}),
        (Outcome_("unbound", "no single session matched nonce and folder"), "", {"state": "failed"}),
    ],
)
def test_new_chat_opens_the_shaping_chat_on_the_shaper_role_and_reports_how_it_went(tmp_path, ending, warning, state):
    asked = []
    out = api.new_chat(tmp_path, SHAPER, start=lambda *a: asked.append(a) or (ending, warning))
    assert asked == [(tmp_path, SHAPER, api.START_PROMPT)]
    assert "owlbear-change-shaping skill" in api.START_PROMPT
    assert (SHAPER.model, SHAPER.effort, SHAPER.context) == ("claude-opus-5.5", "medium", "default")
    assert {k: v for k, v in out.items() if k != "reason"} == state
    if ending.end == "model-unavailable":
        why = f"the Copilot chat did not start (model-unavailable: {ending.detail})"
        assert out["reason"] == f"{why}; run this in {tmp_path}"
    elif ending.end == "unbound":
        hint = "set chat.defaultToCopilotHarness to true in .vscode/settings.json (`owlbear-next setup` offers it), "
        assert (
            f"if a Local chat opened, {hint}reload the window (Developer: Reload Window) and try again" in out["reason"]
        )


class Opening:
    """A launch that stays opening until released, then ends as ``ending`` says."""

    def __init__(self, ending=None):
        self.release, self.calls, self.ending = threading.Event(), [], ending or {"state": "open"}

    def __call__(self, repo, role, prompt):
        self.calls.append((repo, role, prompt))
        assert self.release.wait(5)
        if isinstance(self.ending, Exception):
            raise self.ending
        return self.ending


def launcher(store, launch, which=lambda _n: "/bin/code", auth="Bearer t"):
    host = Host()
    host.repo = store.root
    app = api.create_app(store, "t", host, launch=launch, which=which)
    return TestClient(app, base_url="http://127.0.0.1", headers={"authorization": auth})


def settled(c, launch):
    end = time.monotonic() + 5
    while (state := c.get(f"/api/next/new-change/{launch}").json())["state"] == "opening" and time.monotonic() < end:
        time.sleep(0.01)
    return state


def test_new_change_returns_at_once_and_the_page_polls_the_launch_on_the_projects_shaper(tmp_path):
    store = Store(tmp_path)
    setup = Layer(agents={"shaper": Agent(model="gpt-6-luna", effort="max")})
    assert store.save(store.config_path, Layer, lambda _layer: setup, "setup", owner=True) == ""
    opening = Opening({"state": "open", "warning": "could not remove it"})
    c = launcher(store, opening)
    started = c.post("/api/next/new-change").json()
    luna = command(api.START_PROMPT + api.PICKER_NOTE.format(model="gpt-6-luna", effort="max"), store.root)
    assert (started["started"], set(started)) == (True, {"started", "launch"})
    assert c.get(f"/api/next/new-change/{started['launch']}").json() == {"state": "opening", "command": luna}
    opening.release.set()
    assert settled(c, started["launch"]) == {"state": "open", "warning": "could not remove it", "command": luna}
    [(repo, role, prompt)] = opening.calls
    assert (repo, role.model, role.effort) == (store.root, "gpt-6-luna", "max")
    assert luna == command(prompt, store.root)  # the command by hand carries the same note as the launch (TD-277)
    assert prompt.endswith('model picker: set it to gpt-6-luna at max effort."')


@pytest.mark.parametrize(
    ("ending", "reason", "logged"),
    [
        (
            {"state": "failed", "reason": "the Copilot chat did not start (unbound: x)"},
            "did not start (unbound: x)",
            [],
        ),
        (OSError("no window " + "w" * 300), "OSError: no window " + "w" * 300, ["ERROR"]),
    ],
)
def test_a_failed_launch_gives_its_reason_and_the_command(tmp_path, caplog, ending, reason, logged):
    opening = Opening(ending)
    opening.release.set()
    store = Store(tmp_path)
    c = launcher(store, opening)
    state = settled(c, c.post("/api/next/new-change").json()["launch"])
    assert (state["state"], state["command"], reason in state["reason"]) == (
        "failed",
        command(PROMPT, store.root),
        True,
    )
    records = [r for r in caplog.records if r.name == launches.__name__]
    assert [r.levelname for r in records] == logged
    assert all(r.exc_info for r in records)  # the traceback is kept


def test_a_refusal_from_open_chat_reaches_the_new_change_page_whole(tmp_path):
    def refuse(_folder: Path) -> ahp.Transport:
        raise ahp.HostRefusedError(method="initialize", code=-32005, message="no", data={"d": "x" * 400})

    env = vscode_adapter.Env(connect=refuse, shaper=None)

    def start(repo, role, prompt):
        return vscode_adapter.open_chat(repo, role, prompt, env)

    c = launcher(Store(tmp_path), lambda repo, role, prompt: api.new_chat(repo, role, prompt, start=start))
    state = settled(c, c.post("/api/next/new-change").json()["launch"])
    assert state["state"] == "failed"
    assert state["reason"].startswith("the Copilot chat did not start (error: HostRefusedError: initialize: ")
    assert "x" * 400 in state["reason"]
    assert "(code -32005)" in state["reason"]


@pytest.mark.parametrize("where", ["launch", "follow-up"])
def test_a_failed_launch_or_follow_up_keeps_its_whole_error(caplog, whole_error, where):
    """What the page reads of a launch that raised, or of its follow-up, is the error whole, and it is logged (#971)."""
    error = RuntimeError(whole_error)
    error.add_note("a note added on the way up")

    def failing(*_args: object) -> dict[str, str]:
        raise error

    kept = launches.Launches(0, time.monotonic)
    work = failing if where == "launch" else lambda: {"state": "open"}
    launch = kept.start(work, done=failing if where == "follow-up" else None)
    end = time.monotonic() + 5
    while (state := kept.state(launch))["state"] == "opening" and time.monotonic() < end:
        time.sleep(0.01)
    whole = f"RuntimeError: {whole_error}\na note added on the way up"
    assert state == ({"state": "failed", "reason": whole} if where == "launch" else {"state": "open", "warning": whole})
    [record] = [r for r in caplog.records if r.name == launches.__name__]
    assert (record.levelname, record.exc_info[1]) == ("ERROR", error)


DRAFT = {
    "change": "c1",
    "title": "Flip the hero",
    "outcome": "Visitors flip the hero image with one button.",
    "criteria": ["A second press returns the hero"],
    "scope": ["web"],
}


def revisable(tmp_path, **update) -> Store:
    """A project with Change flip, handle c1, shaping brief v2; *update* changes the Change."""
    brief = Brief(version=2, title="Flip the hero", outcome="Visitors flip the hero image with one button.")
    c = Change(slug="flip", handle="c1", brief=brief, step=Step(kind=StepKind.SHAPE))
    store = Store(tmp_path)
    store.write(Lock("flip"), c.model_copy(update=update))
    return store


def untouched(store: Store) -> tuple:
    with store.db.read() as db:
        inbox = db.execute("SELECT item FROM inbox WHERE slug = 'flip'").fetchall()
    return store.read("flip").model_dump(), store.rev("flip"), store.events("flip"), inbox


def test_a_saved_brief_opens_a_new_shaping_chat_in_its_project_and_leaves_the_change_as_it_is(tmp_path):
    paused = Intent(paused_at=NOW, pause_reason="lunch")  # a pause holds Delivery's work, not the owner's chat
    store, opening = revisable(tmp_path, intent=paused), Opening()
    opening.release.set()
    c = launcher(store, opening)
    before = untouched(store)
    assert c.get("/api/next/changes/flip").json()["brief"]["unrevisable"] == ""
    out = c.post("/api/next/changes/flip/revise-brief").json()
    assert (out["started"], set(out)) == (True, {"started", "launch"})
    assert settled(c, out["launch"])["state"] == "open"
    [(repo, _role, prompt)] = opening.calls
    assert repo == store.root
    assert prompt.startswith('Continue Delivery Change c1 ("Flip the hero") in this project: use the owlbear-change')
    assert untouched(store) == before


def test_each_projects_command_by_hand_opens_its_own_change(tmp_path):
    stores = [revisable(tmp_path / name) for name in ("alpha", "beta")]
    out = [
        launcher(s, Opening(), which=lambda _n: None).post("/api/next/changes/flip/revise-brief").json() for s in stores
    ]
    prompt = brief_routes.REVISE.format(handle="c1", title="Flip the hero") + api.PICKER_NOTE.format(
        model="claude-opus-5.5", effort="medium"
    )
    assert [(o["started"], o["command"]) for o in out] == [(False, command(prompt, s.root)) for s in stores]


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        ({"step": Step(kind=StepKind.PLAN)}, "c1 is approved; ask for changes in the Changes page"),
        ({"finished_at": NOW}, "c1 is approved; ask for changes in the Changes page"),
        (
            {
                "step": Step(kind=StepKind.SHAPE, mode="challenge"),
                "brief_read": brief_review.BriefRead(
                    policy=RoundPolicy(), request=brief_review.Request(version=1, round=1)
                ),
            },
            "its challenge runs; save the revision after it",
        ),
    ],
)
def test_a_state_that_refuses_a_revision_says_why_and_opens_no_chat(tmp_path, update, reason):
    store, opening = revisable(tmp_path, **update), Opening()
    c = launcher(store, opening)
    assert c.get("/api/next/changes/flip").json()["brief"]["unrevisable"] == reason
    refused = c.post("/api/next/changes/flip/revise-brief")
    assert (refused.status_code, refused.json()["detail"], opening.calls) == (409, reason, [])
    assert briefs.save_brief(store, DRAFT) == (409, {"errors": [f"change: {reason}"]})


@pytest.mark.parametrize("call", ["revise", "create", "visual"])
def test_a_store_failure_of_a_brief_or_visual_save_is_answered_whole(tmp_path, monkeypatch, whole_error, call):
    store = revisable(tmp_path)

    def failing(*_args: object) -> None:
        raise StoreError(whole_error)

    monkeypatch.setattr(store, "read_profile" if call == "create" else "read", failing)
    if call == "visual":
        said = briefs.save_visual(store, {"change": "c1", "ui": False})
        assert said == (409, {"errors": [f"change: StoreError: {whole_error}"]})
        return
    said = briefs.save_brief(store, DRAFT if call == "revise" else {k: v for k, v in DRAFT.items() if k != "change"})
    assert said == (409, {"errors": [f"change: StoreError: {whole_error}; try again"]})


def test_a_new_change_while_one_opens_is_refused_and_the_gap_starts_when_it_ends(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=lambda: now[0]))
    opening = Opening()
    c = launcher(Store(tmp_path), opening)
    first = c.post("/api/next/new-change").json()["launch"]
    now[0] += 60  # VS Code had to start
    refused = c.post("/api/next/new-change")
    assert (refused.status_code, refused.json()["detail"]) == (409, "a shaping chat is already opening")
    opening.release.set()
    assert settled(c, first)["state"] == "open"
    assert c.post("/api/next/new-change").status_code == 429
    now[0] += api.LAUNCH_GAP
    assert c.post("/api/next/new-change").json()["started"] is True
    assert len(opening.calls) == 2


def test_new_change_needs_the_token_without_code_returns_the_command_and_with_broken_settings_none(tmp_path):
    store, opening = Store(tmp_path), Opening()
    anonymous = launcher(store, opening, auth="")
    codes = [anonymous.post("/api/next/new-change").status_code, anonymous.get("/api/next/new-change/x").status_code]
    assert codes == [401, 401]
    out = launcher(store, opening, which=lambda _n: None).post("/api/next/new-change").json()
    assert (out["started"], out["command"], out["reason"]) == (
        False,
        command(PROMPT, store.root),
        f"`code` is not on PATH; run this in {store.root}",
    )
    store.config_path.write_text("{")
    c = launcher(store, opening)
    out = c.post("/api/next/new-change").json()
    assert (out["started"], "command" in out, out["reason"].startswith(work_block.UNREADABLE)) == (False, False, True)
    assert (c.get("/api/next/new-change/nope").status_code, opening.calls) == (404, [])


def test_two_concurrent_new_change_calls_launch_once(tmp_path, monkeypatch):
    meet = threading.Barrier(2)

    def monotonic():
        with contextlib.suppress(threading.BrokenBarrierError):  # both meet here only without the lock
            meet.wait(timeout=0.3)
        return time.monotonic()

    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=monotonic))
    opening = Opening()
    c = launcher(Store(tmp_path), opening)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(lambda _i: c.post("/api/next/new-change").status_code, range(2)))
    opening.release.set()
    assert (codes, len(opening.calls)) == ([200, 409], 1)


def test_the_page_loads_the_vendored_design_system_without_the_token(tmp_path):
    c = TestClient(api.create_app(Store(tmp_path), "t", Host()), base_url="http://127.0.0.1")
    page = c.get("/").text
    v = pages.pds_version()
    assert all(f"/assets/pds/{v}/{n}" in page for n in pages.PDS)
    css, js = c.get(f"/assets/pds/{v}/index.css"), c.get(f"/assets/pds/{v}/load.mjs")
    assert (css.headers["content-type"].split(";")[0], js.headers["content-type"].split(";")[0]) == (
        "text/css",
        "text/javascript",
    )
    assert f"components-js {v} " in css.text.splitlines()[0]  # the stylesheet and loader are one release
    assert "--p-color-canvas" in css.text
    assert "export" in js.text
    refused = [f"{v}/x.js", f"{v}/..%2F..%2Fchanges.html", "4.8.0/load.mjs", "load.mjs"]  # a cached older URL fails
    assert [c.get(f"/assets/pds/{n}").status_code for n in refused] == [404] * len(refused)


def test_yes_confirms_the_profile_but_never_an_unknown_entry():
    unknown = ProfileEntry(state="unknown", evidence="HTTP 403")
    prof = Profile(version=2, entries={"github:rules": unknown})
    declined, _ = setup.confirm(prof, lambda _q: "", yes=False)
    assert declined.confirmed_at is None
    confirmed, left = setup.confirm(prof, lambda _q: "", yes=True)
    assert (left, confirmed.entries["github:rules"].state) == (["github:rules"], "unknown")
    assert confirmed.entries["setup:confirmed-by"].value == "--yes"
    assert confirmed.confirmed_at is not None


def test_yes_confirms_only_the_profile_and_local_files_need_their_own_consent(
    repo, tmp_path_factory, monkeypatch, capsys
):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    monkeypatch.setattr(setup_checks, "discover", lambda *_a, **_k: pytest.fail("--yes must run no check"))
    written = [repo / ".mcp.json", repo / ".vscode" / "settings.json"]
    asked = []
    assert setup.run(repo, [], yes=True, ask=lambda q: asked.append(q) or "") == 0
    assert [p.exists() for p in written] == [False] * 2
    assert len(asked) == 2  # the local writes were asked, never assumed; no folder-open task
    assert "chat.defaultToCopilotHarness" in asked[1]
    out = capsys.readouterr().out
    assert (
        "Check command: not settled, because nobody is here to answer. Run `owlbear setup` in a terminal, "
        "or let the project's first Change set one up."
    ) in out
    assert "run `owlbear install` and let it link the shaper" in out  # TD-335: never copied
    assert "Memory server not registered: no shared repository" in out  # it would start with no store
    assert 'under "servers" in your VS Code user MCP configuration (MCP: Open User Configuration)' in out
    shared = f'under "mcpServers" in Copilot\'s shared one ({home / ".copilot" / "mcp-config.json"}): '
    snippet = json.JSONDecoder().raw_decode(out, out.index(shared) + len(shared))[0]
    assert snippet[setup.SERVER]["args"] == ["-m", "owlbear_delivery_next", "mcp", "--repo", str(repo)]
    asked.clear()
    assert setup.run(repo, [], yes=True, local_files="no", ask=lambda q: asked.append(q) or "y") == 0
    assert (asked, [p.exists() for p in written]) == ([], [False] * 2)
    assert setup.run(repo, [], yes=True, local_files="yes", ask=pytest.fail) == 0
    assert [p.exists() for p in written] == [True] * 2
    server = json.loads(written[0].read_text())["mcpServers"][setup.SERVER]
    assert server["args"] == ["-m", "owlbear_delivery_next", "mcp"]  # no path: it serves the folder it starts in
    assert setup.registered(repo)
    assert not (home / ".copilot").exists()
    assert not (repo / ".vscode" / "tasks.json").exists()  # TD-281: opening a window never starts Delivery
    assert json.loads(written[1].read_text()) == {"chat.defaultToCopilotHarness": True}  # TD-275: read at window start


def test_setup_omits_unsettled_commands_from_profile_questions_and_the_hint(repo, monkeypatch, capsys):
    entries = dict.fromkeys(
        ("check:.", "install:.", "github:rules"), ProfileEntry(state="unknown", evidence="not found")
    )
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(entries=entries))
    monkeypatch.setattr(setup_checks, "discover", lambda *_a, **_k: pytest.fail("no terminal is available"))
    asked = []
    assert (
        setup.run(
            repo,
            [],
            yes=False,
            local_files="no",
            ask=lambda q: asked.append(q) or ("y" if q.startswith("Confirm this profile") else ""),
        )
        == 0
    )
    assert asked == ["github:rules is unknown (not found). Value you confirm: ", "Confirm this profile? [y/N] "]
    assert "Left unknown: github:rules. Confirm with --confirm KEY=VALUE" in capsys.readouterr().out


def test_setup_in_a_shared_repo_replaces_an_unreadable_root_profile_the_owner_confirms(
    shared_repo, tmp_path_factory, monkeypatch, capsys
):
    root, _remote = shared_repo
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(root)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "profile.json").write_text('{"format": 1, "models": {}}')
    assert setup.run(root, [], yes=True, local_files="no") == 0
    assert "cannot be read" in capsys.readouterr().out
    assert store.read_profile().confirmed_at is not None


def test_setup_replaces_a_saved_profile_it_cannot_read(repo, tmp_path_factory, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(profile, "detect", lambda *_a: Profile(version=1))
    store = Store.open(repo)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "profile.json").write_text('{"format": 1, "models": {}}')
    assert setup.run(repo, [], yes=True, local_files="no") == 0
    assert "cannot be read" in capsys.readouterr().out
    assert store.read_profile().confirmed_at is not None


def test_setup_names_the_folder_its_fix_runs_in_when_started_from_another(repo, monkeypatch, capsys):
    failed = readiness.Check("first commit", ok=False, detail="o/r has no commits yet", fix="Run `git push`")
    monkeypatch.setattr(readiness, "check", lambda *_a: [failed])
    monkeypatch.chdir(repo.parent)
    assert setup.run(repo, [], yes=True, local_files="no") == 1
    assert f"Next (in {repo}): Run `git push`" in capsys.readouterr().out
    monkeypatch.chdir(repo)
    assert setup.run(repo, [], yes=True, local_files="no") == 1
    assert "Next: Run `git push`" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Add a Notes textarea with an 800-character counter", "add-a-notes-textarea-with-an-800"),
        ("Add greet(name)", "add-greet-name"),
        ("Supercalifragilisticexpialidocious-and-more-words-beyond-forty", "supercalifragilisticexpialidocious-and"),
        ("x" * 50, "x" * 40),
        ("!!!", "change"),
    ],
)
def test_a_slug_ends_on_a_whole_word_within_forty_characters(title, slug):
    assert briefs.new_slug(title, []) == slug
    assert briefs.new_slug(title, [slug]) == f"{slug}-2"
