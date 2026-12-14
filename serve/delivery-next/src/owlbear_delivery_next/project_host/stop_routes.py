"""The owner clears a stop he resolved, and Delivery reruns its step (#754); a chat can't."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from owlbear_delivery_next.change_contracts.inbox import Recovery
from owlbear_delivery_next.change_contracts.models import Exit, Record
from owlbear_delivery_next.change_flow import asking, delivery_target, loop, plan_rounds
from owlbear_delivery_next.change_flow.status import passes
from owlbear_delivery_next.project_host import runner_end
from owlbear_delivery_next.state_store import work_block
from owlbear_delivery_next.state_store.store import LockHeldError, StoreError

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Store


class RecoveryBody(Record):
    """The stop the page showed: its action and when it stopped."""

    action: str
    at: datetime


def clearable(c: Change) -> str | None:
    """Why the owner can't clear *c*'s stop, or None when he can."""
    if c.finished_at:
        return "This Change has finished"
    if not (c.stop and c.outcome and c.outcome.exit == Exit.STOP):
        return "This Change is not stopped"
    if delivery_target.held(c):  # never on a real path today: a wrong merge is asked, and clearing it would deliver
        return "This stop ends only when you abandon or pause the Change; answer its question"
    if runner_end.unverified(c):
        return "This stop clears itself once the host sees none of the step's processes"
    if asking.inventory_stop(c):
        return "An unchanged rerun cannot resolve this stop. Pause or abandon the Change"
    return None


def recovery_wait(reason: str) -> str:
    """How to repair a read failure to run the step again."""
    return f"The settings can't be read ({reason}); fix them on the Settings page to run the step again"


def shown(c: Change, store: Store) -> dict[str, Any] | None:
    """An owner-clearable stop, its current settings fault and whether the rerun can pass a Delivery pause."""
    if clearable(c):
        return None
    reason = work_block.of_store(store)
    now = datetime.now(UTC)
    rerun = loop.fold(c, [Recovery(at=now, action=c.stop.action, stop_at=c.stop.at)], now)
    rerun.intent.paused_at = None
    return c.stop.model_dump(mode="json", include={"reason", "action", "at", "first"}) | {
        "settings": {"reason": reason},
        "passes": passes(rerun, now),
    }


def settings_first(c: Change, store: Store, record: str) -> dict[str, str] | None:
    """The current settings fault that withholds the shown stop's rerun, if any."""
    if record != "stop" or clearable(c):
        return None
    return {"reason": reason} if (reason := work_block.of_store(store)) else None


def offered(c: Change, recovery: dict[str, Any] | None, record: str) -> str | None:
    """What the shown stop *record* (``Told.record``) offers the owner, given its *recovery* (`shown`); None for none.

    ``rerun`` or ``another-round`` (the plan challenge's extra round) clears ``c.stop``; ``settings``: that rerun
    waits on the settings; ``inventory`` and ``liveness`` offer no rerun; ``usage-gate``: its question's rerun.
    """
    if record != "stop":
        return {"gate": "usage-gate", "blocked": "liveness"}.get(record)
    if recovery is not None:
        if recovery["settings"]["reason"]:
            return "settings"
        return "another-round" if recovery["action"] == plan_rounds.ANOTHER else "rerun"
    if runner_end.unverified(c):
        return "liveness"
    return "inventory" if asking.inventory_stop(c) else None


def _owner(request: Request) -> None:
    if request.headers.get("x-owlbear-use", "").lower() == "chat":
        raise HTTPException(403, "Only the owner clears a stop, on the Changes page")


def router(store: Store, read: Callable[[str], Change], wake: Callable[[], None]) -> APIRouter:
    """The recovery route; *read* is the API's Change reader, *wake* starts the host's next pass."""
    routes = APIRouter()

    @routes.post("/changes/{slug}/recovery", dependencies=[Depends(_owner)])
    def recovery(slug: str, body: RecoveryBody) -> dict[str, str]:
        read(slug)
        try:  # under the lock no pass can stop the Change again between the check and the queueing
            with store.lock(slug):
                c = store.read(slug)
                if why := clearable(c):
                    raise HTTPException(409, why)
                if reason := work_block.of_store(store):
                    raise HTTPException(409, recovery_wait(reason))
                if (c.stop.action, c.stop.at) != (body.action, body.at):
                    raise HTTPException(409, "The stop changed since the page showed it; reload")
                store.put_inbox(slug, Recovery(at=datetime.now(UTC), action=body.action, stop_at=body.at))
        except (LockHeldError, StoreError) as exc:
            raise HTTPException(409, f"change: {exc}; try again") from exc
        wake()
        return {"accepted": "recovery"}

    return routes
