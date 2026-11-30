"""Run the pre-approval brief readers and keep accepted results until the read is complete."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import brief_review, tools
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_flow import brief_rounds, challenge_reviewers, loop, worktree
from owlbear_delivery_next.local_system.git_files import git_common_dir
from owlbear_delivery_next.runtimes import challenge_input, sdk_adapter, session_result, step_decisions
from owlbear_delivery_next.workflow_steps import decisions_gate, sessions

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Lock, Store

LABEL = "brief-challenge"


def due(c: Change) -> bool:
    """Whether SHAPE has a requested brief read to run."""
    return brief_rounds.shaped(c) and c.step.mode == brief_rounds.CHALLENGE and brief_rounds.pending(c) is not None


def run(store: Store, lock: Lock, change: Change, repo: Path) -> None:
    """Read the bound brief in its target worktree with the complete decision context."""
    now = datetime.now(UTC)
    lines = decisions_gate.shaping(store, change, now)
    if isinstance(lines, loop.StepResult):
        store.write(lock, loop.apply(change, lines, now))
        return
    path = worktree.ensure(repo, git_common_dir(repo), change.slug, change.names.branch, change.names.target)
    change.names.worktree, change.step.started_at = str(path), now
    store.write(lock, change)
    with step_decisions.using(step_decisions.own(lines, change.decisions)):
        _challenge(store, lock, change, path)


def _challenge(store: Store, lock: Lock, change: Change, path: Path) -> None:
    read, active = change.brief_read, brief_rounds.pending(change)
    if read is None or active is None:
        msg = "brief reader has no bound request"
        raise ValueError(msg)
    readers = brief_review.READERS if read.snapshot is None else ("route",)
    remaining = [name for name in readers if name not in active.readers]
    journal = sdk_adapter.Journal(lambda e: store.log(lock, change.slug, e))
    made = _sessions(change, remaining, journal, sessions.memory(store))
    try:
        ran = sessions.judges(store, lock, change, path, made) if remaining else []
    except sessions.UsageUnreadError as exc:
        for name, run in zip(remaining, exc.runs, strict=True):
            verdict = session_result.to_result(run, StepKind.REVIEW, datetime.now(UTC), change.step.kind)
            _kept(change, active, name, verdict, run)
        store.write(lock, change)
        sessions.count_unread(store, lock, change, [r for r in exc.runs if r is not exc.run], LABEL)
        raise
    failed = []
    for name, (verdict, done) in zip(remaining, ran, strict=True):
        if not sessions.unread(done) and (why := _kept(change, active, name, verdict, done)) is not None:
            failed.append((challenge_reviewers.failed(why, name), done))
    store.write(lock, change)
    sessions.count_unread(store, lock, change, [done for _, done in ran], LABEL)
    now = datetime.now(UTC)
    if failed:
        store.write(lock, loop.apply(change, sessions.first_failure(failed), now))
    else:
        brief_rounds.complete(change, active, now)
        store.write(lock, change)


def _kept(
    c: Change,
    active: brief_review.Request,
    name: brief_review.Reader,
    verdict: loop.StepResult,
    run: session_result.Run,
) -> loop.StepResult | None:
    if sessions.unread(run):
        return verdict
    if verdict.exit == Exit.DONE and isinstance(run.payload, brief_review.BriefReadResult):
        if not (errors := brief_rounds.expected(c).errors(run.payload)):
            active.readers[name] = run.payload
            return None
        return _incomplete("; ".join(errors))
    if verdict.exit == Exit.DONE:
        return _incomplete("the reader ended without an accepted brief result")
    return verdict.model_copy(update={"exit": Exit.RETRY}) if verdict.exit == Exit.BACK else verdict


def _incomplete(reason: str) -> loop.StepResult:
    return loop.StepResult(
        exit=Exit.RETRY, cause=cause_key(ErrorKind.RESULT, StepKind.SHAPE, "brief-read"), reason=reason
    )


def _sessions(
    change: Change,
    readers: list[brief_review.Reader],
    journal: sdk_adapter.Journal,
    memory: Path | None,
) -> Callable[[Path], list[tuple[str, sdk_adapter.Session]]]:
    expectation = brief_rounds.expected(change)

    def made(at: Path) -> list[tuple[str, sdk_adapter.Session]]:
        return [
            (
                LABEL,
                sdk_adapter.Session(
                    kind=StepKind.REVIEW,
                    worktree=at,
                    session_id="",
                    message=challenge_input.brief_challenge(change, at, reviewer=name),
                    resume=False,
                    policy=Policy(at, write=False),
                    observe=lambda: worktree.observe(at, change.names.target),
                    checks=(),
                    submit=tools.BRIEF_REVIEW,
                    brief_expectation=expectation,
                    journal=journal,
                    memory=memory,
                ),
            )
            for name in readers
        ]

    return made
