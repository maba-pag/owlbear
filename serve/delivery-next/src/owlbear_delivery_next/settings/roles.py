"""Model and reasoning effort per session role (TD-27): the role of each session, its defaults, the settings table."""

from __future__ import annotations

from typing import TYPE_CHECKING, get_args

from pydantic import ValidationError

from owlbear_delivery_next.change_contracts.models import Effort, Role, StepKind
from owlbear_delivery_next.change_contracts.profile_record import RoleModel
from owlbear_delivery_next.change_contracts.user_config import UserConfig
from owlbear_delivery_next.settings.config import ROLES

if TYPE_CHECKING:
    from owlbear_delivery_next.settings.config import Settings

EFFORTS: tuple[str, ...] = get_args(Effort.__value__)
SESSIONS: dict[str, Role] = {
    StepKind.PLAN: "planner",
    StepKind.BUILD: "builder",
    StepKind.CHECK: "preparer",
    "check-proposal": "preparer",
    StepKind.REVIEW: "reviewer",  # task and final review
    "visual-review": "reviewer",
    "design-review": "design-judge",
    "plan-challenge": "challenger",
    "brief-challenge": "challenger",
    "amendment-prepare": "shaper",  # a brief amendment's exact candidate (TD-185)
    "amendment-revise": "shaper",  # that candidate revised for its challenge's findings
    "amendment-challenge": "challenger",  # its independent verdict (TD-185)
    "amendment-reconsider": "challenger",  # an amendment finding the owner sent back with a note (TD-193)
    "memory-curation": "curator",  # one memory folder's automatic curation (item 5 slice 4)
    "decision-pick": "picker",  # historical spend and step records only
    "clarification-check": "picker",  # an owner's clarification against the approved brief (TD-461)
    "question-admission": "picker",  # exact executable options and checked recommendations (#1063)
    "exception-judgment": "quality-judge",
}


def chosen(settings: Settings, session: str) -> RoleModel:
    """The effective model, effort and context tier for a session kind or reviewer label."""
    agent = settings.agent(SESSIONS[session])
    return RoleModel(model=agent.model, effort=agent.effort, context=agent.context)


def user_config(settings: Settings) -> UserConfig:
    """The user-config switches a step's session runs with."""
    return UserConfig(
        instructions=settings.load_user_instructions,
        skills=settings.load_user_skills,
        memory=settings.load_user_memory,
    )


def limit(settings: Settings, session: str) -> float:
    """Seconds one session of this kind or reviewer label may run in total, from the resolved settings (TD-286)."""
    return settings.agent(SESSIONS[session]).minutes * 60.0


def subagents(settings: Settings, session: str) -> bool:
    """Whether a session of this kind or reviewer label may start built-in subagents (TD-374, TD-376)."""
    return settings.agent(SESSIONS[session]).subagents


def parse(text: str) -> tuple[Role, RoleModel]:
    """``ROLE=MODEL:EFFORT``.

    Raises:
        ValueError: Unknown role, or a model and effort :class:`RoleModel` refuses.
    """
    role, _, rest = text.partition("=")
    model, _, effort = rest.rpartition(":")
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}, got {role!r}")  # noqa: EM102, TRY003
    try:
        return role, RoleModel(model=model.strip(), effort=effort)
    except ValidationError as exc:
        why = "; ".join(e["msg"] for e in exc.errors())
        msg = f"expected ROLE=MODEL:EFFORT with effort one of {', '.join(EFFORTS)}, got {text!r}: {why}"
        raise ValueError(msg) from exc


def table(settings: Settings) -> str:
    """The effective role table, marking values set in the global or project settings."""
    lines = ["Models"]
    for role, agent in settings.agents.items():
        set_in = sorted({settings.sources[f"agents.{role}.{f}"] for f in ("model", "effort")} - {"default"})
        lines.append(f"  {role}: {agent.model} effort {agent.effort}{f' ({"/".join(set_in)})' if set_in else ''}")
    return "\n".join(lines)
