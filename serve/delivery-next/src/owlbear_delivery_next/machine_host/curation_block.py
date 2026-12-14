"""Settings read failures that prevent memory curation, and the resulting refusal records."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.state_store import work_block
from owlbear_delivery_next.state_store.database import StoreError

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.local_system.data_repo import DataRepo
    from owlbear_delivery_next.state_store.curation_runs import FolderRun

LABEL = "memory-curation"
SOURCE_UNAVAILABLE = "curation source unavailable: "
NO_PROJECT = "no project on this machine owns this folder, so there is no source to check its lessons against"


def block(shared: DataRepo, folder: str, here: str | None = None) -> str:
    """Read failures of the outside settings, machine, or folder's project settings if present."""
    own = ""
    try:
        work_block.outside(shared)
    except StoreError as exc:
        own = str(exc)
    folder_reason = work_block.of_folder(shared, folder, "") if shared.project_path(folder).exists() else ""
    machine_reason = work_block.machine() if here is None else here
    return "; ".join(dict.fromkeys(filter(None, (own, folder_reason, machine_reason))))


def refusal(shared: DataRepo, folder: str, prior: FolderRun, started: datetime) -> FolderRun | None:
    """*folder*'s refused row, keeping what *prior* left pending and skipped; None when its curation may start."""
    return refused(prior, work_block.text(why), started) if (why := block(shared, folder)) else None


def refused(prior: FolderRun, why: str, started: datetime, ended: datetime | None = None) -> FolderRun:
    """Keep the previous run's unfinished entries with the current refusal."""
    return prior.model_copy(
        update={
            "state": "failed",
            "started_at": started,
            "ended_at": ended or started,
            "reason": why,
            "reason_unset": 0,
        }
    )
