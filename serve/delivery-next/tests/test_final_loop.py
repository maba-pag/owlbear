"""TD-208, TD-215, TD-216: the final review's loop, its completion record, a re-entry and the restart."""

import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, ConsentItem, RestartItem
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    Change,
    Criterion,
    Exit,
    Inputs,
    ItemRef,
    MergeConsent,
    Names,
    Part,
    Plan,
    Question,
    Review,
    Step,
    StepKind,
    Task,
)
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.round_records import FINAL, RECHECK, ReviewNote, RoundLoop, RoundPolicy
from owlbear_delivery_next.change_flow import loop, round_flow
from owlbear_delivery_next.change_flow.moves import ask
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.runtimes.results import ACCEPTED, Gate
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import publish, review

from .test_question_shape import shaped

NOW = datetime(2026, 10, 17, 3, tzinfo=UTC)
DONE = Termination(confirmed=True)
K = StepKind
FINAL_STEP = (K.REVIEW, None, "final")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - git callers build fixture Git add/branch/commit/init argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def clone(tmp_path, monkeypatch) -> Path:
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "owlbear/c1")
    (work / "a.txt").write_text("a\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "base")
    git(work, "branch", "main")
    (work / "a.txt").write_text("built\n")
    git(work, "commit", "-qam", "t1")
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: work)
    return work


def stored(tmp_path: Path, *loops: RoundLoop) -> Store:
    """A Change whose one plan task is built and reviewed, at its final review."""
    c = Change(
        slug="c1",
        brief=Brief(version=1, criteria=[Criterion(id="AC-1", text="greets")]),
        plan=Plan(tasks=[Task(id="t1", title="one", scope=["a.txt"], done=True)]),
        names=Names(branch="owlbear/c1", target="main"),
        step=Step(kind=K.REVIEW, mode="final"),
        loops={lp.subject: lp for lp in loops},
    )
    store = Store(tmp_path / "store")
    store.write(Lock("c1"), c)
    return store


def step(store: Store, clone: Path) -> Change:
    c = store.read("c1")
    runner._step(store, Lock("c1"), c, c.step, clone)  # noqa: SLF001
    return store.read("c1")


def built(store: Store, clone: Path, monkeypatch, write: str, *reject: str) -> None:
    def kept(_store, _lock, _change, path, config):
        cfg = config(path)
        if write:  # an empty *write* is a builder that changes nothing
            (clone / "a.txt").write_text(write)
            git(clone, "commit", "-qam", f"build {write.strip()}")
        rejected = [{"finding": k, "reason": f"{k} is wrong"} for k in reject]
        payload = tools.BuildResult(summary="Built.", checks=[], rejected=rejected)
        return Run(cfg.session_id, "result", payload, head=git(clone, "rev-parse", "HEAD"), termination=DONE)

    monkeypatch.setattr(runner, "_kept", kept)
    step(store, clone)


def reviewed(
    store: Store, clone: Path, monkeypatch, found: range = range(0), *, note: str = "", **judged: bool
) -> sdk_adapter.Session:
    """One final round finding a.txt:<n>, each naming t1, for each n in *found*, and judging *judged*."""
    seen = []

    def kept(_store, _lock, _change, path, config):
        seen.append(cfg := config(path))
        findings = [
            {
                "place": f"a.txt:{n}",
                "problem": f"problem {n}",
                "fix": f"fix {n}",
                "tasks": ["t1"],
                "case": "AC-1: greets",
            }
            for n in found
        ]
        rechecked = [{"finding": k, "upheld": u, "reason": f"{k} judged"} for k, u in judged.items()]
        payload = tools.CaseReviewResult(
            verdict="fix" if found else "pass", findings=findings, rechecked=rechecked, notes=[note] if note else []
        )
        return Run(cfg.session_id, "result", payload, head=git(clone, "rev-parse", "HEAD"), termination=DONE)

    monkeypatch.setattr(runner, "_kept", kept)
    step(store, clone)
    return seen[0]


def answer(store: Store, option: str, text: str = "") -> Change:
    c = store.read("c1")
    q = loop.open_question(c)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, channel="status-view", question=q.id, option=option, text=text)], NOW)
    store.write(Lock("c1"), c)
    return c


def at(c: Change) -> tuple:
    return c.step.kind, c.step.task, c.step.mode


def test_final_rounds_name_tasks_and_the_next_final_round_judges_its_repairs_rejections(tmp_path, clone, monkeypatch):
    store = stored(tmp_path)
    cfg = reviewed(store, clone, monkeypatch, range(1, 6))
    assert (cfg.cap, cfg.plan_tasks, "## Plan tasks" in cfg.message, "- t1: one" in cfg.message) == (
        10,
        ("t1",),
        True,
        True,
    )
    c = store.read("c1")
    lp, fix = c.loops[FINAL], c.plan.tasks[-1]
    assert (lp.round, lp.found, lp.last, [f.tasks for f in lp.findings]) == (1, 5, False, [["t1"]] * 5)
    assert (fix.id, fix.fixes, fix.detail.splitlines()[0], at(c)) == (
        "t2",
        FINAL,
        "- F1: a.txt:1: problem 1 - fix: fix 1",
        (K.BUILD, "t2", None),
    )
    built(store, clone, monkeypatch, "c\n", "F2")
    c = store.read("c1")
    assert (c.plan.tasks[-1].done, c.loops[FINAL].batch, at(c)) == (True, ["t2"], FINAL_STEP)  # no task review
    cfg = reviewed(store, clone, monkeypatch, range(6, 8), F2=False)
    assert (cfg.rechecks, "a.txt:2: problem 2" in cfg.message, "a.txt:1: problem 1" in cfg.message) == (
        ("F2",),
        True,
        False,
    )
    c = store.read("c1")
    assert (c.loops[FINAL].round, c.loops[FINAL].last, c.loops[FINAL].findings[1].state, at(c)) == (
        2,
        True,
        "standing",
        (K.BUILD, "t3", None),
    )
    built(store, clone, monkeypatch, "d\n", "F7")
    assert at(store.read("c1")) == (K.REVIEW, None, RECHECK)
    cfg = reviewed(store, clone, monkeypatch, F7=False)
    assert (cfg.cap, cfg.plan_tasks, cfg.rechecks) == (0, (), ("F7",))
    c = store.read("c1")
    lp = c.loops[FINAL]
    assert (lp.round, lp.ended, lp.unreviewed, at(c)) == (2, "count", ["t3"], (K.PUBLISH, None, None))  # TD-330


def test_a_final_dispute_is_left_open_and_its_held_verdict_ends_the_loop(tmp_path, clone, monkeypatch):
    store = stored(tmp_path)
    c = store.read("c1")
    c.brief.approved_version = 1
    store.write(Lock(c.slug), c)
    reviewed(store, clone, monkeypatch, range(1, 6))
    built(store, clone, monkeypatch, "c\n", "F2")
    note = "The example is dense but shows how the options combine."
    reviewed(store, clone, monkeypatch, note=note, F2=True)
    c = store.read("c1")
    assert (c.questions, [t.id for t in c.plan.tasks], at(c)) == ([], ["t1", "t2"], (K.PUBLISH, None, None))
    assert c.loops[FINAL].findings[1].state == "left-open"
    assert [(e.loop, e.id, e.text, e.reason, e.judgement) for e in c.left] == [
        (FINAL, "F2", "a.txt:2: problem 2 - fix: fix 2", "F2 is wrong", "F2 judged")
    ]
    assert [(r.verdict, r.commit) for r in c.reviews if r.verdict == "pass"] == [
        ("pass", git(clone, "rev-parse", "HEAD"))
    ]
    assert c.outcome.reason == "each disputed finding is settled"
    assert c.review_notes == [ReviewNote(stage="review", text=note)]


@pytest.mark.parametrize(
    ("finding", "case", "error"),
    [
        ({"tasks": ["t1"]}, 'AC-1: "show\n  the name"', None),
        ({"no_task": "the shared config file belongs to no task"}, "check: test_shared_config", None),
        ({}, "t1: include the name", "findings[1]: name its plan tasks in `tasks`, or say in `no_task` why none fits"),
        ({"tasks": ["t9"]}, "t1: include the name", "findings[1].tasks: t9 is no plan task - use t1"),
        ({"tasks": ["t1"]}, None, "findings[0].case: Input should be a valid string"),
        ({"tasks": ["t1"]}, "t9: include the name", "findings[1].case: `t9` is no labelled source in your message"),
        ({"tasks": ["t1"]}, "t1: another name", "findings[1].case: `t1` does not contain that quote"),
        ({"tasks": ["t1"]}, "t1:  \n ", "findings[1].case: give `SOURCE ID: exact quote`"),
        ({"tasks": ["t1"]}, "the name is missing", "findings[1].case: give `SOURCE ID: exact quote`"),
    ],
)
def test_a_final_finding_names_its_plan_tasks_or_says_why_none_fits(tmp_path, finding, case, error):
    tree = tools.Worktree(head="b", base="a")
    cfg = sdk_adapter.Session(
        K.REVIEW, tmp_path, "s1", "m", resume=False, policy=Policy(tmp_path), observe=lambda: tree, checks=(),
        submit=tools.CASE_REVIEW, plan_tasks=("t1",), case_sources={"AC-1": "show the name", "t1": "include the name"},
    )  # fmt: skip
    g = Gate(cfg, Run("s1"), lambda **_e: None, lambda: None)
    found = [{"place": "a.txt:1", "problem": "p", "fix": "f", "case": case} | finding]
    text, ok = g.call(tools.CASE_REVIEW, {"verdict": "fix", "findings": found})
    assert (ok, text) == (True, ACCEPTED) if error is None else (not ok and error in text)


def test_a_final_loop_ended_unreviewed_publishes_on_its_completion_for_that_content_only(tmp_path, clone, monkeypatch):
    store = stored(tmp_path)
    reviewed(store, clone, monkeypatch, range(1, 3))
    built(store, clone, monkeypatch, "c\n")
    c = store.read("c1")
    head = git(clone, "rev-parse", "HEAD")
    assert (c.loops[FINAL].ended, c.loops[FINAL].completion.head, at(c)) == ("count", head, (K.PUBLISH, None, None))
    assert publish.reviewed(c, clone, head) is True
    git(clone, "commit", "-q", "--allow-empty", "-m", "same content")
    assert publish.reviewed(c, clone, git(clone, "rev-parse", "HEAD")) is True
    moved = c.model_copy(deep=True)
    moved.brief.criteria[0].version = 2
    assert publish.reviewed(moved, clone, head) is False  # a changed criterion voids it, as it voids a review
    (clone / "a.txt").write_text("new work\n")
    git(clone, "commit", "-qam", "new work")
    assert publish.reviewed(c, clone, git(clone, "rev-parse", "HEAD")) is False


def test_new_work_after_the_final_loop_ended_adds_one_focused_round(tmp_path, clone, monkeypatch):
    store = stored(tmp_path, RoundLoop(subject=FINAL, policy=RoundPolicy(max_rounds=1)))
    reviewed(store, clone, monkeypatch, range(1, 3))
    reviewed_head = store.read("c1").loops[FINAL].head
    built(store, clone, monkeypatch, "c\n", "F2")
    assert at(store.read("c1")) == (K.REVIEW, None, RECHECK)  # TD-330: the last round's rejection is judged now
    reviewed(store, clone, monkeypatch, F2=False)
    c = store.read("c1")
    assert (c.loops[FINAL].round, c.loops[FINAL].ended, c.loops[FINAL].head, at(c)) == (
        1, "count", reviewed_head, (K.PUBLISH, None, None)
    )  # fmt: skip
    c.plan.tasks.append(Task(id="t3", title="Fix the failing CI check", scope=["a.txt"], origin="ci"))
    c.step = Step(kind=K.BUILD, task="t3")  # CI failed after publishing
    store.write(Lock("c1"), c)
    built(store, clone, monkeypatch, "ci fix\n")
    assert at(store.read("c1")) == FINAL_STEP  # no review of its own
    cfg = reviewed(store, clone, monkeypatch)
    assert f"## New since the last round: `git diff {reviewed_head[:12]}..HEAD`" in cfg.message  # the repair too
    assert (round_flow.FOCUS in cfg.message, cfg.rechecks) == (True, ())
    c = store.read("c1")
    lp = c.loops[FINAL]
    assert (lp.round, lp.extra, lp.ended, lp.reentry, lp.completion, lp.findings[1].state, at(c)) == (
        2,
        1,
        "clean",
        False,
        None,
        "standing",
        (K.PUBLISH, None, None),
    )


def test_a_reopened_final_review_does_not_use_its_unused_rounds(tmp_path, clone, monkeypatch):
    store = stored(tmp_path, RoundLoop(subject=FINAL, policy=RoundPolicy(max_rounds=4)))
    reviewed(store, clone, monkeypatch)
    c = store.read("c1")
    assert (c.loops[FINAL].round, c.loops[FINAL].ended) == (1, "clean")
    c.plan.tasks.append(Task(id="t2", title="Address PR feedback", scope=["a.txt"], origin="pr-feedback"))
    c.step = Step(kind=K.BUILD, task="t2")
    store.write(Lock("c1"), c)
    built(store, clone, monkeypatch, "follow-up\n")
    reviewed(store, clone, monkeypatch, range(1, 6))  # enough findings to continue an ordinary round
    built(store, clone, monkeypatch, "repair\n")
    c = store.read("c1")
    lp = c.loops[FINAL]
    assert (lp.round, lp.policy.max_rounds, lp.ended, at(c)) == (2, 4, "max", (K.PUBLISH, None, None))


@pytest.mark.parametrize(
    ("answered", "then"),
    [
        ((range(0), "review", ""), (K.PUBLISH, None, None)),  # where the last final review passed
        ((range(1, 3), "thread", ""), (K.PUBLISH, None, None)),  # where the last round's repair ended the loop
        ((range(0), "comment", ""), FINAL_STEP),  # an answer to a PR comment keeps its round
        ((range(0), "thread", "answer\n"), FINAL_STEP),  # TD-215: new work adds a round
    ],
)
def test_an_answer_to_a_pr_review_that_leaves_the_reviewed_branch_as_it_is_adds_no_final_round(
    tmp_path, clone, monkeypatch, answered, then
):
    found, kind, write = answered
    store = stored(tmp_path, RoundLoop(subject=FINAL, policy=RoundPolicy(max_rounds=1)))
    reviewed(store, clone, monkeypatch, found)
    if found:
        built(store, clone, monkeypatch, "repair\n")
    c = store.read("c1")
    assert (bool(c.loops[FINAL].ended), at(c)) == (True, (K.PUBLISH, None, None))
    item = ItemRef(id="i1", kind=kind, version="v1", task="t9")
    c.plan.tasks.append(Task(id="t9", title="Respond", scope=["a.txt"], origin="pr-feedback", item=item))
    c.step = Step(kind=K.BUILD, task="t9")
    store.write(Lock("c1"), c)
    built(store, clone, monkeypatch, write)
    c = store.read("c1")
    assert (c.plan.tasks[-1].done, at(c)) == (True, then)


def test_the_owner_is_asked_after_the_last_final_round_and_may_accept_it_as_done(tmp_path, clone, monkeypatch):
    store = stored(tmp_path, RoundLoop(subject=FINAL, policy=RoundPolicy(max_rounds=1)))
    reviewed(store, clone, monkeypatch, range(1, 9))
    built(store, clone, monkeypatch, "c\n", "F8")
    assert at(store.read("c1")) == (K.REVIEW, None, RECHECK)  # TD-330: its rejection is judged before the owner
    reviewed(store, clone, monkeypatch, F8=False)
    q = loop.open_question(store.read("c1"))
    assert [o.id for o in q.options] == ["rebuild", "accept", "another", "replan", "clean"]
    assert q.text.startswith("Reported fixed or rejected by the builder, and not reviewed again: problem 1; ")
    assert "Final review round 1 found 8 new findings, and it was the last allowed round. Rebuild undoes" in q.text
    assert "\n\nDetails: F1 fixed" in q.text
    shaped(q, "F1: problem 1; ", "found 8 new findings in round 1", "F1 fixed: a.txt:1 - fix: fix 1", "(F8 is wrong)")
    assert "problem 1" not in q.details  # the part names it; the details keep only its evidence
    assert "Untick every task to pick it" in next(o.effect for o in q.options if o.id == "accept")
    c = answer(store, "another")
    assert (c.loops[FINAL].extra, c.loops[FINAL].completion, at(c)) == (1, None, FINAL_STEP)
    reviewed(store, clone, monkeypatch, range(9, 17))
    built(store, clone, monkeypatch, "d\n")
    assert "Final review round 2" in loop.open_question(store.read("c1")).text
    c = answer(store, "accept")
    head = git(clone, "rev-parse", "HEAD")
    assert (c.loops[FINAL].ended, c.loops[FINAL].unreviewed, at(c)) == ("accepted", ["t3"], (K.PUBLISH, None, None))
    assert publish.reviewed(c, clone, head) is True


def test_a_change_with_an_earlier_final_review_starts_the_final_loop(tmp_path, clone):
    c = Change(slug="c1", brief=Brief(version=1), step=Step(kind=K.REVIEW, mode="final"))
    c.reviews = [Review(commit="a" * 40, tree="reviewed-tree", inputs=Inputs(), verdict="fix", brief=c.brief.version)]
    review.started(c, None, clone, Store(tmp_path / "s").settings())
    assert c.loops[FINAL].subject == FINAL


def test_a_repair_of_no_task_goes_to_the_next_final_round_and_is_no_final_loop_repair():
    visual = Task(id="t2", title="Fix: the visual check of home", origin="review")
    c = Change(slug="c1", brief=Brief(version=1), plan=Plan(tasks=[Task(id="t1", title="one", done=True), visual]))
    c.loops[FINAL] = RoundLoop(subject=FINAL, policy=RoundPolicy(), last=True)
    c.step = Step(kind=K.BUILD, task="t2")
    round_flow.built(c, loop.StepResult(exit=Exit.DONE, head="b" * 40), NOW)
    assert (at(c), visual.done, c.loops[FINAL].batch, c.loops[FINAL].completion) == (FINAL_STEP, True, [], None)


@dataclass
class Host:
    maintenance = None
    runs: bool = False
    wake = type("W", (), {"set": lambda _self: None})()
    record = None

    def activity(self, _slug):
        return Activity(host_up=True, runner_alive=self.runs)


def test_the_restart_runs_only_at_or_after_the_final_review_and_starts_a_new_attempt(tmp_path):
    lp = RoundLoop(subject=FINAL, policy=RoundPolicy(), round=2, ended="count", batch=["t2"])
    c = Change(
        slug="c1",
        brief=Brief(version=1),
        plan=Plan(tasks=[Task(id="t1", title="one", done=True), Task(id="t2", title="fix", fixes=FINAL)]),
        step=Step(kind=K.MERGE),
        loops={FINAL: lp},
    )
    ask(
        c,
        Question(
            step=K.MERGE, text="merge?", headline="merge?", parts=[Part(label="Head", text="abc")], cause=loop.CONSENT
        ),
        NOW,
    )
    store = Store(tmp_path / "store")
    store.write(Lock("c1"), c)
    host = Host(runs=True)
    client = TestClient(
        api.create_app(store, "t", host), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert client.get("/api/next/changes/c1").json()["restartable"] is True
    assert client.post("/api/next/changes/c1/restart-review").status_code == 409  # a step is running
    host.runs = False
    assert client.post("/api/next/changes/c1/restart-review").json() == {"accepted": "restart-review"}
    after = loop.fold(c, [RestartItem(at=NOW)], NOW)
    new = after.loops[FINAL]
    assert (new.attempt, new.round, [(h.attempt, h.round, h.ended) for h in new.history]) == (2, 0, [(1, 2, "count")])
    q = after.questions[0]
    assert (q.answer.option, q.effect_observed_at, after.outcome, after.plan.tasks[1].done, at(after)) == (
        round_flow.RESTARTED,
        NOW,
        None,
        True,
        FINAL_STEP,
    )
    late = loop.fold(c, [RestartItem(at=NOW), ConsentItem(at=NOW, head="b" * 40)], NOW)
    assert (late.consent, at(late)) == (None, FINAL_STEP)  # a consent from the old dialog revives nothing
    assert loop.fold(c, [ConsentItem(at=NOW, head="b" * 40)], NOW).consent.head == "b" * 40  # while it waits
    c.consent = MergeConsent(head="a" * 40, at=NOW)  # an earlier head's consent while the new head waits for one
    assert round_flow.restartable(c) == ""
    c.outcome = None  # consented: the merge runs
    assert round_flow.restartable(c) == "a merge is under way"
    assert loop.fold(c, [RestartItem(at=NOW)], NOW).loops[FINAL].attempt == 1  # refused again under the lock
    c.step = Step(kind=K.FOLLOW)  # an earlier head's consent, while the pull request is followed
    assert loop.fold(c, [RestartItem(at=NOW)], NOW).consent is None
    c.consent, c.step = None, Step(kind=K.BUILD, task="t1")
    store.write(Lock("c1"), c)
    assert client.get("/api/next/changes/c1").json()["restartable"] is False
    assert client.post("/api/next/changes/c1/restart-review").status_code == 409
