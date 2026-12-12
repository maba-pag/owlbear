"""The brief as the Change page shows it: its content, why it can't be approved yet, and its versions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_flow import brief_rounds, brief_starts, shaping_capture, versions
from owlbear_delivery_next.state_store.briefs import unrevisable

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change


def shown(c: Change) -> dict[str, Any]:
    """The detail's ``brief`` block."""
    b = c.brief
    return {
        "version": b.version,
        "approved": b.approved_version,
        "title": b.title,
        "outcome": b.outcome,
        "scope": b.scope,
        "non_goals": b.non_goals,
        "decisions": [x.model_dump(exclude={"id", "replaces"}) for x in b.decisions],  # as drafted
        "specified": b.specified,
        "approved_at": b.approved_at.isoformat() if b.approved_at else None,
        "ui": b.ui,
        "visual": [s.model_dump() for s in b.visual],
        "capture": captured(c),
        **approve(c),  # TD-249, #986: why Approve is off; the shaping chat reads brief_rounds.approvable as before
        "read": brief_rounds.status(c),
        "unrevisable": unrevisable(c),  # why no new shaping chat may revise the saved brief
        "versions": versions.brief(c),  # each version's state and the challenges that read it
    }


def approve(c: Change) -> dict[str, Any]:
    """Approve's state (#986): why it is off, a refusal of the approval the owner asked for, and the start time."""
    b, o, waits = c.brief, c.outcome, brief_starts.waiting(c)
    if capturing := shaping_capture.waiting(c):  # it holds the lock: an approval now could only say "try again"
        off = capturing
    elif waits:
        off = (
            f"Delivery will start the read of brief v{b.version} after you resume this Change; resume it to approve."
            if c.intent.paused_at
            else ""
        )
    else:
        off = brief_rounds.approvable(c)
    refused = o.reason if o and o.cause == brief_starts.REFUSED else ""
    starts = o.wake_at.isoformat() if waits and o and o.wake_at else None
    return {"approve_off": off, "approve_refused": refused, "challenge_waits": waits, "starts_at": starts}


def captured(c: Change) -> dict[str, Any] | None:
    """The draft's current pages as its shaping capture rendered them (D-01M61V2GR0C6JV2R6KJ0WR4PNB), or None.

    While it runs, only that; then the commit, the time, the widths, the pictures and why any is missing.
    """
    s = c.shaped
    if not shaping_capture.needed(c.brief):
        return None
    if s is None or shaping_capture.waiting(c) or (r := s.result) is None:
        return (
            {"running": True}
            if shaping_capture.owed(c)
            else {"running": False, "unavailable": shaping_capture.UNAVAILABLE}
        )
    return {"running": False, "head": r.head, "at": r.at.isoformat(), "widths": r.widths, "files": r.files,
            "findings": r.findings}  # fmt: skip
