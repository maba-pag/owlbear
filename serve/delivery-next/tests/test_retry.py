import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from owlbear_delivery_next.change_contracts import failures
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    Change,
    Criterion,
    ErrorKind,
    Exit,
    Plan,
    Score,
    Step,
    StepKind,
    Task,
    Waiting,
)
from owlbear_delivery_next.change_contracts.spend import Spend
from owlbear_delivery_next.change_flow import asking, budgets, loop
from owlbear_delivery_next.change_flow.budgets import EPISODE_ASK, PAUSE, PAUSE_CAP
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.change_flow.status import Activity, card, status
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.remote_git import RemoteGitTimeout
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.runtimes import session_result
from owlbear_delivery_next.workflow_steps import engine

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
K = StepKind
HTTP_503 = "HTTP 503 Service Unavailable"


def change(**fields) -> Change:
    return Change(
        slug="c1",
        brief=Brief(version=1, approved_version=1, criteria=[Criterion(id="AC-1", text="works")]),
        plan=Plan(tasks=[Task(id="t1", title="one", scope=["a"])]),
        step=Step(kind=K.BUILD, task="t1", started_at=NOW),
        **fields,
    )


def retry(kind: ErrorKind, reason: str, **fields) -> StepResult:
    return StepResult(exit=Exit.RETRY, cause=failures.cause_key(kind, K.BUILD, "sdk"), reason=reason, **fields)


def failing(n: int, reason: str = "test_a failed") -> StepResult:
    cause = failures.cause_key(ErrorKind.CHECKS, K.BUILD, "uv run pytest")
    return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, score=Score(failing=n, findings=["test_a"]))


def test_network_episodes_wait_reset_on_a_new_failure_and_stop_after_a_day():
    c, at, pauses = change(), NOW, []
    for _ in range(10):
        c = loop.apply(c, retry(ErrorKind.NETWORK, HTTP_503), at)
        assert (c.outcome.exit, c.outcome.waiting, c.step.kind) == (Exit.PENDING, Waiting.NETWORK, K.BUILD)
        pauses.append(c.outcome.wake_at - at)
        at = c.outcome.wake_at
    assert pauses == sorted(pauses)
    assert (pauses[0], pauses[-1]) == (PAUSE, PAUSE_CAP)
    assert all(b.count == 0 for b in c.budgets.causes.values())
    assert budgets.episode(c).attempts == 10
    changed = NOW + EPISODE_ASK
    c = loop.apply(c, retry(ErrorKind.NETWORK, "connection reset by peer"), changed)
    assert c.outcome.exit == Exit.PENDING
    assert (budgets.episode(c).since, budgets.episode(c).attempts) == (changed, 1)
    early = card(c, Activity(host_up=True), [], changed + timedelta(minutes=1))
    late = card(c, Activity(host_up=True), [], changed + timedelta(hours=2))
    assert "network failing for" in early["now"]
    assert "attempt 1" in early["now"]
    assert (early["quiet"], late["quiet"]) == (False, True)
    restarted = changed + timedelta(minutes=1)
    c = loop.apply(c, retry(ErrorKind.NETWORK, HTTP_503), restarted)
    day = restarted + EPISODE_ASK
    c = loop.apply(c, retry(ErrorKind.NETWORK, "HTTP 504 Service Unavailable"), day)
    assert (c.outcome.exit, c.questions) == (Exit.STOP, [])
    assert "Service Unavailable" in c.stop.reason


def test_the_same_delivery_defect_twice_stops_with_the_whole_error(whole_error):
    """#971: a whole error, with its command's output and its notes, counts as the same failure each time; its
    numbers, commit ids and temporary paths never split its signature."""
    c, signatures = change(), set()
    for n in range(1, 3):
        error = subprocess.CalledProcessError(n, ["git", "push"], f"pushed {n:040x}\n", f"{whole_error}\n")
        error.add_note(f"seen in /tmp/run-{n}/x after {n * 7} s")
        said = failure(error)
        c = loop.apply(c, retry(ErrorKind.TOOLING, said), NOW)
        budget = c.budgets.causes[failures.cause_key(ErrorKind.TOOLING, K.BUILD, "sdk")]
        signatures.add(budget.signature)
        assert (budget.count, c.outcome.exit) == (n, Exit.STOP if n == 2 else Exit.RETRY)
    assert len(signatures) == 1
    assert (c.questions, c.repairs.current, c.stop.action) == (
        [],
        None,
        asking.RERUN,
    )
    assert said in c.stop.reason


def test_a_day_of_remote_git_timeouts_that_printed_different_words_stops_with_the_last_whole_error():
    """#971: a timed-out fetch notes what it printed before its bound, different each time; the episode signs the
    error without it, so a day of the same timeout stops with the last error kept whole."""
    c, signatures, reasons = change(), set(), []
    for at, printed in ((NOW, b"remote: Enumerating objects"), (NOW + EPISODE_ASK, b"remote: Compressing objects")):
        error = RemoteGitTimeout("remote Git read exceeded 30 s")  # as remote_git raises it
        error.add_note(failure(subprocess.TimeoutExpired(["git", "fetch", "origin"], 30, b"Fetching origin", printed)))
        result = engine.failed(c, error, at)
        reasons.append(result.reason)
        c = loop.apply(c, result, at)
        signatures.add(c.budgets.causes["network:build:git"].signature)
    budget = c.budgets.causes["network:build:git"]
    assert (len(signatures), budget.since, budget.attempts, c.outcome.exit) == (1, NOW, 2, Exit.STOP)
    assert reasons[1] == (
        "RemoteGitTimeout: remote Git read exceeded 30 s\n"
        "TimeoutExpired: Command '['git', 'fetch', 'origin']' timed out after 30 seconds\n"
        "stderr:\nremote: Compressing objects\nstdout:\nFetching origin"
    )
    assert c.questions == []
    assert (c.outcome.cause, c.outcome.exit) == ("network:build:git", Exit.STOP)
    assert f"network keeps failing for build since 2026-10-10 12:00; last error: {reasons[1]}" in c.stop.reason


WRONG = "wrong model: a turn ran on gpt-6-sol, the step needs gpt-6-luna"


def wrong_model(kind: StepKind, at: datetime) -> StepResult:
    run = session_result.Run("s", detail=WRONG, model_check="mismatch", termination=Termination(confirmed=True))
    return session_result.to_result(run, kind, at)


def test_a_wrong_model_reruns_once_after_its_wait_and_a_second_in_a_row_stops():
    c = loop.apply(change(), wrong_model(K.BUILD, NOW), NOW)
    wake = NOW + session_result.WRONG_MODEL_WAIT
    assert (c.outcome.exit, c.outcome.wake_at, c.step.attempt, c.questions) == (Exit.RETRY, wake, 2, [])
    assert loop.next_step(c, wake - timedelta(seconds=1)) is None
    assert loop.next_step(c, wake) == c.step
    line = status(c, Activity(host_up=True), NOW + timedelta(minutes=1)).line
    assert line.endswith(f"retrying: tooling:build:wrong-model (1 of 2) at 12:05 · {c.outcome.reason}")
    c = loop.apply(c, wrong_model(K.BUILD, wake), wake)
    assert (c.outcome.exit, c.questions, c.outcome.cause) == (Exit.STOP, [], "tooling:build:wrong-model")
    assert f"The step ran on the wrong model again after one rerun: {WRONG}" in c.stop.reason


def test_a_step_between_two_wrong_models_starts_a_new_streak():
    c = loop.apply(change(), wrong_model(K.BUILD, NOW), NOW)
    c = loop.apply(c, StepResult(exit=Exit.DONE, reason="built"), NOW)
    c = loop.apply(c, StepResult(exit=Exit.RETRY, reason="a: missing test - fix: add it"), NOW)
    assert c.step.kind == K.BUILD
    c = loop.apply(c, wrong_model(K.BUILD, NOW), NOW)
    assert (c.outcome.exit, c.questions) == (Exit.RETRY, [])


def test_identical_check_failures_stop_after_one_retry():
    c = loop.apply(change(), failing(2), NOW)
    assert (c.outcome.exit, c.step.kind) == (Exit.RETRY, K.BUILD)
    c = loop.apply(c, failing(2), NOW)
    assert (c.outcome.exit, c.step.kind, c.stop.action) == (Exit.STOP, K.BUILD, asking.RERUN)
    assert "test_a failed" in c.stop.reason


def scored(findings: list[str], satisfied: int = 0, reason: str = "test_a failed") -> StepResult:
    cause = failures.cause_key(ErrorKind.CHECKS, K.BUILD, "uv run pytest")
    score = Score(failing=len(findings), satisfied=satisfied, findings=findings)
    return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, score=score)


@pytest.mark.parametrize(
    ("before", "after", "satisfied", "expected"),
    [
        (["test_a", "test_b"], ["test_a"], 0, (Exit.RETRY, K.BUILD, 1)),
        (["test_a", "test_b"], ["test_a", "test_c"], 0, (Exit.STOP, K.BUILD, 2)),
        (["test_a"], ["test_a"], 1, (Exit.RETRY, K.BUILD, 1)),
    ],
    ids=["strict-subset", "swapped-failure", "more-criteria"],
)
def test_only_fewer_failures_or_more_satisfied_criteria_reset_the_count(before, after, satisfied, expected):
    c = loop.apply(change(), scored(before), NOW)
    c = loop.apply(c, scored(after, satisfied=satisfied), NOW)
    assert (c.outcome.exit, c.step.kind, c.budgets.causes[c.outcome.cause].count) == expected


def test_different_failure_signatures_are_counted_separately():
    c = loop.apply(change(), scored(["test_a"], reason="test_a failed"), NOW)
    c = loop.apply(c, scored(["test_a"], reason="lint: unused import"), NOW)
    budget = c.budgets.causes[c.outcome.cause]
    assert (c.outcome.exit, sorted(budget.counts.values())) == (Exit.RETRY, [1, 1])


def test_capacity_waits_for_its_reset_and_quota_never_asks_even_beyond_a_day():
    c = change(spend=Spend(credits=12.5))
    c = loop.apply(c, retry(ErrorKind.CAPACITY, "quota exceeded", wake_at=NOW + timedelta(hours=3)), NOW)
    assert (c.outcome.exit, c.outcome.wake_at) == (Exit.PENDING, NOW + timedelta(hours=3))
    line = status(c, Activity(host_up=True), NOW + timedelta(minutes=5)).line
    assert "12.50 credits used" in line
    assert "next try at 15:00" in line
    assert "raise" not in line.lower()
    cause = failures.cause_key(ErrorKind.CAPACITY, K.BUILD, failures.QUOTA)
    start = at = c.outcome.wake_at
    while at < start + EPISODE_ASK + timedelta(hours=6):
        c = loop.apply(c, StepResult(exit=Exit.RETRY, cause=cause, reason="quota exhausted"), at)
        assert c.outcome.exit == Exit.PENDING
        at = c.outcome.wake_at
    assert "waiting for Copilot quota to reset" in status(c, Activity(host_up=True), at).line


def test_a_new_commit_or_error_text_with_the_same_failing_check_is_not_progress():
    c = change()
    for sha in ("1a2b3c4d", "5e6f7a8b"):
        c = loop.apply(c, failing(2, f"test_a failed at {sha}"), NOW)
    assert (c.outcome.exit, c.step.kind) == (Exit.STOP, K.BUILD)


def test_the_card_shows_the_latest_tool_call_only_when_newer_than_the_last_event():
    c, event = change(), {"event": "step", "at": (NOW + timedelta(seconds=10)).isoformat()}
    tool = {"tool": "bash", "summary": "ran uv run pytest", "at": (NOW + timedelta(seconds=20)).isoformat()}
    stale = tool | {"at": (NOW + timedelta(seconds=5)).isoformat()}
    assert "ran uv run pytest" in card(c, Activity(host_up=True), [event], NOW + timedelta(minutes=1), tool)["now"]
    assert "ran uv run pytest" not in card(c, Activity(host_up=True), [event], NOW + timedelta(minutes=1), stale)["now"]
