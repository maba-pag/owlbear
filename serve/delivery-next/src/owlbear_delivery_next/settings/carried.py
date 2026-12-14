"""Settings values for the demo home and tests; resolution never reads them as defaults."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.profile_record import RoleModel
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy
from owlbear_delivery_next.settings.config import Agent, GlobalLayer, MachineValues

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Role

MODELS: dict[Role, RoleModel] = {
    "planner": RoleModel(model="claude-opus-5.5", effort="high"),
    "builder": RoleModel(model="claude-opus-5.5", effort="medium"),
    "reviewer": RoleModel(model="gpt-6.1-sol", effort="xhigh"),
    "challenger": RoleModel(model="gpt-6.1-sol", effort="high"),
    "design-judge": RoleModel(model="claude-opus-5.5", effort="high"),
    "preparer": RoleModel(model="claude-haiku-5.5", effort="low"),
    "shaper": RoleModel(model="claude-opus-5.5", effort="medium"),
    "picker": RoleModel(model="gpt-6.1-sol", effort="medium"),
    "curator": RoleModel(model="gpt-6.1-sol", effort="high"),
}
MINUTES: dict[Role, int] = {
    "planner": 30, "builder": 40, "reviewer": 20, "challenger": 20, "design-judge": 20, "preparer": 30,
    "shaper": 40, "picker": 10, "curator": 20,
}  # fmt: skip
MACHINE = MachineValues(
    channel="minor", update_when_idle=True, update_while_paused=True, curate_after_merge="on", curate_when_idle="on",
    sessions=4,
)  # fmt: skip


def layer() -> GlobalLayer:
    """The built-in values as a complete Global layer."""
    rounds = RoundPolicy(max_rounds=3, max_findings=10, last_round_at=4, ask_owner_at=7).model_dump()
    agents = {
        role: Agent(
            model=rm.model, effort=rm.effort, context=rm.context, minutes=MINUTES[role], subagents=True, **rounds,
        )
        for role, rm in MODELS.items()
    }  # fmt: skip
    return GlobalLayer(
        agents=agents, widths=[1280, 1920, 2400], design_failures="ask", pr_labels=[], pr_marker=True, sessions=2,
        curator_threshold=95,
    )  # fmt: skip
