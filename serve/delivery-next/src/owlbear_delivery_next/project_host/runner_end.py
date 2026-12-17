"""How a project host judges a runner's end: gone without an exit, or processes left behind (D4 §3.2)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import failures
from owlbear_delivery_next.change_contracts.models import VISUAL, ErrorKind, Exit, StepKind, Stop
from owlbear_delivery_next.change_flow import asking, loop

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.project_host.host import RunnerRecord

type Found = dict[int, str]


def block(found: Found | str, now: datetime) -> Stop:
    """Why no writer starts: the processes of the last step still present, or why they could not be looked for."""
    if isinstance(found, str):
        reason, action = found, "Check that no process of this step remains"
        said, evidence = "Delivery could not look for processes of the last step that may still run.", found
    else:
        evidence = ", ".join(f"{p} ({n})" if n else str(p) for p, n in sorted(found.items()))
        reason, action = f"processes still present: {evidence}", f"End processes {', '.join(map(str, sorted(found)))}"
        said = "Processes of the last step are still present."
    return Stop(
        kind=ErrorKind.LIVENESS,
        reason=reason,
        explanation=said,
        evidence=evidence,
        action=action,
        resume="The host sees none of them",
        at=now,
    )


def unverified(c: Change) -> bool:
    """Whether the Change stopped because the end of its last step could not be verified."""
    return bool(
        c.stop
        and c.stop.kind == ErrorKind.LIVENESS
        and c.outcome
        and c.outcome.exit == Exit.STOP
        and c.stop.action != asking.RERUN
    )


def disappeared(prior: Change, rec: RunnerRecord, now: datetime) -> bool:
    """Whether the runner ended without committing an exit while its step was runnable.

    A person check's environment means its preparer already exited; the visual runner captures while one exists.
    A "before" capture (TD-24) or amendment completion counts as its exit, and so does an amendment its worker
    proposed: the runner records that instead of a result, and the amendment runs next.
    """
    o, env, b = prior.outcome, prior.env, prior.before
    runner = env is None or env.check == VISUAL
    amended = any(
        (a.ran_at and a.ran_at >= rec.started_at) or (a.source == "worker" and a.at >= rec.started_at)
        for a in prior.amendments
    )
    exited = amended or any(r and r.at >= rec.started_at for r in (o, b))
    return not exited and runner and loop.next_step(prior, now) is not None


def gone(kind: StepKind) -> loop.StepResult:
    """One counted liveness retry for a runner that disappeared, so a repeating startup failure escalates."""
    cause = failures.cause_key(ErrorKind.LIVENESS, kind, "runner-gone")
    return loop.StepResult(exit=Exit.RETRY, cause=cause, reason="the runner ended without recording an exit")
