"""The account a project's GitHub writes are made by (TD-402): its ``github_account`` setting, read at first use."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.github.account import Writer

if TYPE_CHECKING:
    from pathlib import Path

    from owlbear_delivery_next.github.account import Origin
    from owlbear_delivery_next.state_store.store import Store


def of(store: Store, repo: Path | Origin) -> Writer:
    """Resolve the project's GitHub account when the writer is first used."""
    return Writer(lambda: store.settings().github_account, repo)
