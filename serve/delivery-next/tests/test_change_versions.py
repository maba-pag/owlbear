"""The brief's and the plan's versions on the Change page: which challenge read which version, and what it found."""

from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts.brief_review import Answer, BriefFinding, BriefRead
from owlbear_delivery_next.change_contracts.models import Brief, Change, Plan, Step, StepKind, Task
from owlbear_delivery_next.change_contracts.round_records import (
    PLAN,
    RoundLoop,
    RoundPolicy,
    Verdict,
)
from owlbear_delivery_next.change_flow import brief_rounds, plan_rounds, shaping_capture, versions
from owlbear_delivery_next.state_store.store import Lock, Store


def briefed(version: int, *verdicts: Verdict, findings=(), step: Step | None = None, ended=True) -> Change:
    read = BriefRead(policy=RoundPolicy(), findings=list(findings), verdicts=list(verdicts))
    return Change(
        slug="c1",
        brief=Brief(version=version, challenged=version if ended else None),
        step=step or Step(kind=StepKind.SHAPE),
        brief_read=read,
    )


def found(raised: int, state: str = "settled") -> BriefFinding:
    return BriefFinding(
        id="F1",
        place="AC-1",
        problem="The output is not named",
        ordinary_case="Ada checks it",
        reader="need",
        raised=raised,
        state=state,
        owner=state == "escalated",
    )


def shown(listed: dict) -> list[tuple[int, str, list[str], list[str]]]:
    return [(v["n"], v["state"], v["challenges"], v["actions"]) for v in listed["versions"]]


def test_c1_lists_v2_and_v3_challenged_and_v4_not(c1):
    _store, app = c1
    http = TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer tok"})
    d = http.get("/api/next/changes/c1-fixture").json()

    assert shown(d["brief"]["versions"]) == [
        (1, "unreviewed", [], []),
        (2, "findings", ["Brief challenge, round 1: read brief v2"], []),
        (3, "findings", ["Brief challenge, round 2: read brief v3"], []),
        (4, "unreviewed", [], ["approve"]),
    ]
    assert d["brief"]["approve_off"] == shaping_capture.CAPTURING
    assert [v["word"] for v in d["brief"]["versions"]["versions"]][1:] == ["findings", "findings", "not challenged"]
    assert d["plan_versions"] == {"versions": []}


def test_a_clean_verdict_is_green():
    answered = found(1, "handed_on")
    answered.kind = "proof"
    answered.answer = Answer(finding="F1", disposition="no_change", reason="The test checks the output")
    repeated = found(2, "handed_on")
    repeated.id, repeated.kind, repeated.repeats = "F2", "proof", "F1"
    c = briefed(2, Verdict(round=1, version=1), Verdict(round=2, version=2), findings=[answered, repeated])

    assert shown(versions.brief(c)) == [
        (1, "findings", ["Brief challenge, round 1: read brief v1"], []),
        (2, "clean", ["Brief challenge, round 2: read brief v2"], ["approve"]),
    ]


def test_an_upheld_rejection_waits_for_you():
    """The dispute of test_brief_rounds: the last round's rejection, not accepted, waits on the owner."""
    checked = Verdict(round=2, version=2, upheld=1)
    c = briefed(2, Verdict(round=1, version=1), checked, findings=[found(1, "escalated")], ended=False)

    assert shown(versions.brief(c)) == [
        (1, "findings", ["Brief challenge, round 1: read brief v1"], []),
        (2, "waits", ["Brief challenge, round 2: read brief v2"], ["approve"]),
    ]
    assert versions.brief(c)["versions"][1]["word"] == "waits for you"
    assert (
        brief_rounds.approvable(c) == "Your choice is needed for F1. The shaper will ask you in the shaping chat."
    )  # Approve shows, off


def test_a_running_challenge_is_blue():
    running = Step(kind=StepKind.SHAPE, mode="challenge")
    c = briefed(2, Verdict(round=1, version=1), findings=[found(1)], step=running, ended=False)
    c.brief.requested = 2

    assert shown(versions.brief(c)) == [
        (1, "findings", ["Brief challenge, round 1: read brief v1"], []),
        (2, "running", [], ["approve"]),
    ]


def test_an_old_rejection_upheld_later_keeps_its_version_orange(tmp_path):
    """Round 2 raised nothing new but did not accept round 1's rejection; the owner then resolved it."""
    c = briefed(2, Verdict(round=1, version=1), Verdict(round=2, version=2, upheld=1), findings=[found(1)])
    store = Store(tmp_path)
    store.write(Lock(c.slug), c)

    assert shown(versions.brief(store.read(c.slug))) == [
        (1, "findings", ["Brief challenge, round 1: read brief v1"], []),
        (2, "findings", ["Brief challenge, round 2: read brief v2"], ["approve"]),
    ]


def test_plan_versions_ignore_task_history():
    """A replaced task loop in the history is no plan challenge."""
    task_loop = RoundLoop(subject="t1", policy=RoundPolicy(), round=2)
    lp = RoundLoop(
        subject=PLAN, policy=RoundPolicy(), round=3, verdicts=[Verdict(round=3, version=3)], history=[task_loop]
    )
    c = Change(slug="c1", plan=Plan(version=3, tasks=[Task(id="t1", title="part 1", scope=["src"])]))
    c.loops[PLAN] = lp

    listed = versions.plan(c)

    assert shown(listed) == [(1, "unreviewed", [], []), (2, "unreviewed", [], []), (3, "clean", ["Challenge 3"], [])]


def test_the_first_plan_challenge_runs_before_its_loop_exists():
    c = Change(
        slug="c1",
        plan=Plan(version=1, tasks=[Task(id="t1", title="part 1", scope=["src"])]),
        step=Step(kind=StepKind.PLAN, mode=plan_rounds.CHALLENGE),
    )

    assert shown(versions.plan(c)) == [(1, "running", [], [])]
