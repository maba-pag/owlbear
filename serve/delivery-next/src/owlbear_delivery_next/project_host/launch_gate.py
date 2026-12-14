"""Runner and check environment launch restrictions for stale code or unreadable settings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.local_system import codebase
from owlbear_delivery_next.state_store import work_block

if TYPE_CHECKING:
    from owlbear_delivery_next.project_host.host import Host

RESTART = "Delivery's code changed since the host started; restart the host"


def stale(h: Host) -> bool:
    """Whether the package differs from what this host loaded, or cannot be read; checked again on every launch."""
    code = h.code()
    if code.startswith(codebase.UNREADABLE):
        reason = f"Delivery's code cannot be read: {code.removeprefix(codebase.UNREADABLE)}"
    else:
        reason = RESTART if code != h.record.code else None
    if reason != h.refused:
        h.say(f"no runner starts: {reason}" if reason else "Delivery's code is as loaded; runners start again")
        h.refused = reason
    return reason is not None


def blocked(h: Host) -> bool:
    """Read settings now and log any change in whether they can be read."""
    why = work_block.of_store(h.store) or None
    if why != h.settings_fault:
        h.say(f"no work starts: {work_block.text(why)}" if why else "the settings can be read; work starts again")
        h.settings_fault = why
    return why is not None
