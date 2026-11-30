"""Pin the brief approval's decision baseline."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.decision_records import DecisionBaseline
    from owlbear_delivery_next.change_contracts.models import Change


def approved(c: Change, baseline: DecisionBaseline | None, unpinned_at: datetime | None = None) -> None:
    """A brief approval pins its decisions; *unpinned_at*: they could not be read and will be adopted later.

    Called before the approval is recorded: a retried one of the approved version keeps the pin.
    """
    if c.brief.approved_version != c.brief.version:
        c.decisions_baseline, c.decisions_unpinned_at = baseline, unpinned_at
