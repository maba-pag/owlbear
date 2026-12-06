"""The runner's decision gate at each step boundary: the rules a step works by, or why not.

A Change with an approved brief runs a step only on decisions that load, none conflicted or invalid.
The baseline holds every decision in force; changes to it are adopted and logged without rewriting the approved brief.
Before judging, the gate catches the checkout up with its remote (`decision_store.refresh`); when it cannot, steps go on
with the local decisions but publication and merge, the irreversible ones, stop. A project without a shared data
repository runs without shared rules unless its Change already holds or owes a baseline.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_decisions import Scope, State
from owlbear_delivery_next.change_contracts.chat_contract import DECISIONS_UNREADABLE
from owlbear_delivery_next.change_contracts.decision_records import DecisionBaseline, Said
from owlbear_delivery_next.change_contracts.decision_wording import problem
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind, Stop
from owlbear_delivery_next.change_flow import asking, loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.runtimes import step_decisions
from owlbear_delivery_next.state_store import decision_store, read_backs
from owlbear_delivery_next.state_store.decision_archive import whole
from owlbear_delivery_next.workflow_steps import before, check, prepare

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from owlbear_decisions import Decision, Queued, Snapshot
    from owlbear_delivery_next.change_contracts.models import Change, Step
    from owlbear_delivery_next.state_store.decision_store import DataView
    from owlbear_delivery_next.state_store.store import Lock, Store

_log = logging.getLogger(__name__)
UNGATED = frozenset({StepKind.SHAPE, StepKind.CLEANUP})  # shaping waits for chat; an ending Change always cleans up
IRREVERSIBLE = frozenset({StepKind.PUBLISH, StepKind.MERGE})  # never on decisions another checkout may have changed
UNREAD = DECISIONS_UNREADABLE.removesuffix(": ")  # a stop's explanation; its whole reason has the error after it
FAULTY = "Resolve the decision's conflict or finding in the shared data repository"
STALE = (
    "Let the shared data repository's checkout catch up with its remote (reach the network, commit or discard its "
    'local changes, or resolve what refused the rebase), then press "Done: run the step again" on the Changes page'
)
CHANGED = "Decisions this Change follows changed since its brief was approved:"
UNPINNED = (
    "The decisions could not be read when this Change's brief was approved. "
    "Decisions in force now (not pinned at approval) that it would follow:"
)


@dataclass(frozen=True)
class Gate:
    """The gate's verdict: the Change (written when *pinned*), a stop, or the step's section."""

    change: Change
    result: StepResult | None = None
    lines: step_decisions.Section | None = None
    pinned: bool = False
    refresh_error: str = ""
    adopted: list[str] = field(default_factory=list)  # what changed since approval, logged as adopted (#1062)


def stem(c: Change) -> str:
    """The Change's record stem, which its own Change decisions name (`change_record`)."""
    return f"{c.brief.approved_at:%Y%m%d-%H%M%S}-{c.slug}" if c.brief.approved_at else ""


def reaches(d: Decision, c: Change | None) -> bool:
    """Whether *d* is in force for *c*: a Global or project decision, or one of *c*'s own Change decisions."""
    return d.state is State.IN_FORCE and (d.scope is not Scope.CHANGE or (c is not None and d.change == stem(c)))


def in_force(seen: Snapshot, c: Change | None) -> list[Decision]:
    """Every decision in force for *c*, in the view's order: the complete list a challenger checks (TD-452)."""
    return [e.decision for e in seen.entries if reaches(e.decision, c)]


def _said(d: Decision) -> Said:
    return Said(title=d.title, statement=whole(d))


def baseline(view: DataView, c: Change, now: datetime) -> DecisionBaseline:
    """The decisions in force, pinned by rule revision and whole wording."""
    found = in_force(view.snapshot, c)
    said, revisions = {d.id: _said(d) for d in found}, {d.id: d.rule_revision for d in found}
    return DecisionBaseline(commit=view.commit, at=now, revisions=revisions, said=said)


def loaded(store: Store) -> DataView | None:
    """The project's decisions as they load now; None without a data repository or when they do not load."""
    if store.shared is None:
        return None
    try:
        return decision_store.load(store.shared, store.name)
    except decision_store.DecisionsUnavailable:
        return None


def pinned(store: Store, c: Change, now: datetime, view: DataView | None) -> tuple[DecisionBaseline | None, bool]:
    """The baseline a brief approval pins from *view* (`loaded`), and whether one is owed.

    None is owed without a data repository; one is owed when the decisions did not load. An approval pins afresh,
    whatever an earlier approval pinned; a retried one of the approved version keeps its pin (`decision_baseline`).
    """
    if view is None:
        return None, store.shared is not None
    return baseline(view, c, now), False


def _quoted(text: str) -> str:
    return '"' + " ".join(text.split()) + '"'


def differences(pinned_at: DecisionBaseline, now: DecisionBaseline) -> list[str]:
    """One line per changed, withdrawn or new decision."""
    lines = []
    for key in sorted(pinned_at.said.keys() | now.said.keys()):
        old, new = pinned_at.revisions.get(key), now.revisions.get(key)
        if old == new:
            continue
        was, current = pinned_at.said.get(key), now.said.get(key)
        title = " ".join((current or was).title.split())
        if new is None:
            lines.append(f"- no longer in force: {key} {title}: was {_quoted(was.statement)}")
        elif old is None:
            lines.append(f"- new: {key} {title}: {_quoted(current.statement)}")
        else:
            lines.append(f"- changed: {key} {title}: was {_quoted(was.statement)}; now {_quoted(current.statement)}")
    return lines


def unpinned(now: DecisionBaseline) -> list[str]:
    """The decisions in force now that would be pinned, each whole."""
    lines = [f"- {key} {' '.join(s.title.split())}: {_quoted(s.statement)}" for key, s in sorted(now.said.items())]
    return lines or ["- none in force"]


def _faulty(seen: Snapshot, c: Change, keys: Iterable[str]) -> list[str]:
    """The decisions in force among *keys* flagged `conflict` or involved in a finding, each with why."""
    bad = []
    for key in sorted(keys):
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


def _faults(seen: Snapshot, c: Change, keys: Iterable[str], now: datetime) -> Gate | None:
    if not (bad := _faulty(seen, c, keys)):
        return None
    told = ("decisions this Change follows are conflicted or invalid", ", ".join(bad))
    return Gate(c, _stopped(ErrorKind.STATE, told, FAULTY, "The decisions it follows are valid", now))


def waiting(store: Store, view: DataView, c: Change) -> list[Queued]:
    """The read-backs waiting on decisions in force for the Change, in queue order; they never block it."""
    return [q for q in read_backs.waiting(store, view) if reaches(q.decision, c)]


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
        return Gate(c)
    if store.shared is None and c.decisions_baseline is None and c.decisions_unpinned_at is None:
        return Gate(c, lines=step_decisions.Section([step_decisions.HEAD, step_decisions.NONE]))
    stale = _refresh(store) if store.shared is not None else ""
    if stale and c.step.kind in IRREVERSIBLE:
        said = f"the decisions were not refreshed before {c.step.kind}, which cannot be undone"
        return Gate(
            c,
            _stopped(ErrorKind.STATE, (said, stale), STALE, "The decisions refresh from the remote", now),
            refresh_error=stale,
        )
    try:
        view = decision_store.load(store.shared, store.name)
    except decision_store.DecisionsUnavailable as exc:
        gate = Gate(c, StepResult(exit=Exit.STOP, reason=failure(exc), stop=exc.stop(now)))
    else:
        gate = _wording_faults(view, c, now) or _judged(view, c, now)
    return replace(gate, refresh_error=stale)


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


def _wording_faults(view: DataView, c: Change, now: datetime) -> Gate | None:
    """Unrecoverable full wording blocks before baseline construction."""
    if faults := _faulty_wording(in_force(view.snapshot, c)):
        found = "; ".join(faults)
        told = ("the full wording of decisions this Change follows cannot be read", found)
        r = _stopped(ErrorKind.STATE, told, FAULTY, "The full decision wording is resolved", now)
        whole = r.stop.model_copy(update={"reason": found}) if r.stop else None  # its reason holds the faults alone
        return Gate(c, r.model_copy(update={"reason": found, "stop": whole}))
    return None


def unworded(view: DataView | None, c: Change) -> str:
    """Why an approval may not pin *c*'s decisions yet: a full wording cannot be read; "" otherwise."""
    if view is None:
        return ""
    if not (faults := _faulty_wording(in_force(view.snapshot, c))):
        return ""
    why = f"the full decision wording is unresolved: {'; '.join(faults)}"
    _log.warning("brief approval refused: %s", why)
    return why


def _judged(view: DataView, c: Change, now: datetime) -> Gate:
    """Faults stop the Change; new, changed and withdrawn decisions are adopted."""
    seen, current = view.snapshot, baseline(view, c, now)
    if stop := _faults(seen, c, current.said, now):
        return stop
    adopted: list[str] = []
    pinning = c.decisions_baseline is None
    if pinning and c.decisions_unpinned_at is not None:
        adopted = [UNPINNED, *unpinned(current)]
    elif c.decisions_baseline is not None and (lines := differences(c.decisions_baseline, current)):
        adopted, pinning = [CHANGED, *lines], True  # #1062: adopted as his Continue did, never asked
    if pinning:
        update = {"decisions_baseline": current, "decisions_unpinned_at": None}
        c = c.model_copy(update=update)
    return Gate(c, lines=context(seen, c), pinned=pinning, adopted=adopted)


def _adopted(store: Store, lock: Lock, c: Change, lines: list[str], now: datetime) -> None:
    at = now.isoformat(timespec="milliseconds")
    store.log(lock, c.slug, {"event": "decisions-adopted", "at": at, "step": c.step.kind, "lines": lines})


def _record(store: Store, lock: Lock, gate: Gate, now: datetime) -> None:
    if gate.adopted:
        _adopted(store, lock, gate.change, gate.adopted, now)
    if gate.refresh_error:
        c = gate.change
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
    _record(store, lock, gate, now)
    if gate.result is None:
        return gate.change, True
    if c.stop is not None and c.stop.reason == gate.result.reason:
        return c, False  # stopped for it already: nothing launches and nothing is recorded twice
    return loop.apply(gate.change, gate.result, now), False


@contextmanager
def gated(store: Store, lock: Lock, c: Change, step: Step | None) -> Iterator[Change | None]:
    """The runner's one gate before a step works: the Change to run with its section held, or None once stopped."""
    works = c.env is None or check.capturing(c) or before.due(c) or prepare.due(store, c)  # a test copy's restore
    if step is None or not works:
        yield c  # nothing works this pass: a host-owned check environment, or a test copy's end
        return
    now = datetime.now(UTC)
    gate = check_step(store, c, now)
    _record(store, lock, gate, now)
    if gate.result is not None:
        event = {"event": "step", "at": now.isoformat(timespec="seconds"), "kind": step.kind}
        store.log(lock, c.slug, event | {"exit": gate.result.exit, "reason": gate.result.reason})
        store.write(lock, loop.apply(gate.change, gate.result, now))
        yield None
        return
    if gate.pinned:
        store.write(lock, gate.change)
    with step_decisions.using(step_decisions.own(gate.lines, gate.change.decisions)):
        yield gate.change
