"""The brief's and the plan's versions on the Change page: each one's state and the challenges that read it.

A version is blue while its challenge runs, red while a finding of its challenge waits for the owner, orange when its
latest full challenge raised findings or did not accept a rejection, green when that challenge was clean, and grey
when no challenge read it. A rejections-only check is no challenge: it shows under the version and changes no colour.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.round_records import PLAN, RECHECK
from owlbear_delivery_next.change_flow import brief_rounds, plan_rounds

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.change_contracts.round_records import RoundLoop, Verdict

WORDS = {
    "running": "challenge running",
    "waits": "waits for you",
    "findings": "findings",
    "clean": "clean",
    "unreviewed": "not challenged",
}
_PLAN_MODES = frozenset({plan_rounds.CHALLENGE, plan_rounds.RECONSIDER, RECHECK})


def _attempts(lp: RoundLoop | None, subject: str) -> list[RoundLoop]:
    """The loop's attempts of *subject* in order: replaced task loops in a plan's history are no plan challenges."""
    return [*(x for x in lp.history if x.subject == subject), lp] if lp else []


def _label(v: Verdict, attempt: int, *, many: bool) -> str:
    of = f" of attempt {attempt}" if many else ""
    return f"Rejections checked after challenge {v.round}{of}" if v.recheck else f"Challenge {v.round}{of}"


def _versions(attempts: list[RoundLoop], current: int, *, running: int, waits: int) -> dict:
    """Versions 1 to *current*, with the plan challenge rounds that read each."""
    read = [(x, v) for x in attempts for v in x.verdicts]
    out = []
    for n in range(1, current + 1):
        mine = [(x, v) for x, v in read if v.version == n]
        full = [(x, v) for x, v in mine if not v.recheck]
        if n == running:
            state = "running"
        elif n == waits:
            state = "waits"
        elif full:
            x, v = full[-1]
            state = "findings" if v.upheld or any(f.raised == v.round for f in x.findings) else "clean"
        else:
            state = "unreviewed"
        many = len(attempts) > 1
        out.append({
            "n": n, "state": state, "word": WORDS[state], "current": n == current, "approved": False, "actions": [],
            "challenges": [_label(v, x.attempt, many=many) for x, v in mine],
        })  # fmt: skip
    return {"versions": out}


def brief(c: Change) -> dict:
    """The brief's versions, each with its state, the challenges that read it, and the current one's actions."""
    b, read = c.brief, c.brief_read
    approved = {b.approved_version, *(a.version for a in b.approved)}
    result = []
    for n in range(1, b.version + 1):
        complete = [v for v in read.verdicts if v.version == n] if read else []
        found = [f for f in read.findings if complete and f.raised == complete[-1].round] if read else []
        state = "unreviewed"
        if n == b.requested and brief_rounds.shaped(c):
            state = "running"
        elif complete:
            if n == b.version and any(f.owner for f in brief_rounds.addressing(c)):
                state = "waits"
            else:
                state = "findings" if found or complete[-1].upheld else "clean"
        can_offer = n == b.version and n not in approved and brief_rounds.shaped(c)
        result.append(
            {
                "n": n,
                "state": state,
                "word": WORDS[state],
                "current": n == b.version,
                "approved": n in approved,
                "actions": ["approve"] if can_offer else [],
                "challenges": [f"Brief challenge, round {v.round}: read brief v{n}" for v in complete],
            }
        )
    return {"versions": result}


def plan(c: Change) -> dict:
    """The plan's versions, each with its state and the challenges that read it; the page offers no action on them."""
    if c.plan is None:
        return {"versions": []}
    attempts = _attempts(c.loops.get(PLAN), PLAN)
    n = c.plan.version
    running = n if c.step.kind == StepKind.PLAN and c.step.mode in _PLAN_MODES else 0  # its loop may not exist yet
    asks = plan_rounds.first(c) or plan_rounds.due(c) or plan_rounds.owned_open(c)
    waits = n if plan_rounds.current(c) and asks else 0
    return _versions(attempts, n, running=running, waits=waits)
