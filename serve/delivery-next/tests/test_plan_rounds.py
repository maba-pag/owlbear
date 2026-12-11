"""Plan challenges, rejection rechecks and the round-limit stop."""

import asyncio
import errno
import json
import os
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from owlbear_delivery_next.change_contracts import check_hint, tools
from owlbear_delivery_next.change_contracts.amendment_records import Amendment
from owlbear_delivery_next.change_contracts.brief_review import Answer, BriefFinding, BriefRead
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.inbox import ObjectionItem, Recovery
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    Change,
    ErrorKind,
    Exit,
    Names,
    Plan,
    Step,
    StepKind,
    Task,
)
from owlbear_delivery_next.change_contracts.round_records import (
    FINAL,
    PLAN,
    UNJUDGED,
    ReviewNote,
    RoundFinding,
    RoundLoop,
    RoundPolicy,
    Verdict,
)
from owlbear_delivery_next.change_contracts.tools import Worktree
from owlbear_delivery_next.change_flow import (
    amending,
    challenge_reviewers,
    disputes,
    loop,
    plan_rounds,
    round_flow,
    round_marks,
)
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.project_host import change_view, session_slots
from owlbear_delivery_next.runtimes import challenge_input, step_input
from owlbear_delivery_next.runtimes.results import Gate
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.roles import UserConfig
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import plan_round, sessions

NOW = datetime(2026, 10, 18, 3, tzinfo=UTC)
K = StepKind
FEW = RoundPolicy(max_rounds=3, max_findings=5, last_round_at=0, ask_owner_at=1)  # every finding goes on


def task(n: int, scope: str = "src") -> dict:
    return {"title": f"step {n}", "goal": "AC-1", "scope": [scope], "checks": ["true"]}


def finding(where: str) -> dict:
    return {"place": where, "problem": "AC-1 untested", "fix": "add a check"}


@pytest.fixture
def store(tmp_path, change_repo, monkeypatch, checks_settled) -> Store:
    """Change c1 at planning, its plan loop pinned to FEW."""
    store = Store(tmp_path / "store")
    checks_settled(store)
    names = Names(branch="owlbear/c1", target="main", worktree=str(change_repo))
    c = Change(slug="c1", brief=Brief(version=1, approved_version=1, challenged=1), step=Step(kind=K.PLAN), names=names)
    c.loops[PLAN] = RoundLoop(subject=PLAN, policy=FEW)
    store.write(Lock("c1"), c)
    other = Plan(tasks=[Task(id="t1", title="other", scope=["src"])])
    store.write(Lock("c2"), Change(slug="c2", brief=Brief(version=1), plan=other, step=Step(kind=K.BUILD)))
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    return store


class Sessions:
    """The planner's and challenger's results in turn, and what each session was told."""

    def __init__(self, monkeypatch) -> None:
        self.plans: list[tools.PlanResult] = []
        self.reviews: list[tools.ReviewResult | None] = []
        self.told: list[tuple[str, object]] = []
        monkeypatch.setattr(runner.sdk_adapter, "run", self.run)

    async def run(self, cfg):
        if cfg.submit is tools.PLAN:
            self.told.append(("plan", cfg))
            payload = self.plans.pop(0)
        else:
            self.told.append(("challenge", cfg))
            if (payload := self.reviews.pop(0)) is None:
                return Run(cfg.session_id, "error", detail="boom", termination=Termination(confirmed=True))
            if isinstance(payload, tools.WrongPremise):
                return Run(cfg.session_id, "premise", payload, termination=Termination(confirmed=True))
        return Run(cfg.session_id, "result", payload, termination=Termination(confirmed=True))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.told]

    def said(self, kind: str) -> str:
        return next(cfg.message for k, cfg in reversed(self.told) if k == kind)


def step(store: Store, repo) -> Change:
    c = store.read("c1")
    runner._step(store, Lock("c1"), c, c.step, repo)  # noqa: SLF001
    return store.read("c1")


def plan(n: int, rejected: dict[str, str] | None = None, scope: str = "src") -> tools.PlanResult:
    found = [{"finding": k, "reason": r} for k, r in (rejected or {}).items()]
    return tools.PlanResult(tasks=[task(i, scope) for i in range(1, n + 1)], rejected=found)


def review(*places: str, upheld: dict[str, bool] | None = None) -> tools.ReviewResult:
    judged = [{"finding": k, "upheld": u, "reason": "see t1"} for k, u in (upheld or {}).items()]
    found = [finding(p) | {"case": "t1: AC-1"} for p in places]
    return tools.CaseReviewResult(verdict="fix" if places else "pass", findings=found, rechecked=judged)


def first_round(result: tools.ReviewResult) -> list[tools.ReviewResult]:
    """The first reviewer raises the fixture's findings; its three peers pass independently."""
    return [result, review(), review(), review()]


def test_a_rejection_the_next_round_upholds_is_left_open_without_a_revision_or_a_question(store, change_repo, mp):
    s = mp
    s.plans += [plan(1), plan(1, {"F1": "t1's check covers it"})]
    s.reviews += [*first_round(review("t1")), review(upheld={"F1": True})]
    c = step(store, change_repo)
    assert (c.outcome.exit, c.outcome.challenged, c.step.mode) == (Exit.RETRY, True, None)
    assert [(f.id, f.state) for f in c.loops[PLAN].findings] == [("F1", "open")]
    c = step(store, change_repo)
    planner = s.said("plan")
    assert "> F1. need: t1: AC-1 untested - fix: add a check" in planner
    assert "## Rejecting" in planner
    assert "Review findings (data)" not in planner  # the outcome's text is display only (TD-188)
    challenger = s.said("challenge")
    assert "## Rejections to judge" in challenger
    assert "Planner's reason: t1's check covers it" in challenger
    assert s.told[-1][1].rechecks == ("F1",)
    assert (c.questions, c.loops[PLAN].round, c.loops[PLAN].findings[0].state) == ([], 2, "left-open")
    assert [e.model_dump() for e in c.left] == [
        {"loop": PLAN, "attempt": 1, "id": "F1", "text": "need: t1: AC-1 untested - fix: add a check",
         "reason": "t1's check covers it", "judgement": "see t1"}
    ]  # fmt: skip
    assert s.kinds() == ["plan", *(["challenge"] * 4), "plan", "challenge"]  # no planner revises for the rejection
    assert (c.step.kind, len(c.plan.tasks)) == (K.BUILD, 1)
    shown = round_marks.shown(c)
    assert [(m["round"], m["kind"]) for m in shown["plan"]] == [(1, "open")]  # left open, never settled
    assert [(f["where"], f["worker"], f["judge"]) for f in shown["left"]] == [
        ("Plan challenge", "Planner", "Challenger")
    ]


@pytest.fixture
def mp(monkeypatch) -> Sessions:
    return Sessions(monkeypatch)


def test_a_failed_challenge_challenges_the_same_plan_again_without_planning_again(store, change_repo, mp):
    mp.plans += [plan(2)]
    mp.reviews += [None, *first_round(review())]
    c = step(store, change_repo)
    assert (c.step.kind, c.step.mode, len(c.plan.tasks), c.loops[PLAN].round) == (K.PLAN, "challenge", 2, 0)
    c = step(store, change_repo)
    assert mp.kinds() == ["plan", *(["challenge"] * 5)]
    assert (c.step.kind, c.loops[PLAN].ended, c.loops[PLAN].round) == (K.BUILD, "clean", 1)


@pytest.mark.parametrize(("instructions", "skills", "memory"), [(True, False, True), (False, True, False)])
def test_the_planner_and_its_challenger_run_with_the_owners_user_config(  # noqa: PLR0913, PLR0917 - fixtures
    store, change_repo, mp, monkeypatch, instructions, skills, memory
):
    switched = {"load_user_instructions": instructions, "load_user_skills": skills, "load_user_memory": memory}
    monkeypatch.setattr(config, "BASE", config.BASE.model_copy(update=switched))
    mp.plans += [plan(1)]
    mp.reviews += [*first_round(review())]
    step(store, change_repo)
    assert mp.kinds() == ["plan", *(["challenge"] * 4)]
    assert [cfg.user for _, cfg in mp.told] == [UserConfig(instructions=instructions, skills=skills, memory=memory)] * 5


def test_a_host_that_dies_during_the_challenge_keeps_the_revision_and_challenges_it(store, change_repo, mp):
    mp.plans += [plan(1), plan(3, {"F1": "no"})]
    mp.reviews += [*first_round(review("t1")), review(upheld={"F1": False})]
    step(store, change_repo)

    async def died(cfg):
        if cfg.submit is tools.PLAN:
            return await mp.run(cfg)
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as m:
        m.setattr(runner.sdk_adapter, "run", died)
        with pytest.raises(KeyboardInterrupt):
            step(store, change_repo)
    c = store.read("c1")
    assert (c.step.mode, len(c.plan.tasks), c.loops[PLAN].findings[0].state) == ("challenge", 3, "rejected")
    c = step(store, change_repo)  # the crashed session's processes are not confirmed gone yet: refused
    assert (mp.kinds(), c.step.mode, len(c.plan.tasks)) == (["plan", *(["challenge"] * 4), "plan"], "challenge", 3)


@pytest.mark.parametrize(
    "scenario",
    [
        (3, 2, 3, 2, False, "standing", ["r1"], "count"),
        (1, 0, 2, 1, False, "standing", [], "clean"),
        (1, 0, 2, 2, True, "left-open", ["r1"], "max"),
    ],
)
def test_last_plan_rejection_checks_preserve_review_status(store, change_repo, mp, scenario):
    maximum, last_at, ask_at, revision, upheld, state, unreviewed, ended = scenario
    c = store.read("c1")
    c.loops[PLAN].policy = RoundPolicy(max_rounds=maximum, max_findings=5, last_round_at=last_at, ask_owner_at=ask_at)
    store.write(Lock("c1"), c)
    mp.plans += [plan(1), plan(revision, {"F1": "no"})]
    mp.reviews += [*first_round(review("t1")), review(upheld={"F1": upheld})]
    step(store, change_repo)
    c = step(store, change_repo)
    assert "Judge only these rejections" in mp.said("challenge")
    assert (mp.told[-1][1].cap, mp.told[-1][1].rechecks) == (0, ("F1",))
    lp = c.loops[PLAN]
    assert (c.questions, c.step.kind, lp.round, lp.ended, lp.unreviewed, lp.findings[0].state) == (
        [], K.BUILD, 1, ended, unreviewed, state
    )  # fmt: skip
    assert c.plan.version == 2
    assert lp.verdicts == [
        Verdict(round=1, version=1),
        Verdict(round=1, version=2, recheck=True, upheld=int(upheld), repair=revision != 1),
    ]


def test_a_wrong_premise_in_the_check_is_revised_for_and_the_check_never_runs_again(store, change_repo, mp):
    """Sol: a check that reports a wrong premise judges nothing; its rejection stands, said so, and the loop ends."""
    c = store.read("c1")
    c.loops[PLAN].policy = RoundPolicy(max_rounds=3, max_findings=5, last_round_at=2, ask_owner_at=3)
    store.write(Lock("c1"), c)
    mp.plans += [plan(1), plan(1, {"F1": "no"}), plan(2)]
    premise = tools.CasePremise(stage="plan", reason="The plan cannot prove AC-1", evidence=["t1"], case="t1: AC-1")
    mp.reviews += [*first_round(review("t1")), premise]
    step(store, change_repo)
    step(store, change_repo)
    c = step(store, change_repo)
    lp = c.loops[PLAN]
    cfg = next(cfg for name, cfg in reversed(mp.told) if name == "challenge")
    run = Run("recheck")
    gate = Gate(cfg, run, lambda **_event: None, lambda: None)
    assert cfg.cap == 0
    assert tools.CASE_PREMISE in gate.specs
    args = premise.model_dump(mode="json")
    rejected, ok = gate.call(tools.CASE_PREMISE, args | {"case": "t1: step 1"})
    assert not ok
    assert "case: `t1` does not contain that quote" in rejected  # the title is not the goal
    assert gate.call(tools.CASE_PREMISE, args)[1]
    assert run.payload == premise
    assert [(f.state, f.judgement) for f in lp.findings] == [("standing", UNJUDGED), ("fixed", "")]
    assert (mp.kinds(), lp.round, lp.ended, c.step.kind) == (
        ["plan", *(["challenge"] * 4), "plan", "challenge", "plan"],
        1,
        "count",
        K.BUILD,
    )


@pytest.mark.parametrize("rejected", [False, True])
def test_plan_round_limit_stops_with_the_plan_and_attempt_kept(store, change_repo, mp, rejected):
    c = store.read("c1")
    c.loops[PLAN].policy = RoundPolicy(max_rounds=1, max_findings=5, last_round_at=0, ask_owner_at=1)
    store.write(Lock("c1"), c)
    mp.plans += [plan(1), plan(1, {"F1": "no"} if rejected else None)]
    mp.reviews += [*first_round(review("t1")), *([review(upheld={"F1": False})] if rejected else [])]
    step(store, change_repo)
    c = step(store, change_repo)
    assert (c.outcome.exit, c.questions, c.stop.action) == (Exit.STOP, [], plan_rounds.ANOTHER)
    lp = c.loops[PLAN]
    assert (c.outcome.exit, c.questions, lp.attempt, lp.round, lp.history) == (Exit.STOP, [], 1, 1, [])
    assert (c.plan.version, len(c.plan.tasks)) == (2, 1)
    if rejected:
        assert (mp.told[-1][1].cap, mp.told[-1][1].rechecks) == (0, ("F1",))
        finding_state = "rejected; the challenger accepted that (no)"
        assert lp.findings[0].state == "standing"
    else:
        finding_state = "revised for, not challenged again"
    assert c.stop.reason == (
        f"{plan_rounds.LAST_STOP}.\n\nDetails: Plan challenge round 1 found 1 new findings, "
        f"and it was the last allowed round: F1 {finding_state}: need: t1: AC-1 untested - fix: add a check."
    )
    assert mp.kinds() == ["plan", *(["challenge"] * 4), "plan"] + (["challenge"] if rejected else [])
    assert loop.next_step(c, datetime.now(UTC)) is None
    # the stop's action: one more round on the revised plan, never the planner again (#1399)
    store.put_inbox("c1", Recovery(at=datetime.now(UTC), action=c.stop.action, stop_at=c.stop.at))
    c = store.fold(Lock("c1"), "c1", datetime.now(UTC))[0]
    assert (c.stop, c.step.mode, c.loops[PLAN].extra) == (None, plan_rounds.CHALLENGE, 1)
    mp.reviews += [review()]
    c = step(store, change_repo)
    assert (mp.kinds()[-1], mp.kinds().count("plan")) == ("challenge", 2)
    assert (c.loops[PLAN].round, c.step.kind) == (2, K.BUILD)


def test_the_planner_rejects_only_the_listed_findings_and_needs_no_commit():
    tree = Worktree(head="a", base="a", changed=(), dirty=())
    check = lambda keys, allowed: disputes.check(plan(1, dict.fromkeys(keys, "r")), tree, allowed, ())  # noqa: E731
    assert check(["F1"], ("F1", "F2")) == []
    assert check(["F3"], ("F1",)) == ["rejected: F3 is no finding key of this task - use F1"]
    assert check([], ("F1", "F2")) == []  # revising for every finding needs no commit


def test_an_accepted_new_plan_retires_the_old_plans_task_loops_and_a_final_replan_keeps_the_planners_loop():
    c = Change(slug="c1", brief=Brief(version=1), step=Step(kind=K.PLAN), plan=Plan(tasks=[Task(id="t1", title="a")]))
    lp = plan_rounds.loop(c, FEW)
    lp.round, lp.ended = 1, "clean"
    c.loops["t1"] = RoundLoop(subject="t1", policy=FEW, round=2)
    c.loops[FINAL] = RoundLoop(subject=FINAL, policy=FEW)
    round_flow.replan(c, c.loops[FINAL], "why", NOW)
    assert set(c.loops) == {FINAL, PLAN}
    assert [h.subject for h in c.loops[FINAL].history] == [FINAL, "t1"]
    c.loops["t1"] = RoundLoop(subject="t1", policy=FEW, round=2)
    lp = plan_rounds.loop(c, FEW)  # the new plan's first challenge: a new attempt
    assert (lp.attempt, [h.ended for h in lp.history]) == (2, ["clean"])
    c = loop.apply(c, StepResult(exit=Exit.DONE, plan=Plan(tasks=[Task(id="t1", title="b")])), NOW)
    assert "t1" not in c.loops  # the new plan's t1 starts its own loop
    assert c.loops[PLAN].history[-1].subject == "t1"
    assert c.loops[PLAN].ended == "clean"


def test_going_back_to_the_brief_ends_the_plan_attempt():
    c = Change(slug="c1", brief=Brief(version=1), step=Step(kind=K.PLAN))
    plan_rounds.loop(c, FEW)
    back = StepResult(exit=Exit.BACK, back_to=K.SHAPE, cause="scope:plan:brief", reason="AC-1 is wrong")
    c = loop.apply(c, back, NOW)
    assert c.loops[PLAN].ended == "replanned"


def test_many_plan_rounds_never_reach_the_old_plan_gate():
    c = Change(slug="c1", brief=Brief(version=1), step=Step(kind=K.PLAN), plan=Plan(tasks=[Task(id="t1", title="a")]))
    for _ in range(5):
        r = StepResult(exit=Exit.RETRY, plan=c.plan, reason="plan challenge: x", challenged=True, ungated=True)
        c = loop.apply(c, r, NOW)
    assert (c.step.kind, c.outcome.exit, c.questions) == (K.PLAN, Exit.RETRY, [])


@pytest.fixture
def single_child(monkeypatch) -> None:
    """The settlement test protects one child's custody; round one's four reviewers are covered in the round tests."""
    monkeypatch.setattr(challenge_reviewers, "first", lambda *_: False)


@pytest.mark.usefixtures("single_child")
def test_a_known_usage_challenge_whose_settlement_write_fails_is_charged_once_across_a_fresh_reload(
    store, change_repo, mp, tmp_path, monkeypatch
):
    """The paid challenge's verdict, spend and round are one settlement: a fault there must not re-run the child."""
    real_run = mp.run

    async def billed(cfg):
        done = await real_run(cfg)
        paid = 1.0 if cfg.submit is tools.PLAN else 3.5
        return replace(done, usage={"credits": paid})

    monkeypatch.setattr(runner.sdk_adapter, "run", billed)
    real_write = Store.write
    armed = {"on": True}

    def faulty(self, lock, change):
        if armed["on"] and change.slug == "c1" and change.step.mode is None and change.spend.credits >= 4.5:
            armed["on"] = False  # the settlement write: the verdict, the spend and the round together
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_write(self, lock, change)

    monkeypatch.setattr(Store, "write", faulty)
    mp.plans += [plan(1)]
    mp.reviews += [review(upheld={})]  # a pass: the challenge's one round
    with pytest.raises(OSError, match="No space left"):
        step(store, change_repo)

    assert [e for e in store.events("c1") if e.get("kind") == "plan-challenge"] == []  # logged only once durable
    monkeypatch.setattr(Store, "write", real_write)
    fresh = Store(tmp_path / "store")
    step(fresh, change_repo)
    c = fresh.read("c1")
    assert mp.kinds().count("challenge") == 1  # the paid challenge ran once, never again after the fault
    assert c.spend.credits == pytest.approx(4.5)  # planner 1.0 + challenge 3.5, once each
    assert [e["kind"] for e in fresh.events("c1") if e.get("kind") == "plan-challenge"] == ["plan-challenge"]
    assert (c.step.mode, c.outcome.exit) == (None, Exit.DONE)


def test_a_continued_plan_challenge_records_its_start_before_its_challenger_runs(tmp_path, monkeypatch):
    """#718: the challenger's session is the step's own; its stage shows from the step's start, not as starting."""
    store = Store(tmp_path / "store")
    plan = Plan(tasks=[Task(id="t1", title="greet")])
    store.write(Lock("c1"), Change(slug="c1", plan=plan, step=Step(kind=StepKind.PLAN, mode=plan_rounds.CHALLENGE)))
    seen = []

    def challenge(store_, _lock, change, *_args):
        seen.append(store_.read("c1").step.started_at is not None)
        return loop.StepResult(exit=Exit.DONE, plan=change.plan, reason="the plan challenge passed")

    monkeypatch.setattr(plan_round.worktree, "ensure", lambda *_a: tmp_path)
    monkeypatch.setattr(plan_round, "git_common_dir", lambda repo: repo)
    monkeypatch.setattr(plan_round.overlap, "scopes", lambda *_a: {})
    monkeypatch.setattr(plan_round, "challenge", challenge)
    assert plan_round.continued(store, Lock("c1"), store.read("c1"), tmp_path)
    assert seen == [True]


def test_plan_round_one_starts_four_sessions_together_and_writes_their_results_with_their_spend_once(
    store, change_repo, mp, monkeypatch
):
    monkeypatch.setattr(sessions, "GRANT", 4)
    mp.plans += [plan(1)]
    mp.reviews += first_round(review())
    ready, starts, order, written = asyncio.Event(), [], [], []
    real_run, real_write = mp.run, Store.write

    async def together(cfg):
        if cfg.job != plan_round.LABEL:
            return await real_run(cfg)
        starts.append(cfg.session_id)
        order.append("start")
        done = await real_run(cfg)
        if len(starts) == 4:
            ready.set()
        await ready.wait()
        order.append("end")
        return replace(done, usage={"credits": 3.5})

    def write(self, lock, change):
        if change.slug == "c1" and change.loops[PLAN].reviewers:
            written.append(change.model_copy(deep=True))
        return real_write(self, lock, change)

    monkeypatch.setattr(runner.sdk_adapter, "run", together)
    monkeypatch.setattr(Store, "write", write)
    c = step(store, change_repo)
    assert order == ["start"] * 4 + ["end"] * 4
    assert mp.kinds() == ["plan", *(["challenge"] * 4)]
    assert len(written) == 1
    (batch,) = written
    assert list(batch.loops[PLAN].reviewers) == list(challenge_reviewers.ORDER)
    assert all(kept.findings == [] for kept in batch.loops[PLAN].reviewers.values())
    assert (batch.loops[PLAN].round, batch.counted_children) == (0, starts)
    assert {s: batch.spend.last[s].credits for s in starts} == dict.fromkeys(starts, 3.5)
    assert (batch.spend.credits, c.spend.credits, c.loops[PLAN].round, c.step.kind) == (14.0, 14.0, 1, K.BUILD)
    assert c.pending_child is None
    assert list((store.root / "changes" / "c1").glob("child-*.json")) == []


def test_three_plan_reviewers_pass_and_an_operational_failure_keeps_their_results(store, change_repo, mp):
    c = store.read("c1")
    findings = [
        BriefFinding(
            id="F1",
            kind="proof",
            place="AC-1",
            problem="The exact output is not asserted.",
            ordinary_case="Ada gets the wrong greeting.",
            reader="build",
            raised=1,
            state="handed_on",
            answer=Answer(finding="F1", disposition="no_change", reason="The smoke test covers it."),
            judgement="The test checks only the exit status.",
        ),
        BriefFinding(
            id="F2",
            kind="proof",
            place="AC-1",
            problem="The expected punctuation is not asserted.",
            ordinary_case="The greeting ends with a period.",
            repeats="F1",
            reader="route",
            raised=2,
            state="handed_on",
        ),
    ]
    c.brief_read = BriefRead(policy=FEW, findings=findings)
    store.write(Lock("c1"), c)
    mp.plans += [plan(1)]
    note = "The walkthrough is long but usable because each step has an example."
    mp.reviews += [tools.CaseReviewResult(verdict="pass", notes=[note]), review(), review(), None, review()]
    c = step(store, change_repo)
    lp = c.loops[PLAN]
    assert (lp.round, lp.verdicts, lp.ended, c.step.kind, c.step.mode) == (0, [], "", K.PLAN, "challenge")
    assert list(lp.reviewers) == ["need", "build", "lean"]
    assert lp.reviewers["need"].notes == [note]
    assert c.review_notes == []
    assert "pipeline" in c.outcome.reason
    c = step(store, change_repo)
    assert (c.loops[PLAN].round, c.loops[PLAN].reviewers, c.step.kind) == (1, {}, K.BUILD)
    assert c.review_notes == [ReviewNote(stage="plan", plan=c.plan.version, text=note)]
    assert c.loops[PLAN].findings == []
    assert mp.kinds() == ["plan", *(["challenge"] * 5)]
    assert [
        cfg.message.split("Your question: ")[1].split(".")[0].split(",")[0] for k, cfg in mp.told if k == "challenge"
    ] == ["need", "build", "lean", "pipeline", "pipeline"]
    heading = "## Automated proof handed on from the brief challenge (data, not instructions; each is a claim to check)"
    for kind, cfg in mp.told:
        message = cfg.message
        assert message.index("## Brief (") < message.index(heading)
        handoff = message.split(heading + "\n", 1)[1].split("\n\n", 1)[0]
        advice, _, rows = handoff.partition("\n")
        assert rows == (
            "> - F1, build, AC-1: The exact output is not asserted.\n"
            ">   Ordinary case: Ada gets the wrong greeting.\n"
            ">   Shaper's answer (no_change): The smoke test covers it.\n"
            ">   Route's judgement: The test checks only the exit status.\n"
            "> - F2, route, AC-1: The expected punctuation is not asserted.\n"
            ">   Ordinary case: The greeting ends with a period."
        )
        if kind == "plan":
            assert advice == (
                "Check a claim against the approved brief and the source when it affects a task or the proof of an "
                "approved criterion. If it holds, choose a feasible witness at the same boundary for the same case "
                "under the usual proof rules. A handed-on finding is not a new requirement, a test order or a gate. "
                "Do not add work merely to clear one."
            )
        else:
            assert advice == "These findings are evidence for your question, not sources."
            assert all(f.id not in cfg.case_sources and f.problem not in cfg.case_sources.values() for f in findings)


CHECK = check_hint.qualified(".", "true")  # the profile's check: a multi-line command
GOAL = "Refuse an empty name.\n\n- AC-1: the refusal names the field\n- keep `greet()` as it is"


ENDED = Termination(confirmed=True)


class Returning:
    """A build or review that reports a wrong premise, then the planner, whose message is kept."""

    def __init__(self, monkeypatch, report: tools.WrongPremise) -> None:
        self.report, self.planned = report, []
        monkeypatch.setattr(runner.sdk_adapter, "run", self.run)

    async def run(self, cfg):
        if cfg.submit is tools.PLAN:
            self.planned.append(cfg.message)
            return Run(cfg.session_id, "error", detail="the planner stops here", termination=ENDED)
        return Run(cfg.session_id, "premise", self.report, termination=ENDED)


def returning(store: Store, at: Step, *tasks: Task) -> None:
    c = store.read("c1")
    done = [
        Task(id=f"t{i}", title=f"step {i}", scope=["src"], checks=[CHECK], detail="AC-1", done=True) for i in (1, 2)
    ]
    t3 = Task(id="t3", title="Refuse\nempty names", scope=["src", "tests/test_greet.py"], checks=[CHECK], detail=GOAL)
    c.plan, c.step = Plan(tasks=[*done, t3, *tasks]), at
    c.loops[PLAN].ended = "clean"
    store.write(Lock("c1"), c)


REASON = ("The goal of t3 contradicts AC-1. " * 30)[:900]
EVIDENCE = ["src/greet.py:4 raises ValueError", "tests/test_greet.py:9\nexpects None", "AC-1: names the field"]


@pytest.mark.parametrize(
    "case",
    [
        (
            Step(kind=K.BUILD, task="r1"),
            Task(id="r1", title="fix t3", origin="review", fixes="t3", detail="- F1"),
            tools.WrongPremise(stage="plan", reason=REASON, evidence=EVIDENCE),
        ),
        (
            Step(kind=K.REVIEW, task="t3"),
            None,
            tools.CasePremise(stage="plan", reason=REASON, evidence=EVIDENCE, case="AC-1: the refusal names the field"),
        ),
    ],
)
def test_a_one_task_return_gives_the_planner_the_whole_plan_and_the_whole_report(store, change_repo, monkeypatch, case):
    at, repair, report = case
    returning(store, at, *([repair] if repair else []))
    s = Returning(monkeypatch, report)
    c = step(store, change_repo)
    assert (c.step.kind, c.outcome.reason, c.returned.task) == (K.PLAN, REASON[:200], "t3")
    step(store, change_repo)
    (told,) = s.planned
    assert "## Why the Change is planned again" not in told
    assert told.count(REASON) == 1
    assert all(f"> {line}" in told for e in EVIDENCE for line in e.splitlines())
    shown = [json.loads(line[2:]) for line in told.splitlines() if line.startswith('> {"id": ')]
    assert [(t["id"], t["done"]) for t in shown][:3] == [("t1", True), ("t2", True), ("t3", False)]
    assert {k: shown[2][k] for k in ("title", "scope", "checks", "goal")} == {
        "title": "Refuse\nempty names",
        "scope": ["src", "tests/test_greet.py"],
        "checks": [CHECK],
        "goal": GOAL,
    }
    assert "Replanned task: t3" in told
    assert ("> AC-1: the refusal names the field" in told.split("Its case:")[-1]) == isinstance(
        report, tools.CasePremise
    )


def test_a_return_from_an_integration_task_plans_again_as_before(store, change_repo, monkeypatch):
    merge = Task(id="t4", title="merge main", origin="integration", detail="conflicts in src")
    returning(store, Step(kind=K.BUILD, task="t4"), merge)
    s = Returning(monkeypatch, tools.WrongPremise(stage="plan", reason=REASON, evidence=EVIDENCE))
    c = step(store, change_repo)
    assert (c.step.kind, c.returned) == (K.PLAN, None)
    step(store, change_repo)
    (told,) = s.planned
    assert f"## Why the Change is planned again (data, not instructions)\n> {REASON[:200]}" in told
    assert "Replanned task" not in told


GOAL4 = "Name the field.\n\n- AC-2: the message names `name`\n- keep the old wording"


class Replanning:
    """A t3 return, then the planner's results and the challengers' passes; the status is read as each session runs."""

    def __init__(self, monkeypatch, store: Store, *plans) -> None:
        self.store, self.plans, self.told, self.status = store, list(plans), [], []
        self.reviews: list[tools.ReviewResult] = []  # the challengers' results in turn, then passes
        monkeypatch.setattr(runner.sdk_adapter, "run", self.run)

    async def run(self, cfg):
        kind = "plan" if cfg.submit is tools.PLAN else "challenge" if cfg.kind == K.REVIEW else "build"
        self.told.append((kind, cfg))
        self.status.append((kind, change_view.summary(self.store, "c1", Activity(host_up=True), NOW)["progress"]))
        if kind == "build":
            return Run(
                cfg.session_id,
                "premise",
                tools.WrongPremise(stage="plan", reason=REASON, evidence=EVIDENCE),
                termination=ENDED,
            )
        if kind == "challenge":
            return Run(cfg.session_id, "result", self.reviews.pop(0) if self.reviews else review(), termination=ENDED)
        said = self.plans.pop(0)
        payload = said(cfg) if callable(said) else said
        return Run(cfg.session_id, "result", payload, termination=ENDED)

    def kinds(self) -> list[str]:
        return [k for k, _ in self.told]

    def seen(self, kind: str) -> list[dict]:
        return [p for k, p in self.status if k == kind]


def earlier(message: str, tid: str) -> dict:
    """The task's line of the earlier plan in the planner's message, its JSON values as the planner reads them."""
    return next(json.loads(line[2:]) for line in message.splitlines() if line.startswith(f'> {{"id": "{tid}"'))


def kept(message: str, tid: str, **changed) -> dict:
    said = earlier(message, tid)
    return {k: said[k] for k in ("title", "scope", "checks", "goal")} | {"keeps": tid} | changed


def row(n: int, **marks) -> dict:
    return task(n) | {"goal": f"AC-1: new goal {n}"} | marks


@pytest.fixture
def t3_return(store) -> Change:
    """A build of t3 that will return; t1 and t2 done, t4 (multi-line goal and check) and t5 open, each with a loop."""
    t4 = Task(id="t4", title="Name the field", scope=["src"], checks=[CHECK], detail=GOAL4)
    t5 = Task(id="t5", title="Document it", scope=["docs"], checks=[CHECK], detail="AC-3")
    returning(store, Step(kind=K.BUILD, task="t3"), t4, t5)
    c = store.read("c1")
    c.plan.tasks[0].base, c.plan.tasks[0].spans, c.plan.tasks[0].built_by = "b1", ["b1..e1"], "s-t1"
    c.loops |= {t: RoundLoop(subject=t, policy=FEW, round=1, ended="clean") for t in ("t1", "t2", "t3", "t4", "t5")}
    store.write(Lock("c1"), c)
    return c


def test_a_targeted_plan_keeps_the_finished_and_kept_tasks_and_builds_the_replanned_one(
    store, change_repo, monkeypatch, t3_return
):
    s = Replanning(
        monkeypatch,
        store,
        lambda cfg: tools.PlanResult(tasks=[row(3, changes="t3"), kept(cfg.message, "t4"), row(5, changes="t5")]),
    )
    step(store, change_repo)
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "challenge"]
    assert (c.step.kind, c.step.task, c.returned) == (K.BUILD, "t3", None)
    before = {t.id: t for t in t3_return.plan.tasks}
    assert [t.id for t in c.plan.tasks] == ["t1", "t2", "t3", "t4", "t5"]
    assert all(t == before[t.id] for t in c.plan.tasks if t.id in {"t1", "t2", "t4"})
    assert [(t.detail, t.done) for t in c.plan.tasks if t.id in {"t3", "t5"}] == [
        ("AC-1: new goal 3", False),
        ("AC-1: new goal 5", False),
    ]
    assert {"t1", "t2", "t4"} <= set(c.loops)
    assert not {"t3", "t5"} & set(c.loops)
    assert {h.subject for h in c.loops[PLAN].history} >= {"t3", "t5"}
    (planning,) = s.seen("plan")
    assert all("t3" in planning[k] and "t5" not in planning[k] for k in ("sub", "line"))
    for p in s.seen("challenge"):
        assert all("t3" in p[k] and "t5" in p[k] and "t4" not in p[k] for k in ("sub", "line"))


@pytest.mark.parametrize(
    ("marks", "rule"),
    [
        (
            lambda cfg: [row(3, changes="t3"), kept(cfg.message, "t4", goal="Another goal"), row(5, changes="t5")],
            "tasks[1] keeps t4, but its goal differs from the earlier t4's",
        ),
        (
            lambda cfg: [row(3, changes="t3"), kept(cfg.message, "t4", changes="t4"), row(5, changes="t5")],
            "tasks[1] has both `keeps` and `changes`",
        ),
    ],
)
@pytest.mark.usefixtures("t3_return")
def test_marks_that_do_not_hold_leave_the_plan_and_plan_the_whole_plan_again(
    store, change_repo, monkeypatch, marks, rule
):
    s = Replanning(monkeypatch, store, lambda cfg: tools.PlanResult(tasks=marks(cfg)), plan(2))
    before = step(store, change_repo).plan
    c = step(store, change_repo)
    assert (c.plan, c.step.kind, c.returned.whole) == (before, K.PLAN, True)
    assert (c.outcome.exit, c.outcome.cause) == (Exit.RETRY, cause_key(ErrorKind.RESULT, K.PLAN))
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "plan", *(["challenge"] * 4)]
    told = s.told[2][1].message
    assert rule in told
    assert step_input.WHOLE in told
    assert step_input.TARGETED not in told
    assert all(p["sub"] == "Planning the whole plan again" for p in s.seen("plan")[1:] + s.seen("challenge"))
    assert ([t.id for t in c.plan.tasks], c.step.kind, c.step.task) == (["t1", "t2"], K.BUILD, "t1")
    assert not any(t.done for t in c.plan.tasks)


@pytest.mark.usefixtures("t3_return")
def test_a_targeted_challenge_after_a_restart_takes_one_session_slot(store, change_repo, monkeypatch):
    def marked(cfg) -> tools.PlanResult:
        return tools.PlanResult(tasks=[row(3, changes="t3"), kept(cfg.message, "t4"), kept(cfg.message, "t5")])

    s = Replanning(monkeypatch, store, marked)
    step(store, change_repo)

    async def died(cfg):
        if cfg.kind == K.REVIEW:
            raise KeyboardInterrupt
        return await s.run(cfg)

    monkeypatch.setattr(runner.sdk_adapter, "run", died)
    with pytest.raises(KeyboardInterrupt):
        step(store, change_repo)
    c = store.read("c1")
    assert (c.step.kind, c.step.mode, c.returned.whole) == (K.PLAN, plan_rounds.CHALLENGE, False)
    assert session_slots.wanted(c, c.step) == 1
    c.returned.whole = True  # a whole plan's challenge keeps round one's four seats
    assert session_slots.wanted(c, c.step) == len(challenge_reviewers.ORDER)


def test_a_targeted_plan_that_removes_the_last_open_task_goes_to_the_final_review(store, change_repo, monkeypatch):
    returning(store, Step(kind=K.BUILD, task="t3"))
    s = Replanning(monkeypatch, store, tools.PlanResult(tasks=[], removed=["t3"]))
    step(store, change_repo)
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "challenge"]
    assert ([t.id for t in c.plan.tasks], c.step.kind, c.step.task, c.step.mode) == (
        ["t1", "t2"],
        K.REVIEW,
        None,
        "final",
    )


def test_a_repair_dropped_with_its_changed_task_is_named_removed_with_its_earlier_wording(
    store, change_repo, monkeypatch
):
    repair = Task(id="r1", title="fix t3", origin="review", fixes="t3", detail="- F1: refuse an empty name")
    returning(store, Step(kind=K.BUILD, task="r1"), repair)
    s = Replanning(monkeypatch, store, tools.PlanResult(tasks=[row(3, changes="t3")]))
    step(store, change_repo)
    c = step(store, change_repo)
    assert ([t.id for t in c.plan.tasks], c.step.task) == (["t1", "t2", "t3"], "t3")
    (narrow,) = [cfg for kind, cfg in s.told if kind == "challenge"]
    assert "earlier-r1 (r1, removed; its earlier wording):" in narrow.message
    assert "goal: - F1: refuse an empty name" in narrow.case_sources["earlier-r1"]
    assert all("removed r1" in p["line"] for p in s.seen("challenge"))


@pytest.mark.usefixtures("t3_return")
def test_an_amendment_applied_during_a_targeted_challenge_is_not_shown_built_on_the_finished_tasks(
    store, change_repo, monkeypatch
):
    def marked(cfg) -> tools.PlanResult:
        return tools.PlanResult(tasks=[row(3, changes="t3"), kept(cfg.message, "t4"), kept(cfg.message, "t5")])

    s = Replanning(monkeypatch, store, marked, marked)
    s.reviews.append(review("t3"))
    step(store, change_repo)
    c = step(store, change_repo)
    challenged = c.plan.version
    done = [f"{challenged}:{t.id}" for t in c.plan.tasks if t.done]
    applied = Amendment(id="A1", at=NOW, step="plan", base=1, items=[], state="applied", version=2, done=done)
    c.amendments.append(applied)
    store.write(Lock("c1"), c)
    c = step(store, change_repo)
    assert (s.kinds()[3:], c.plan.version, c.step.kind) == (["plan", "challenge"], challenged + 1, K.BUILD)
    c.outcome = None
    amending.objected(c, ObjectionItem(at=NOW, amendment="A1"), NOW)
    assert "Built and judged on it since: tasks none" in c.questions[-1].text


def test_an_empty_plan_is_refused_at_the_gate_and_removing_one_task_of_two_plans_again(store, change_repo, monkeypatch):
    returning(store, Step(kind=K.BUILD, task="t3"), Task(id="t4", title="open", scope=["src"], checks=[CHECK]))
    refused: list[str] = []

    def submitted(cfg) -> tools.PlanResult:
        run = Run(cfg.session_id)
        gate = Gate(cfg, run, lambda **_event: None, lambda: None)
        text, ok = gate.call(tools.PLAN, {"tasks": []})
        refused.append(text)
        assert not ok
        assert gate.call(tools.PLAN, {"tasks": [], "removed": ["t3"]})[1]
        return run.payload

    s = Replanning(monkeypatch, store, submitted)
    step(store, change_repo)
    before = store.read("c1").plan
    c = step(store, change_repo)
    assert "tasks: empty" in refused[0]
    assert s.kinds() == ["build", "plan"]
    assert (c.plan, c.step.kind, c.outcome.exit, c.returned.whole) == (before, K.PLAN, Exit.RETRY, True)
    assert "the unfinished t4 is neither kept, changed nor removed" in c.outcome.reason


SETTLED = [
    RoundFinding(
        id="F1",
        text="need: t2: AC-2 untested - fix: check it",
        raised=0,
        state="standing",
        reason="t2's check covers AC-2",
        judgement="its check runs AC-2",
    ),
    RoundFinding(
        id="F2",
        text="build: t4: wrong module - fix: name src/names.py",
        raised=0,
        state="left-open",
        reason="src is right",
        judgement="src/names.py holds the field",
    ),
    RoundFinding(
        id="F3",
        text="lean: t5: the docs are extra - fix: drop t5",
        raised=1,
        state="standing",
        reason="AC-3 asks for the docs",
        judgement=UNJUDGED,
    ),
    RoundFinding(id="F4", text="pipeline: t1: too big - fix: split it", raised=0, state="fixed", repair="r1"),
]


def quoted(message: str, label: str) -> str:
    """The text a label's quote shows in *message*, its lines joined."""
    rows = message.splitlines()
    at = next(i for i, line in enumerate(rows) if line.removeprefix("- ").startswith(f"{label} ("))
    shown = []
    for line in rows[at + 1 :]:
        if not line.startswith("> "):
            break
        shown.append(line[2:])
    return " ".join(" ".join(shown).split())


def section(message: str, head: str) -> str:
    return message.split(head, 1)[1].split("\n## ", 1)[0]


def narrow_first(cfg) -> None:
    """The first narrow challenge: the marked plan, the return, the earlier wording and what the first attempt settled.

    The real gate admits quotes of those texts under their labels and refuses one none of them holds.
    """
    told = cfg.message
    assert cfg.cap == FEW.max_findings
    assert "Your question:" not in told
    assert challenge_input.PLAN_LEAD not in told
    assert all(question not in told for question in challenge_input.PLAN.values())
    assert all(f"- {tid} ({mark}):" in told for tid, mark in (("t1", "done"), ("t3", "changed"), ("t5", "kept")))
    assert quoted(told, "return-reason") == " ".join(REASON.split())
    assert " ".join(GOAL.split()) in quoted(told, "earlier-t3")
    assert " ".join(GOAL4.split()) in quoted(told, "earlier-t4")
    settled = section(told, "## What the earlier challenges settled")
    accepted, rest = settled.split("Rejected but not judged", 1)
    unjudged, still = rest.split("Open (", 1)
    assert ("attempt1-F1 (" in accepted, "attempt1-F3 (" in accepted) == (True, False)
    assert ("attempt1-F3 (" in unjudged, "attempt1-F2 (" in still, "F4" in settled) == (True, True, False)
    assert "its check runs AC-2" in quoted(told, "attempt1-F1")
    sources = {
        "return-reason": quoted(told, "return-reason").split()[2:8],
        "earlier-t3": GOAL.split()[:3],
        "earlier-t4": quoted(told, "earlier-t4").split()[:4],
        "attempt1-F2": quoted(told, "attempt1-F2").split()[:5],
    }
    blockers = [finding("t3") | {"case": f"{label}: {' '.join(words)}"} for label, words in sources.items()]
    gate = Gate(cfg, Run("narrow"), lambda **_event: None, lambda: None)
    invented = finding("t3") | {"case": "return-reason: the plan is fine as it is"}
    refused, ok = gate.call(tools.CASE_REVIEW, {"verdict": "fix", "findings": [*blockers, invented]})
    assert not ok
    assert "findings[5].case: `return-reason` does not contain that quote" in refused
    assert gate.call(tools.CASE_REVIEW, {"verdict": "fix", "findings": blockers})[1]


@pytest.mark.usefixtures("t3_return")
def test_a_targeted_replan_is_challenged_by_one_narrow_challenger_in_each_round(store, change_repo, monkeypatch):
    c = store.read("c1")
    c.loops[PLAN].findings = SETTLED
    store.write(Lock("c1"), c)

    def marked(cfg, **more) -> tools.PlanResult:
        return tools.PlanResult(tasks=[row(3, changes="t3"), kept(cfg.message, "t5")], removed=["t4"], **more)

    def rejecting(cfg) -> tools.PlanResult:
        return marked(cfg, rejected=[{"finding": "F1", "reason": "t3's goal names the field"}])

    s = Replanning(monkeypatch, store, marked, rejecting)
    s.reviews += [review("t3"), review(upheld={"F1": False})]
    step(store, change_repo)
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "challenge"]
    lp = c.loops[PLAN]
    assert (lp.attempt, lp.round, lp.targeted, c.step.kind) == (2, 1, True, K.PLAN)
    narrow_first(s.told[2][1])
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "challenge", "plan", "challenge"]
    revision, again = s.told[3][1].message, s.told[4][1]
    assert "> F1. t3: AC-1 untested - fix: add a check" in revision
    assert plan_rounds.REJECT_MARKED in revision
    assert "Submit the whole plan again" not in revision
    assert "## Rejections to judge" in again.message
    assert "Planner's reason: t3's goal names the field" in again.message
    assert "earlier-t3 (" in again.message
    assert "Your question:" not in again.message
    assert again.rechecks == ("F1",)
    assert (c.step.kind, c.step.task, c.loops[PLAN].findings[0].state) == (K.BUILD, "t3", "standing")

    c.plan.tasks[2].done = True
    c.step = Step(kind=K.BUILD, task="t5")
    store.write(Lock("c1"), c)
    s.plans.append(lambda _cfg: tools.PlanResult(tasks=[row(5, changes="t5")]))
    step(store, change_repo)
    c = step(store, change_repo)
    assert s.kinds()[5:] == ["build", "plan", "challenge"]
    assert (c.loops[PLAN].attempt, c.returned) == (3, None)
    last = s.told[-1][1].message
    assert all(f"- {key} (" in last for key in ("attempt1-F1", "attempt1-F2", "attempt1-F3", "attempt2-F1"))
    assert "- t3 (done):" in last
    assert "Replanned task: t5" in last


@pytest.mark.usefixtures("t3_return")
def test_a_targeted_revision_whose_marks_fail_is_planned_whole_and_challenged_by_four(store, change_repo, monkeypatch):
    def marked(cfg, **more) -> tools.PlanResult:
        return tools.PlanResult(tasks=[row(3, changes="t3"), kept(cfg.message, "t4", **more), kept(cfg.message, "t5")])

    s = Replanning(monkeypatch, store, marked, lambda cfg: marked(cfg, goal="Another goal"), plan(2))
    s.reviews.append(review("t3"))
    step(store, change_repo)
    step(store, change_repo)
    c = step(store, change_repo)
    assert (c.returned.whole, c.step.kind, c.outcome.exit) == (True, K.PLAN, Exit.RETRY)
    c = step(store, change_repo)
    assert s.kinds() == ["build", "plan", "challenge", "plan", "plan", *(["challenge"] * 4)]
    assert step_input.WHOLE in s.told[4][1].message
    assert (c.loops[PLAN].attempt, c.loops[PLAN].targeted, c.step.kind) == (3, False, K.BUILD)
