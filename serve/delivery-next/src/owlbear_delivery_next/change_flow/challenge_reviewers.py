"""First-round reviewers: kept verdicts, one shared allowance and an exact round-one gate."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from owlbear_delivery_next.change_contracts import brief_review, tools
from owlbear_delivery_next.change_contracts.models import Exit, StepKind
from owlbear_delivery_next.change_contracts.round_records import PLAN, ReviewerVerdict
from owlbear_delivery_next.change_flow import plan_rounds

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change, Step
    from owlbear_delivery_next.change_contracts.round_records import RoundLoop
    from owlbear_delivery_next.change_flow.loop import StepResult

ORDER = ("need", "build", "lean", "pipeline")


class Reading(NamedTuple):
    """A complete reading's blockers, dispute judgements and notes."""

    found: list[str]
    upheld: dict[str, tuple[bool, str]]
    notes: list[str]


def at_once(c: Change, step: Step) -> int:
    """The sessions *step*'s runner may use at once: round one's reviewers when it runs them, else one.

    A planner's challenge follows in the planner's own runner, so planning before the plan's first verdict counts,
    and so does a plan step whose loop ended: its next challenge starts a new attempt at round one. A challenge that
    goes on by itself after a targeted replan's plan was taken uses one challenger, whatever attempt its loop shows.
    """
    if (
        step.kind == StepKind.SHAPE
        and step.mode == "challenge"
        and c.brief_read
        and ((active := c.brief_read.request) and not c.brief_read.snapshot)
    ):
        return max(1, len(brief_review.READERS) - len(active.readers))
    if step.kind != StepKind.PLAN:
        return 1
    if step.mode == "challenge" and plan_rounds.targeted(c) is not None:
        return 1
    planning = step.mode in {None, "challenge"}
    if (lp := c.loops.get(PLAN)) is None or (planning and lp.ended):
        return len(ORDER) if planning else 1
    return len(ORDER) if first(lp, "challenge" if planning else step.mode) else 1


def first(lp: RoundLoop, mode: str | None) -> bool:
    """Only a full first verdict with no rejected findings uses four reviewers; re-entry and targeted replans never."""
    return (
        lp.round == 0
        and not lp.reentry
        and not lp.targeted
        and mode == "challenge"
        and not any(f.state == "rejected" for f in lp.findings)
    )


def binding(change: Change, subject: str) -> ReviewerVerdict:
    """The current generation a reviewer judges, before it has any findings."""
    return ReviewerVerdict(
        brief=change.brief.version,
        plan=change.plan.version if subject == PLAN and change.plan else None,
        round=change.loops[subject].round,
        findings=[],
    )


def remaining(change: Change, subject: str) -> list[str]:
    """Drop stale results and return only the reviewers this generation still needs, in order."""
    lp, current = change.loops[subject], binding(change, subject)
    lp.reviewers = {
        name: kept
        for name, kept in lp.reviewers.items()
        if (kept.brief, kept.plan, kept.round) == (current.brief, current.plan, current.round)
    }
    return [name for name in ORDER if name not in lp.reviewers]


def keep(change: Change, subject: str, reviewer: str, reading: Reading) -> None:
    """Keep a complete result without counting any part of a round."""
    change.loops[subject].reviewers[reviewer] = binding(change, subject).model_copy(
        update={"findings": reading.found, "notes": reading.notes}
    )


def merged(lp: RoundLoop) -> Reading:
    """Take blockers in turn up to the round's allowance, keep every note and clear the kept results."""
    groups = [lp.reviewers[name].findings for name in ORDER]
    found = [
        f"{name}: {group[i]}"
        for i in range(max(map(len, groups)))
        for name, group in zip(ORDER, groups, strict=True)
        if i < len(group)
    ][: lp.policy.max_findings]
    notes = [note for name in ORDER for note in lp.reviewers[name].notes]
    lp.reviewers.clear()
    return Reading(found, {}, notes)


def findings(verdict: StepResult, payload: object) -> Reading | None:
    """Read a complete verdict; None is a session failure, not a counted verdict."""
    if isinstance(payload, tools.ReviewResult) and verdict.cause is None and verdict.exit in {Exit.DONE, Exit.RETRY}:
        found = [" ".join(f"{f.place}: {f.problem} - fix: {f.fix}".split()) for f in payload.findings]
        upheld = {r.finding: (bool(r.upheld), r.reason) for r in payload.rechecked}
        return Reading(found, upheld, payload.notes if isinstance(payload, tools.CaseReviewResult) else [])
    if isinstance(payload, tools.WrongPremise) and verdict.exit == Exit.BACK and not verdict.operational:
        return Reading([" ".join(f"premise: {payload.reason} ({'; '.join(payload.evidence)})".split())], {}, [])
    return None


def failed(verdict: StepResult, reviewer: str) -> StepResult:
    """Name the reviewer whose failed or stopped session leaves the round incomplete."""
    reason = f"{reviewer}: {verdict.reason}"
    update: dict[str, object] = {"reason": reason}
    if verdict.stop is not None:
        named = {"reason": f"{reviewer}: {verdict.stop.reason}"}
        if verdict.stop.explanation:  # a stop recorded before keeps no explanation to name the reviewer in
            named["explanation"] = f"{reviewer}: {verdict.stop.explanation}"
        update["stop"] = verdict.stop.model_copy(update=named)
    return verdict.model_copy(update=update)
