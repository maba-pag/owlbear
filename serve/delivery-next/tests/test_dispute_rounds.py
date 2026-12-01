"""The next review judges rejected findings, and upheld ones are left open."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.inbox import AnswerItem
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    Change,
    Dispute,
    Exit,
    Names,
    Part,
    Plan,
    Question,
    Step,
    StepKind,
    Task,
)
from owlbear_delivery_next.change_flow import budgets, disputes, loop
from owlbear_delivery_next.change_flow.moves import ask
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import review

from . import test_round_flow
from .test_round_flow import git, step

clone = test_round_flow.clone
NOW = datetime(2026, 10, 17, 3, tzinfo=UTC)
DONE = Termination(confirmed=True)
K = StepKind
ONE, TWO = "a.txt:1: AC-1 greets in English - fix: use Hallo", "a.txt:2: no test - fix: add one"


class Host:
    maintenance = None
    wake = type("W", (), {"set": lambda _self: None})()
    record = None

    def activity(self, _slug):
        return Activity(host_up=True)


def change() -> Change:
    """Task t3 repairs the findings of t1's review that its earlier repair t2 left."""
    tasks = [
        Task(id="t1", title="one", scope=["a.txt"], built_by="s-build", done=True),
        Task(id="t2", title="fix", scope=["a.txt"], origin="review", fixes="t1", detail=f"- {ONE}", done=True),
        Task(id="t3", title="fix", scope=["a.txt"], origin="review", fixes="t2", detail=f"- {ONE}\n- {TWO}",
             resume="s-build"),
    ]  # fmt: skip
    names = Names(branch="owlbear/c1", target="main")
    return Change(
        slug="c1", brief=Brief(version=1), plan=Plan(tasks=tasks), names=names, step=Step(kind=K.BUILD, task="t3")
    )


def stored(tmp_path: Path, c: Change) -> Store:
    store = Store(tmp_path / "store")
    store.write(Lock("c1"), c)
    return store


def build(store: Store, clone: Path, monkeypatch, *keys: str) -> sdk_adapter.Session:
    seen = []

    async def run(cfg):
        seen.append(cfg)
        rejected = [{"finding": k, "reason": f"{k} is wrong"} for k in keys]
        payload = tools.BuildResult(summary="Rejected.", checks=[], rejected=rejected)
        return Run(cfg.session_id, "result", payload, head=git(clone, "rev-parse", "HEAD"), termination=DONE)

    monkeypatch.setattr(runner.sdk_adapter, "run", run)
    step(store, clone)
    return seen[0]


def review_(store: Store, clone: Path, monkeypatch, rechecked: list[dict]) -> sdk_adapter.Session:
    seen = []

    def kept(_store, _lock, _change, path, config):
        seen.append(cfg := config(path))
        payload = tools.ReviewResult(verdict="pass", rechecked=rechecked)
        return Run(cfg.session_id, "result", payload, head=git(clone, "rev-parse", "HEAD"), termination=DONE)

    monkeypatch.setattr(runner, "_kept", kept)
    step(store, clone)
    return seen[0]


def test_disputes_are_judged_before_their_disposition(tmp_path, clone, monkeypatch):
    c = change()
    c.brief.approved_version = 1
    store = stored(tmp_path, c)
    cfg = build(store, clone, monkeypatch, "F1", "F2")
    assert (cfg.rejectable, cfg.settled) == (("F1", "F2"), ())
    assert f"> F1. {ONE}" in cfg.message
    c = store.read("c1")
    assert (c.step.kind, c.step.task, [d.key for d in c.plan.tasks[2].disputes]) == (K.REVIEW, "t3", ["F1", "F2"])
    rechecked = [
        {"finding": "F1", "upheld": True, "reason": "it still greets in English"},
        {"finding": "F2", "upheld": False, "reason": "a test exists"},
    ]
    cfg = review_(store, clone, monkeypatch, rechecked)
    assert (cfg.rechecks, "## Rejections to judge" in cfg.message, disputes.ONLY in cfg.message) == (
        ("F1", "F2"),
        True,
        False,
    )
    c = store.read("c1")
    assert [(d.key, d.upheld) for d in c.plan.tasks[2].disputes] == [("F1", True), ("F2", False)]
    assert "(rejection accepted by the reviewer)" in disputes.review_lines(c, None)[-1]
    assert (c.questions, len(c.plan.tasks), c.step.kind, c.step.mode) == ([], 3, K.REVIEW, "final")
    assert [e.model_dump() for e in c.left] == [
        {
            "loop": "t1",
            "attempt": 0,
            "id": "F1",
            "text": ONE,
            "reason": "F1 is wrong",
            "judgement": "it still greets in English",
        }
    ]
    assert c.plan.tasks[2].disputes[0].left
    assert [(r.task, r.verdict) for r in c.reviews] == [("t3", "pass")]
    assert c.outcome.reason == "each disputed finding is settled"


def test_a_review_whose_session_stops_consumes_no_recheck(tmp_path, clone, monkeypatch):
    store = stored(tmp_path, change())
    build(store, clone, monkeypatch, "F1", "F2")
    payload = tools.ReviewResult(
        verdict="pass", rechecked=[{"finding": k, "upheld": True, "reason": "holds"} for k in ("F1", "F2")]
    )
    monkeypatch.setattr(
        runner,
        "_kept",
        lambda _s, _l, _c, path, config: Run(
            config(path).session_id,
            "result",
            payload,
            head=git(clone, "rev-parse", "HEAD"),
            termination=Termination(confirmed=False),
        ),
    )
    c = step(store, clone)
    assert c.outcome.exit == Exit.STOP
    assert [d.upheld for d in c.plan.tasks[2].disputes] == [None, None]
    assert not c.reviews


def gate_asked() -> Change:
    """Round 3 of t3's review still finds something: the gate asks, holding the repair t4."""
    c = change()
    c.step = Step(kind=K.REVIEW, task="t3")
    c.budgets.rounds[budgets.round_key(c)] = budgets.ROUND_LIMIT
    fix = Task(id="t4", title="fix", origin="review", detail=f"- {TWO}")
    return loop.apply(c, loop.StepResult(exit=Exit.RETRY, reason="1 finding(s) to fix", fix_task=fix), NOW)


@pytest.mark.parametrize(
    ("option", "tasks", "kind", "task"), [("fix", 4, K.BUILD, "t4"), ("accept", 3, K.REVIEW, None)]
)
def test_the_round_gate_builds_the_held_findings_only_on_fix(option, tasks, kind, task):
    asked = gate_asked()
    q = loop.open_question(asked)
    assert (len(asked.plan.tasks), [t.id for t in q.repair]) == (3, ["t4"])
    after, _ = loop.schedule(asked, [AnswerItem(at=NOW, channel="status-view", question=q.id, option=option)], NOW)
    assert (len(after.plan.tasks), after.step.kind, after.step.task) == (tasks, kind, task)
    last = after.plan.tasks[-1]
    assert (last.id, last.fixes) == (("t4", "t3") if option == "fix" else ("t3", "t2"))


def test_a_round_gate_settles_only_by_its_options_while_it_is_open(tmp_path):
    asked = gate_asked()
    q = loop.open_question(asked)
    said = AnswerItem(at=NOW, channel="status-view", question=q.id, text="Fix the findings")
    worded, _ = loop.schedule(asked, [said], NOW)
    assert (worded.questions[-1].answer, loop.open_question(worded).id, len(worded.plan.tasks)) == (None, q.id, 3)
    moved = asked.model_copy(deep=True)
    ask(
        moved,
        Question(
            step=K.REVIEW,
            text="Another question",
            headline="Another question?",
            parts=[Part(label="Context", text="x")],
        ),
        NOW,
    )  # the Change moved on
    stale, _ = loop.schedule(moved, [AnswerItem(at=NOW, channel="status-view", question=q.id, option="fix")], NOW)
    assert (len(stale.plan.tasks), stale.step.kind, stale.step.task) == (3, K.REVIEW, "t3")
    assert stale.questions[0].answer is None  # recorded, a resumed session would receive it as the owner's answer
    store = stored(tmp_path, asked)
    client = TestClient(
        api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    url = "/api/next/changes/c1/answers"
    assert client.post(url, json={"question": q.id, "text": "Fix the findings"}).status_code == 422
    store.write(Lock("c1"), moved)
    assert client.post(url, json={"question": q.id, "option": "fix"}).status_code == 409


def test_each_repair_part_keeps_its_complete_findings():
    c = change()
    c.step = Step(kind=K.REVIEW, task="t3")
    found = [f"- a.txt:{i}: {'x' * 1500} - fix: y" for i in range(1, 5)]
    parts = review.repair(c, c.plan.tasks[2], found)
    assert [t.detail.splitlines() for t in parts] == [found[:2], found[2:]]


def test_a_repair_lists_every_keyed_finding_and_how_to_reject_them():
    task = change().plan.tasks[2]
    assert disputes.rejectable(task) == ("F1", "F2")
    lines = disputes.build_lines(task)
    assert (f"> F1. {ONE}" in lines, f"> F2. {TWO}" in lines) == (True, True)
    assert disputes.REJECT in lines


def test_every_finding_settled_not_to_fix_reaches_later_reviews():
    c = change()
    c.plan.tasks[1].disputes = [
        Dispute(key=f"F{i}", finding=f"a.txt:{i}: p - fix: f", reason="r", upheld=bool(i % 2), left=bool(i % 2))
        for i in range(12)
    ]
    lines = disputes.review_lines(c, None)
    assert sum("(rejection accepted by the reviewer)" in line for line in lines) == 6
    left_open = "(left open: the builder's rejection stands, though a reviewer upheld the finding)"
    assert sum(left_open in line for line in lines) == 6
