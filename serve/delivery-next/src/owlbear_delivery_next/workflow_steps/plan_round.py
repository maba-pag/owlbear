"""Run the plan challenge and its rejection recheck, or stop for one more round.

The planner's accepted plan is recorded with its revision's marks before its challenge starts, so a restart or a failed
challenge challenges the same plan again instead of planning again.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, Plan, StepKind, Stop
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_contracts.round_records import PLAN, RECHECK, ReviewNote
from owlbear_delivery_next.change_flow import amending, challenge_reviewers, loop, plan_rounds, worktree
from owlbear_delivery_next.change_flow.moves import carry_integrations
from owlbear_delivery_next.local_system.git_files import git_common_dir
from owlbear_delivery_next.runtimes import amendments, challenge_input, sdk_adapter, session_result
from owlbear_delivery_next.settings import rounds
from owlbear_delivery_next.settings.profile import vouched
from owlbear_delivery_next.state_store.store import StoreError
from owlbear_delivery_next.workflow_steps import engine, held_writes, overlap, pending_child, sessions

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Lock, Store

type Result = loop.StepResult
LABEL = "plan-challenge"


def planned(  # noqa: PLR0913, PLR0917 - the planner's session, its result and what its challenge reads
    store: Store | held_writes.Deferred,
    lock: Lock,
    change: Change,
    path: Path,
    payload: object,
    result: Result,
    profile: Profile,
    others: Mapping[str, Sequence[str]],
    events: list[dict[str, object]],
) -> Result:
    """The planner's accepted plan: recorded with its revision's marks, then challenged, unless the loop ends.

    After a one-task return, a plan with marks is compared with the return's earlier plan: if it holds, Delivery keeps
    the finished tasks and composes the plan; if not, the return is planned whole and the planner plans again. An
    unmarked plan is a whole new plan. A plan with no task is never one.
    """
    if result.exit != Exit.DONE or result.plan is None:
        return result
    back, version = plan_rounds.targeted(change), (change.plan.version if change.plan else 0) + 1
    if back is not None and isinstance(payload, tools.PlanResult) and plan_rounds.marked(payload):
        made = plan_rounds.composed(back, payload)
        if isinstance(made, str):
            plan_rounds.whole(change)
            return _refused(f"its marks do not hold against the earlier plan: {made}")
        tasks, back.changed, back.removed = made
        result.plan = Plan(version=version, tasks=tasks)
        plan_rounds.carried(change, result.plan)
    else:
        if back is not None:
            plan_rounds.whole(change)  # unmarked: a complete new plan from the brief, challenged whole
        if not result.plan.tasks:
            return _refused("it names no task")
        result.plan = carry_integrations(change, result.plan).model_copy(update={"version": version})
    change.plan = result.plan
    overlap.record(change, result, others, path)  # the plan kept now, whatever its challenge ends with
    rejected = {r.finding: r.reason for r in payload.rejected} if isinstance(payload, tools.PlanResult) else {}
    then = plan_rounds.revised(change, rejected)
    if then in {"challenge", "recheck"}:
        change.step.mode = RECHECK if then == "recheck" else plan_rounds.CHALLENGE
        store = held_writes.checkpoint(store, lock, change)  # a restart challenges this plan instead of planning again
        return challenge(store, lock, change, path, profile, others, events)
    if then == "ask":
        return _last(change)
    return result  # accepted unreviewed after the last round


def _refused(why: str) -> Result:
    """The planner's result is no plan: the plan stays, and the next planner session submits a complete one."""
    reason = (
        f"Delivery did not take the submitted plan: {why}. The plan stands as it was. Submit a complete plan from the "
        "brief, every task, without `keeps`, `changes` or `removed`."
    )
    return loop.StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.RESULT, StepKind.PLAN), reason=reason)


def _last(change: Change) -> Result:
    """The last allowed round left many findings: a stop with all of them, never a question (#1062).

    The stop's action is one more round on the revised plan (#1399).
    """
    cause, detail = plan_rounds.last(change.loops[PLAN])
    reason = f"{plan_rounds.LAST_STOP}.\n\nDetails: {detail}"
    stop = Stop(
        kind=ErrorKind.REVIEW,
        reason=reason,
        explanation=f"{plan_rounds.LAST_STOP}.",
        evidence=detail,
        action=plan_rounds.ANOTHER,
        resume=plan_rounds.ANOTHER_RESUME,
        at=datetime.now(UTC),
    )
    return loop.StepResult(exit=Exit.STOP, cause=cause, reason=reason, stop=stop)


def challenge(  # noqa: PLR0913, PLR0917 - the plan's session context
    store: Store,
    lock: Lock,
    change: Change,
    path: Path,
    profile: Profile,
    others: Mapping[str, Sequence[str]],
    events: list[dict[str, object]],
) -> Result:
    """One round on the Change's plan; a failed session counts none and its retry challenges the same plan.

    The challenge's step event joins *events*; its caller logs it once the Change it settles is written.
    """
    lp = plan_rounds.loop(change, rounds.pinned(change, PLAN, store.settings(), "planner"))
    keys, cap = tuple(f.id for f in plan_rounds.pending(lp)), 0 if change.step.mode == RECHECK else None
    plan = change.plan
    multiple = challenge_reviewers.first(lp, change.step.mode)
    if not multiple:
        lp.reviewers.clear()

    def made(at: Path, reviewer: str = "") -> sdk_adapter.Session:
        message, sources = challenge_input.plan_challenge(change, profile, at, others, reviewer=reviewer)
        return sdk_adapter.Session(
            kind=StepKind.REVIEW,
            worktree=at,
            session_id="",
            message=message,
            resume=False,
            policy=Policy(at, write=False),
            observe=lambda: worktree.observe(at, change.names.target),
            checks=(),
            submit=tools.CASE_REVIEW,
            case_sources=sources,
            rechecks=keys,
            cap=lp.policy.max_findings if cap is None else cap,
            amendable=amendments.amendable(change),
            journal=sdk_adapter.Journal(lambda e: store.log(lock, change.slug, e)),
            memory=sessions.memory(store),
        )

    if multiple:
        return _first(store, lock, change, path, made)

    def start(keep: sessions.Keep) -> pending_child.Judged:
        return sessions.review_run(store, lock, change, path, made, LABEL, submit=tools.CASE_REVIEW, keep=keep)

    verdict, run = pending_child.child(store, lock, change, (LABEL, str(plan.version) if plan else ""), start)
    event = pending_child.booked(change, run, {"exit": verdict.exit})
    if (
        isinstance(p := run.payload, tools.WrongPremise)
        and p.stage == "brief"
        and verdict.exit == Exit.BACK
        and not verdict.operational
    ):
        amending.premised(change, p, run.session_id, datetime.now(UTC))
        if event is not None:
            events.append(event)
        return verdict
    if event is not None:
        events.append(event)  # its caller logs this once the verdict's settlement is durable
    return judged(change, verdict, run.payload)


def _first(
    store: Store, lock: Lock, change: Change, path: Path, session: Callable[[Path, str], sdk_adapter.Session]
) -> Result:
    """Keep round one's results with their spend in one write, before the judges' cleanup can fail."""
    reviewers = challenge_reviewers.remaining(change, PLAN)

    def made(at: Path) -> list[tuple[str, sdk_adapter.Session]]:
        return [(LABEL, session(at, name)) for name in reviewers]

    def keep(runs: list[session_result.Run]) -> None:
        _kept(store, lock, change, reviewers, runs)

    try:
        ran = sessions.judges(store, lock, change, path, made, keep=keep) if reviewers else []
    except sessions.UsageUnreadError as exc:
        sessions.count_unread(store, lock, change, [r for r in exc.runs if r is not exc.run], LABEL)
        raise
    sessions.count_unread(store, lock, change, [run for _, run in ran], LABEL)  # a sibling's stop took their gate
    named = [(challenge_reviewers.failed(r, name), run) for name, (r, run) in zip(reviewers, ran, strict=True)]
    if stops := [(r, d) for r, d in named if r.exit == Exit.STOP or not (d.termination and d.termination.confirmed)]:
        return sessions.first_failure(stops)
    for verdict, run in ran:  # a brief that must change voids the round, whatever a sibling's session did
        if (
            isinstance(p := run.payload, tools.WrongPremise)
            and p.stage == "brief"
            and verdict.exit == Exit.BACK
            and not verdict.operational
        ):
            amending.premised(change, p, run.session_id, datetime.now(UTC))
            return verdict
    for name, (verdict, run) in zip(reviewers, ran, strict=True):
        if challenge_reviewers.findings(verdict, run.payload) is None:
            return challenge_reviewers.failed(verdict, name)
    return _counted(change, challenge_reviewers.merged(change.loops[PLAN]))


def _kept(store: Store, lock: Lock, change: Change, reviewers: list[str], runs: list[session_result.Run]) -> None:
    """Commit the batch's verdicts with their accounting before announcing any of its step events."""
    steps, paid = [], []
    for name, run in zip(reviewers, runs, strict=True):
        if not sessions.deferrable(run) or run.detail == sessions.NOT_RUN:  # a session never started is not paid
            continue
        verdict = session_result.to_result(run, StepKind.REVIEW, datetime.now(UTC), change.step.kind)
        steps.append(sessions.account(change, run, {"kind": LABEL, "exit": verdict.exit}))
        change.counted_children.append(run.session_id)
        paid.append(run.session_id)
        premise = isinstance(run.payload, tools.WrongPremise) and run.payload.stage == "brief"
        if not premise and (said := challenge_reviewers.findings(verdict, run.payload)) is not None:
            challenge_reviewers.keep(change, PLAN, name, said)
    try:
        store.write(lock, change)
    except (OSError, StoreError) as exc:
        exc.add_note(f"the paid sessions' results were not saved: {', '.join(paid)}")
        raise
    sessions.announce_all(store, lock, change.slug, steps)


def judged(change: Change, verdict: Result, payload: object) -> Result:
    """A complete verdict counts one round: the planner's revision, the last round's stop, or the plan accepted."""
    if (said := challenge_reviewers.findings(verdict, payload)) is None:
        return verdict  # failed: the mode stays and the same plan is challenged again
    return _counted(change, said)


def _counted(change: Change, reading: challenge_reviewers.Reading) -> Result:
    then = plan_rounds.counted(change, reading.found, reading.upheld)
    version = change.plan.version if change.plan else None
    change.review_notes.extend(ReviewNote(stage="plan", plan=version, text=text) for text in reading.notes)
    change.step.mode = None
    if then == "ask":
        return _last(change)
    if then == "revise":
        said = "; ".join(reading.found)[:1500]
        update = {"reason": f"plan challenge: {said}", "challenged": True, "ungated": True}
        return loop.StepResult(exit=Exit.RETRY, plan=change.plan, **update)
    return loop.StepResult(exit=Exit.DONE, plan=change.plan, reason="the plan challenge passed")


def continued(store: Store, lock: Lock, change: Change, repo: Path) -> bool:
    """Run the challenge or rejection recheck without a planner session."""
    s, now = change.step, datetime.now(UTC)
    if s.kind != StepKind.PLAN or s.mode not in {plan_rounds.CHALLENGE, RECHECK}:
        return False
    events: list[dict[str, object]] = []
    path = worktree.ensure(repo, git_common_dir(repo), change.slug, change.names.branch, change.names.target)
    change.names.worktree, s.started_at = str(path), now
    store.write(lock, change)  # the challenger's session is the step's: its stage counts from here (#718)
    profile = vouched(store.read_profile() or Profile())  # the planner's packages (#968)
    others = overlap.scopes(store, change.slug)
    result = challenge(store, lock, change, path, profile, others, events)
    overlap.record(change, result, others, path)
    end = datetime.now(UTC)
    event = {"event": "step", "at": end.isoformat(timespec="seconds"), "kind": StepKind.PLAN, "exit": result.exit}
    store.write(lock, change if change.amending is not None else loop.apply(change, result, end))
    for step in [*events, event | {"reason": result.reason, "mode": s.mode}]:  # logged once their settlement is durable
        sessions.announce(store, lock, change.slug, step)
    return True


def unshelved(why: str) -> loop.StepResult:
    """Planning stops until the worktree the planner would find dirty is cleared; *why* says the error."""
    said = (
        "Delivery could not safely set aside uncommitted work in this Change's worktree before planning. "
        "Ask a chat to resolve the Git error below without losing work, then run the step again"
    )
    cause = cause_key(ErrorKind.STATE, StepKind.PLAN, "dirty-worktree")
    return engine.blocked(cause, said, why)
