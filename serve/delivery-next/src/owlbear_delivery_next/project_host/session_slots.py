"""Session slots for Delivery steps.

A step's agent sessions are reserved before its runner launches and given back once its processes are confirmed
gone. A step reserves none when it never starts an agent session (publish, follow, merge, cleanup);
up to the project's limit for a visual check that captures and judges (its judges
run in waves of the grant); up to four for a step that runs round one of a brief's or a plan's challenge, whose four
reviewers run in waves of the grant too; else one. The grant is written with the runner's record, so a restarted
machine host counts it again before granting anything.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_flow import challenge_reviewers, shaping_capture
from owlbear_delivery_next.state_store.store import StoreError
from owlbear_delivery_next.workflow_steps import check, clarification, handover

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change, Step
    from owlbear_delivery_next.project_host.host import Host

NO_AGENT = frozenset({StepKind.PUBLISH, StepKind.FOLLOW, StepKind.MERGE, StepKind.CLEANUP})
ALL = 1_000  # as many as the project's limit and the machine's free slots allow


def wanted(c: Change, step: Step | None) -> int:
    """The sessions a runner for *step* may run at once: 0 without an agent, all its judges may use, else 1.

    A step that runs round one of a brief's or a plan's challenge gets one for each of its reviewers. A not-served
    check's hand-over runs none, unless a clarification is due: an agent checks it first.
    """
    if step is None:
        return 0
    if c.amending is not None:  # TD-185: its sessions run before the stopped step, whichever step it is
        return 1
    if shaping_capture.owed(c):
        return 0  # the draft's capture runs no agent, and its runner does nothing else
    if step.kind in NO_AGENT or (handover.person(c) and clarification.due(c) is None):
        return 0  # a not-served check is handed over with no agent; a due clarification is checked by one first
    return ALL if check.capturing(c) else challenge_reviewers.at_once(c, step)


def project(host: Host) -> str:
    """The project's key among the machine's slots: its id on the machine host, else its store."""
    return host.record.project or str(host.store.root)


def limit(host: Host) -> int:
    """The project's sessions at once; 1 while its settings do not read, which stops its runners anyway.

    While no layer sets it, none: code ships no defaults, and the Settings page shows it unset (2026-10-23).
    """
    try:
        return host.store.settings().sessions or 0
    except StoreError:
        return 1


def reserve(host: Host, slug: str) -> int | None:
    """The sessions *slug*'s runner may run at once, reserved now; None while it waits for its turn."""
    want = host.wants.pop(slug, 1)
    granted = host.slots.take(project(host), slug, want, limit(host)) if want else 0
    if want and not granted:
        host.asked.add(slug)  # its wait is shown, and kept, once the pass ends
        return None
    return granted


def release(host: Host, slug: str) -> None:
    """Give back what *slug*'s ended runner held."""
    host.slots.give(project(host), slug)


def join(host: Host) -> None:
    """Take part in the machine's slots: be woken for a free slot, and hold again what live runners reserved."""
    host.slots.waker(project(host), host.wake.set)
    host.slots.restore(project(host), {s: r.sessions for s in host.store.slugs() if (r := host.runner(s))})


def leave(host: Host) -> None:
    """A stopped project waits for nothing; what its runners hold stays counted until it loads again."""
    host.slots.leave(project(host))


def waiting(host: Host, slug: str) -> str:
    """How full the slots are, while *slug* waits for one; else empty."""
    if slug not in host.waiting:
        return ""
    used, total, mine = host.slots.counts(project(host))
    try:
        unset = host.store.settings().sessions is None
    except StoreError:
        unset = False
    said = " (sessions at once is unset: set it on the Settings page)" if unset else ""
    return f"this machine {used} of {total}, this project {mine} of {limit(host)}{said}"
