"""The runner's decision gate at each step boundary: the rules a step works by, or why not.

For a gated step with an approved brief, catch up with the remote and read the decisions in force.
If catch-up fails, log the failure and use the local decisions. Unreadable decisions or wording and
conflicted or invalid decisions stop the step. A project without a shared data repository runs without shared rules.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_decisions import Scope, State
from owlbear_delivery_next.change_contracts.chat_contract import DECISIONS_UNREADABLE
from owlbear_delivery_next.change_contracts.decision_wording import problem
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind, Stop
from owlbear_delivery_next.change_flow import asking, loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.runtimes import step_decisions
from owlbear_delivery_next.state_store import decision_store
from owlbear_delivery_next.workflow_steps import before, check, prepare

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from owlbear_decisions import Decision, Snapshot
    from owlbear_delivery_next.change_contracts.models import Change, Step
    from owlbear_delivery_next.state_store.store import Lock, Store

_log = logging.getLogger(__name__)
UNGATED = frozenset({StepKind.SHAPE, StepKind.CLEANUP})  # shaping waits for chat; an ending Change always cleans up
UNREAD = DECISIONS_UNREADABLE.removesuffix(": ")  # a stop's explanation; its whole reason has the error after it
FAULTY = "Resolve the decision's conflict or finding in the shared data repository"


@dataclass(frozen=True)
class Gate:
    """A stop or the step's decision section, with any catch-up error."""

    result: StepResult | None = None
    lines: step_decisions.Section | None = None
    refresh_error: str = ""


def stem(c: Change) -> str:
    """The Change's record stem, which its previously archived decisions name."""
    return f"{c.brief.approved_at:%Y%m%d-%H%M%S}-{c.slug}" if c.brief.approved_at else ""


def reaches(d: Decision, c: Change | None) -> bool:
    """Whether *d* is in force for *c*: a Global or project decision, or one of *c*'s own Change decisions."""
    return d.state is State.IN_FORCE and (d.scope is not Scope.CHANGE or (c is not None and d.change == stem(c)))


def in_force(seen: Snapshot, c: Change | None) -> list[Decision]:
    """Every decision in force for *c*, in the view's order: the complete list a challenger checks (TD-452)."""
    return [e.decision for e in seen.entries if reaches(e.decision, c)]


def _faulty(seen: Snapshot, c: Change) -> list[str]:
    """The decisions in force flagged `conflict` or involved in a finding, each with why."""
    bad = []
    for key in sorted({d.id for d in in_force(seen, c)}):
        if (entry := seen.get(key)) is None or not reaches(d := entry.decision, c):
            continue
        why = ["flagged conflict"] if d.conflict else []
        why += [f"{f.rule}: {f.message}" for f in seen.findings_for(d.id)]
        if why:
            bad.append(f"{d.id} ({'; '.join(why)})")
    return bad


def _stopped(kind: ErrorKind, told: tuple[str, str], action: str, resume: str, now: datetime) -> StepResult:
    """The stop *told*'s first part explains, its evidence apart; its whole reason joins them with a colon."""
    said, evidence = told
    reason = f"{said}: {evidence}" if evidence else said
    stop = Stop(
        kind=kind,
        reason=reason,
        explanation=asking.sentence(said),
        evidence=evidence,
        action=action,
        resume=resume,
        at=now,
    )
    return StepResult(exit=Exit.STOP, reason=stop.reason, stop=stop)


def context(seen: Snapshot, c: Change) -> step_decisions.Section:
    """The complete section every role reads."""
    return step_decisions.section(in_force(seen, c), {d.replaces for d in c.brief.decisions if d.replaces})


def shaping(store: Store, c: Change, now: datetime) -> step_decisions.Section | StepResult:
    """The brief readers' section, or the stop if the configured list cannot be read."""
    if store.shared is None:
        return step_decisions.Section([step_decisions.HEAD, step_decisions.NONE])
    try:
        view = decision_store.load(store.shared, store.name)
    except decision_store.DecisionsUnavailable as exc:
        reason = DECISIONS_UNREADABLE + failure(exc)
        told = {"reason": reason, "explanation": asking.sentence(UNREAD), "evidence": failure(exc)}
        return StepResult(exit=Exit.STOP, reason=reason, stop=exc.stop(now).model_copy(update=told))
    if faults := _faulty_wording(in_force(view.snapshot, c)):  # its reason is `unreadable`'s whole diagnostic
        return _stopped(
            ErrorKind.STATE, (UNREAD, "; ".join(faults)), FAULTY, "The full decision wording is resolved", now
        )
    return context(view.snapshot, c)


def check_step(store: Store, c: Change, now: datetime) -> Gate:
    """The decisions a step of *c* works by, or the stop that keeps it from starting."""
    if c.brief.approved_version is None or c.step.kind in UNGATED:
        return Gate()
    if store.shared is None:
        return Gate(lines=step_decisions.Section([step_decisions.HEAD, step_decisions.NONE]))
    refresh_error = _refresh(store)
    try:
        seen = decision_store.load(store.shared, store.name).snapshot
    except decision_store.DecisionsUnavailable as exc:
        stop = StepResult(exit=Exit.STOP, reason=failure(exc), stop=exc.stop(now))
        return Gate(stop, refresh_error=refresh_error)
    if stop := _wording_faults(seen, c, now):
        return Gate(stop, refresh_error=refresh_error)
    if bad := _faulty(seen, c):
        told = ("decisions this Change follows are conflicted or invalid", ", ".join(bad))
        stop = _stopped(ErrorKind.STATE, told, FAULTY, "The decisions it follows are valid", now)
        return Gate(stop, refresh_error=refresh_error)
    return Gate(lines=context(seen, c), refresh_error=refresh_error)


def _refresh(store: Store) -> str:
    """Why the checkout did not catch up with its remote, else nothing: another checkout's change reaches it first."""
    try:
        return decision_store.refresh(store.shared)
    except decision_store.DecisionsUnavailable as exc:
        return f"not refreshed: {failure(exc)}"


def _faulty_wording(found: Iterable[Decision]) -> list[str]:
    return [why for d in found if (why := problem(d))]


def unreadable(found: Iterable[Decision]) -> str:
    """The full diagnostic when an in-force decision's wording cannot be read."""
    return DECISIONS_UNREADABLE + "; ".join(faults) if (faults := _faulty_wording(found)) else ""


def _wording_faults(seen: Snapshot, c: Change, now: datetime) -> StepResult | None:
    """Stop the step if any decision in force has unreadable full wording."""
    if faults := _faulty_wording(in_force(seen, c)):
        found = "; ".join(faults)
        told = ("the full wording of decisions this Change follows cannot be read", found)
        r = _stopped(ErrorKind.STATE, told, FAULTY, "The full decision wording is resolved", now)
        whole = r.stop.model_copy(update={"reason": found}) if r.stop else None  # its reason holds the faults alone
        return r.model_copy(update={"reason": found, "stop": whole})
    return None


def unworded(store: Store, c: Change) -> str:
    """Why unreadable full wording in the local decisions refuses approval, or ""."""
    if store.shared is None:
        return ""
    try:
        seen = decision_store.load(store.shared, store.name).snapshot
    except decision_store.DecisionsUnavailable:
        return ""
    if not (faults := _faulty_wording(in_force(seen, c))):
        return ""
    why = f"the full decision wording is unresolved: {'; '.join(faults)}"
    _log.warning("brief approval refused: %s", why)
    return why


def _record(store: Store, lock: Lock, c: Change, gate: Gate, now: datetime) -> None:
    if gate.refresh_error:
        store.log(
            lock,
            c.slug,
            {
                "event": "decisions-refresh-failed",
                "at": now.isoformat(timespec="milliseconds"),
                "step": f"{c.step.kind}:{c.step.task}",
                "reason": gate.refresh_error,
            },
        )


def launch(store: Store, c: Change, now: datetime, *, lock: Lock) -> tuple[Change, bool]:
    """The gate before the host launches a check environment: the Change as it goes on, and whether it launches."""
    gate = check_step(store, c, now)
    _record(store, lock, c, gate, now)
    if gate.result is None:
        return c, True
    if c.stop is not None and c.stop.reason == gate.result.reason:
        return c, False  # stopped for it already: nothing launches and nothing is recorded twice
    return loop.apply(c, gate.result, now), False


@contextmanager
def gated(store: Store, lock: Lock, c: Change, step: Step | None) -> Iterator[Change | None]:
    """The runner's one gate before a step works: the Change to run with its section held, or None once stopped."""
    works = c.env is None or check.capturing(c) or before.due(c) or prepare.due(store, c)  # a test copy's restore
    if step is None or not works:
        yield c  # nothing works this pass: a host-owned check environment, or a test copy's end
        return
    now = datetime.now(UTC)
    gate = check_step(store, c, now)
    _record(store, lock, c, gate, now)
    if gate.result is not None:
        event = {"event": "step", "at": now.isoformat(timespec="seconds"), "kind": step.kind}
        store.log(lock, c.slug, event | {"exit": gate.result.exit, "reason": gate.result.reason})
        store.write(lock, loop.apply(c, gate.result, now))
        yield None
        return
    with step_decisions.using(step_decisions.own(gate.lines, c.decisions)):
        yield c
