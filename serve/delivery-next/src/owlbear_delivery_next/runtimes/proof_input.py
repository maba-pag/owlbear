"""Proof feasibility for brief and plan challenges and their planner."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_flow.amend_apply import NOT_SERVED

if TYPE_CHECKING:
    from collections.abc import Sequence

    from owlbear_delivery_next.change_contracts.models import PersonCheck

CONTEXT = (
    "Delivery sessions execute the installed runtime, not this Change's branch code. No worker can run a real "
    "Delivery or Copilot session of its own: no check may touch live data or OwlBear's live home and stores, and an "
    "isolated home has no Copilot sign-in. A task's check runs in the builder's shell under the owner's account, "
    "with that shell's tools and its GitHub CLI sign-in, so a check may read from GitHub. Judge a check in that "
    "environment, not by a trial under another home or without that sign-in. For each criterion, verify an "
    "executable witness at its claimed boundary with the runtime, authentication and isolated data actually "
    "available. A nominal command, a fixture or a later ordinary Delivery session does not prove a real Delivery "
    "session on changed branch runtime code. A feasible approved person-only check supplies its stated criterion "
    "coverage without a Delivery task. If no available proof covers it, the criterion and its timing need the "
    "owner's choice of a person check or a look after release, not a workaround that widens these boundaries."
)
AMENDMENT = (
    "A criterion with no executable witness under these constraints and no feasible approved person-only check "
    "covering it needs a brief amendment, not "
    "another task: report_wrong_premise stage brief with that criterion in amendment, the proposed "
    "change and evidence. A repairable tool or setup defect that leaves acceptance unchanged is "
    "stage setup, never a reason to weaken the brief."
)


def person_checks(checks: Sequence[PersonCheck]) -> list[str]:
    """The owner checks' proof, operation and criterion coverage for shaping and planning."""
    return [person_check(p.id, p.criteria, p.expect, p.steps, mark=marks(served=p.served)) for p in checks]


def marks(*, visual: bool | None = None, served: bool = True) -> str:
    """A check's visual mark when needed, and that it has no served app."""
    return ("" if visual is None else f"; visual check: {'yes' if visual else 'no'}") + ("" if served else NOT_SERVED)


def person_check(key: str, criteria: Sequence[str], expect: str, steps: Sequence[str], *, mark: str = "") -> str:
    """Render a check's proof and operation, with its *mark* from ``marks``."""
    head = f"- {key}: covers {', '.join(criteria) or 'all criteria'}{mark}; expect {' '.join(expect.split())}"
    return head + "".join(f"\n  - {' '.join(s.split())}" for s in steps)
