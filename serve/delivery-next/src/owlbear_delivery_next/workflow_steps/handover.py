"""A person check with no served app: handed over as saved for the Change worktree's commit, nothing launched (#1364).

Such a check needs no recipe, preview, test copy or agent: the runner hands it over and the host keeps the hand-over
current while the owner checks it in his editor, terminal or desktop app.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import evidence
from owlbear_delivery_next.change_contracts.models import Exit, HandOver, StepKind, Waiting
from owlbear_delivery_next.change_flow import loop, worktree
from owlbear_delivery_next.local_system.git_files import git_common_dir
from owlbear_delivery_next.workflow_steps import check, sessions

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change, PersonCheck
    from owlbear_delivery_next.state_store.store import Lock, Store


def person(c: Change) -> PersonCheck | None:
    """The current step's person check when it has no served app; never the visual check."""
    if c.step.kind != StepKind.CHECK:
        return None
    return next((p for p in c.checks if p.id == c.step.task and not p.served), None)


def waiting(c: Change) -> PersonCheck | None:
    """The not-served check the Change actively waits on for the owner's result; None while anything else holds it.

    As for a served check's environment, no result settles past an open amendment or an owner-only gate.
    """
    p, o = person(c), c.outcome
    waits = o is not None and (o.exit, o.waiting, o.who) == (Exit.PENDING, Waiting.PERSON_CHECK, "you")
    if p is None or not waits or c.finished_at or c.amending is not None or loop.owner_gated(c):
        return None
    return p


def shown(c: Change) -> str | None:
    """The commit the waiting hand-over shows while the worktree's HEAD is still at it; None otherwise."""
    p, h = waiting(c), c.handover
    root = Path(c.names.worktree)
    if not (p and h and h.check == p.id and c.names.worktree and root.is_dir()):
        return None
    return h.commit if worktree.head(root) == h.commit else None


def kept(c: Change, line: str) -> str:
    """The status *line*, with the waiting hand-over's worktree and commit when another status (a pause) replaced it.

    His result form stays open while the hand-over waits, so the line keeps what he checks.
    """
    o = c.outcome
    if waiting(c) is None or o is None or o.reason in line:
        return line
    return f"{line} · {o.reason}"


def answered(c: Change) -> bool:
    """Whether the owner's result on the waiting not-served check holds for its current inputs: the host settles it."""
    p = waiting(c)
    a = p.answer if p else None
    if not (p and a and a.inputs):
        return False
    return evidence.check_valid(a.inputs, evidence.check_inputs(c, p, check.fingerprints(c, p)))


def settled(c: Change, now: datetime) -> Change:
    """The host's pass: his result on the waiting not-served check, settled while it holds; else *c* unchanged."""
    return check.settle(c, now, check.declared(c)) if c.env is None and answered(c) else c


def pending(c: Change, p: PersonCheck, root: Path) -> loop.StepResult:
    """Hand *p* over at *root*'s HEAD, kept on *c*; with what changed when it asks again after an earlier answer."""
    head = worktree.head(root)
    c.handover = HandOver(check=p.id, commit=head)
    reason = f"{p.id} in your editor, terminal or desktop app · worktree {root} · commit {head}{check.again(c, p)}"
    return loop.StepResult(exit=Exit.PENDING, waiting=Waiting.PERSON_CHECK, who="you", reason=reason)


def handed(store: Store, lock: Lock, c: Change, repo: Path) -> bool:
    """The runner's hand-over of a not-served check, before any recipe, preparation or agent; whether it ran."""
    p = person(c)
    if p is None:
        return False
    if not (c.names.worktree and Path(c.names.worktree).is_dir()):
        where = worktree.ensure(repo, git_common_dir(repo), c.slug, c.names.branch, c.names.target)
        c.names.worktree = str(where)
    now = datetime.now(UTC)
    result = pending(c, p, Path(c.names.worktree))
    event = {"event": "step", "at": now.isoformat(timespec="seconds"), "kind": StepKind.CHECK, "exit": result.exit}
    store.log(lock, c.slug, event | {"reason": result.reason})
    store.write(lock, loop.apply(c, result, now))
    sessions.out(json.dumps(event | {"reason": result.reason}, default=str))
    return True


def current(c: Change, now: datetime) -> Change:
    """The host's pass: a waiting hand-over shows the worktree's commit now; one no longer waited on is forgotten."""
    o, p = c.outcome, person(c)
    waits = o is not None and (o.exit, o.waiting, o.who) == (Exit.PENDING, Waiting.PERSON_CHECK, "you")
    if not (p and waits and c.env is None):
        c.handover = None
        return c
    root = Path(c.names.worktree)
    if not (c.names.worktree and root.is_dir()):
        return c
    was = c.handover
    result = pending(c, p, root)
    if (was, o.reason) == (c.handover, result.reason):
        return c
    return loop.apply(c, result, now)
