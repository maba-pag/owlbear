"""A visual round the owner settled: decided on the Changes page (TD-79) or accepted without the model check (TD-94)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.workflow_steps import decision

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Lock, Store


def settled(store: Store, lock: Lock, change: Change, capture: tuple[str, str, list[int]]) -> bool:
    """Apply the owner's settlement of the last round to this exact capture; whether the step ended uncaptured."""
    head, tree, widths = capture
    if owned := decision.decided(change, head, tree):
        store.write(lock, loop.apply(owned[0], owned[1], datetime.now(UTC)))
        return True
    if taken := decision.waived(change, head, tree, widths):
        store.write(lock, loop.apply(taken[0], taken[1], datetime.now(UTC)))
        return True
    return False
