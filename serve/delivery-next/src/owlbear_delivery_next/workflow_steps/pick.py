"""The shared picker session for clarification checks and worker question admission."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.settings import roles

if TYPE_CHECKING:
    from pathlib import Path

    from owlbear_delivery_next.settings.config import Settings


def config(  # noqa: PLR0913 - one picker session's settings, place, message, journal and job
    settings: Settings,
    at: Path,
    session: str,
    said: str,
    journal: sdk_adapter.Journal,
    *,
    submit: tools.Spec,
    job: str,
) -> sdk_adapter.Session:
    """A picker session in the empty folder *at* on the picker's role: read-only, its only tool its result.

    *submit* and *job* name the judgement on the picker's role, such as a clarification's check.
    """
    role = roles.chosen(settings, job)
    return sdk_adapter.Session(
        kind=StepKind.REVIEW, worktree=at, session_id=session, message=said, fresh=said, resume=False,
        policy=Policy(at, write=False), observe=lambda: tools.Worktree("", ""), checks=(),
        submit=submit, model=role.model, effort=role.effort, context=role.context,
        limit=roles.limit(settings, job), role=tools.PICKER, job=job, journal=journal,
        user=roles.user_config(settings),
    )  # fmt: skip
