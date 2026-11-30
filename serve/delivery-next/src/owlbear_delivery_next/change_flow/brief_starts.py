"""Delivery starts a missing brief challenge itself (D-01M6P1685N1R5W2PPV5SHKR2H0): when it waits, and Approve.

A brief version the shaper saved after its challenge loop ended waits for one more challenge round. The project host
starts it once the shaper's set wait since that save has passed, unless the shaper asked first. The owner's Approve
starts it at once and records that he approves that version if its verdict raises nothing (``Brief.approve_if_clean``);
the host then makes the approval, with every check the owner's own approval has.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind, Waiting
from owlbear_delivery_next.change_flow import brief_rounds

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change

REFUSED = cause_key(ErrorKind.REVIEW, StepKind.SHAPE, "approval")  # the wait after his asked-for approval was refused


def waiting(c: Change) -> bool:
    """Whether the draft was saved after a clean read and now waits for Route."""
    b, o = c.brief, c.outcome
    saved = o is not None and (o.exit, o.waiting, o.who) == (Exit.PENDING, Waiting.CHAT, "you")
    return bool(
        brief_rounds.shaped(c)
        and saved
        and b.challenged is not None
        and b.version not in {b.challenged, b.approved_version}
        and not brief_rounds.pending(c)
        and not brief_rounds.addressing(c)
    )


def approving(c: Change) -> bool:
    """Whether the owner's recorded approval takes effect now: the loop ended on its version and nothing was raised."""
    b = c.brief
    return brief_rounds.shaped(c) and b.approve_if_clean == b.version != b.approved_version and brief_rounds.clean(c)
