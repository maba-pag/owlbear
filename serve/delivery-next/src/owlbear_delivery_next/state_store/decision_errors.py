"""Why decisions cannot be read, and how to retry a read that met a rebase or a moving HEAD."""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING

from owlbear_delivery_next.git import command_failure
from owlbear_delivery_next.local_system.data_repo import DataRepoBusyError, DataRepoError
from owlbear_delivery_next.state_store.database import StoreError

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_delivery_next.local_system.data_repo import DataRepo

SET_UP = "Set the shared data repository: `owlbear data URL`, then `owlbear restart`"
SET_UP_PROJECT = "Set up the project so the shared data repository holds its folder: `owlbear-next setup`"
REPAIR = "Repair the shared data repository's checkout so Git can read it"
READ = "Make the decision folders and files in the shared data repository readable and valid"
SAVING = "Wait for the decision save in progress to finish, then read again"
RETRY = "Wait for the running save to finish, then try again"
IN_PROGRESS = "a decision save is in progress, so the decisions are not settled; read them again shortly"


class DecisionsUnavailable(StoreError):  # noqa: N818 - the design's name for it
    """The decisions cannot be read, so no work may run as if there were none."""

    said = "The decisions in force could not be read."
    action = REPAIR
    resume = "The decisions load"

    def __init__(self, reason: str, action: str = REPAIR) -> None:
        super().__init__(reason)
        self.action = action


class Unsettled(DecisionsUnavailable):
    """A read met a rebase or a moving HEAD: a save in progress while a writer holds the lock."""


def unavailable(exc: DataRepoError | OSError, action: str = REPAIR) -> DecisionsUnavailable:
    """Keep the caller's remedy for repository failures, but only advise retrying a busy save."""
    return DecisionsUnavailable(command_failure.failure(exc), RETRY if isinstance(exc, DataRepoBusyError) else action)


def settled[T](shared: DataRepo, read: Callable[[], T]) -> T:
    """*read*, or, when it met unsettled state, why: a save in progress while a writer holds the lock, else read again.

    The second read runs while no OwlBear writer can start.
    """
    try:
        return read()
    except Unsettled as first:
        with ExitStack() as stack:
            try:
                quiet = stack.enter_context(shared.quiet())
            except OSError, ValueError:  # the lock cannot be probed (`DataRepoError` included): the read's own error
                raise first from None
            if not quiet:
                raise DecisionsUnavailable(IN_PROGRESS, SAVING) from first
            return read()
