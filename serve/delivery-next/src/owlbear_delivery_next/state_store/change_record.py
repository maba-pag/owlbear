"""Publish the decisions of a finished Change."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.local_system.data_repo import DataRepoError
from owlbear_delivery_next.state_store import decision_archive, decision_batch
from owlbear_delivery_next.state_store.decision_store import DecisionsUnavailable

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.github.provider import PullRequest
    from owlbear_delivery_next.state_store.store import Store


def save(store: Store, c: Change, pr: PullRequest | None) -> str:
    """Publish the finished Change's decisions; return the full notice when they could not be published."""
    if not store.shared or c.brief.approved_at is None:
        return ""
    outcome = "merged" if pr and pr.merged else "unchanged" if c.tests and c.tests.unchanged else "abandoned"
    stem = f"{c.brief.approved_at:%Y%m%d-%H%M%S}-{c.slug}"
    try:
        _, notices = decision_archive.archive(store.shared.root, store.name, c, stem, outcome)
    except (DataRepoError, OSError, DecisionsUnavailable, decision_batch.JournalError) as exc:
        return f"the decisions of {c.slug} were not archived: {type(exc).__name__}: {exc}"
    return "; ".join(notices)
