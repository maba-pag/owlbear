"""The brief as the Change page shows it: its content, why it can't be approved yet, and its versions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_flow import brief_rounds, brief_starts, shaping_capture, versions
from owlbear_delivery_next.project_host import shaping_chat
from owlbear_delivery_next.state_store import decision_store, read_backs
from owlbear_delivery_next.state_store.briefs import unrevisable
from owlbear_delivery_next.workflow_steps import decisions_gate

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Store

READ_BACKS = 3  # read-backs the approval view shows; the rest wait on the Decisions page (TD-427)


def shown(store: Store, c: Change, *, paused: bool = False) -> dict[str, Any]:
    """The detail's ``brief`` block."""
    b = c.brief
    return {
        "version": b.version,
        "chat": shaping_chat.shown(c, paused=paused),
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
        "revising": brief_rounds.revising(c),  # the findings the shaper revises this version for
        "unrevisable": unrevisable(c),  # why no new shaping chat may revise the saved brief
        "unreviewed": brief_rounds.unreviewed(c),  # TD-255: approving needs the owner's tick
        "read_backs_due": read_backs_due(store, c),  # whether that read holds read-backs to show
        "versions": versions.brief(c),  # each version's state and the challenges that read it
    }


def approve(c: Change) -> dict[str, Any]:
    """Approve's state (#986): why it is off, a refusal of the approval the owner asked for, and the start time."""
    b, o, waits = c.brief, c.outcome, brief_starts.waiting(c)
    if capturing := shaping_capture.waiting(c):  # it holds the lock: an approval now could only say "try again"
        off = capturing
    elif waits:
        off = "this Change is paused: resume it to approve" if c.intent.paused_at else ""
    elif b.approve_if_clean == b.version and c.step.mode in brief_rounds.MODES:
        off = f"the challenge of brief v{b.version} is running; your approval takes effect if it is clean"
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


def read_backs_due(store: Store, c: Change) -> bool:
    """Whether the approval view shows the read-backs waiting on this Change's decisions: only before approval."""
    return store.shared is not None and c.step.kind is StepKind.SHAPE and c.brief.approved_version != c.brief.version


def decisions(store: Store, c: Change) -> dict[str, Any]:
    """The brief version and any applicable read-backs, or why they cannot be read."""
    out = {"version": c.brief.version, "read_backs": None, "unavailable": None}
    if not read_backs_due(store, c):
        return out
    try:
        view = decision_store.load(store.shared, store.name)
    except decision_store.DecisionsUnavailable as exc:
        return out | {"unavailable": str(exc)}
    found, ignored = decisions_gate.waiting(store, view, c), read_backs.marks(store)["ignored"]
    return out | {
        "read_backs": {
            "items": [read_backs.item(q, ignored) for q in found[:READ_BACKS]],
            "more": max(0, len(found) - READ_BACKS),
        }
    }
