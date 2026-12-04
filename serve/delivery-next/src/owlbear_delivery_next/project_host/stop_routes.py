"""The owner clears a stop he resolved, and Delivery reruns its step (#754); a chat can't."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from owlbear_delivery_next.change_contracts.failures import SETTINGS_UNSET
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


def _wait(block: work_block.Block) -> str | None:
    """Why no work may start for want of settings, this machine's included (D-01M61SBWK4VE4MNTD35TR0VPS8), or None."""
    if block.reason:
        return f"The settings can't be read ({block.reason}); fix them on the Settings page to run the step again"
    if missing := block.keys:
        more = " and others" if missing[1:] else ""
        return f"Settings unset: {missing[0]}{more}; fill them in on the Settings page to run the step again"
    return None


def unset(store: Store) -> str | None:
    """The words for the settings in force now, or None."""
    return _wait(work_block.of_store(store))


def shown(c: Change, store: Store) -> dict[str, Any] | None:
    """The stop the owner may clear and why its rerun waits on the settings, or None.

    ``unset`` is the words; ``settings`` holds the count of unset settings and the reason they can't be read, from the
    same read, so the page can say how many are unset without their keys. ``first``: what the stop asks before its
    action, empty where it names nothing apart. ``passes``: the step the rerun leads to runs while Delivery is paused,
    as the host decides it (`status.passes`), the Change's own pause aside.
    """
    if clearable(c):
        return None
    block = work_block.of_store(store)
    now = datetime.now(UTC)
    rerun = loop.fold(c, [Recovery(at=now, action=c.stop.action, stop_at=c.stop.at)], now)
    rerun.intent.paused_at = None
    return c.stop.model_dump(mode="json", include={"reason", "action", "at"}) | {
        "first": c.stop.first,
        "unset": _wait(block),
        "settings": {"count": len(block.keys), "reason": block.reason},
        "passes": passes(rerun, now),
    }


def settings_first(c: Change, store: Store, record: str) -> dict[str, Any] | None:
    """The settings that withhold the shown stop's rerun, which the page names first; None when none do.

    ``count`` and ``reason`` as in `shown`; ``said``: the stop, saved with one reason before its explanation was held
    apart, is the settings stop whose reason already says to set them.
    """
    if record != "stop" or clearable(c):
        return None
    block = work_block.of_store(store)
    if _wait(block) is None:
        return None
    said = not c.stop.explanation and (c.outcome.cause or "").endswith(f":{SETTINGS_UNSET}")
    return {"count": len(block.keys), "reason": block.reason, "said": said}


def offered(c: Change, recovery: dict[str, Any] | None, record: str) -> str | None:
    """What the shown stop *record* (``Told.record``) offers the owner, given its *recovery* (`shown`); None for none.

    ``rerun`` or ``another-round`` (the plan challenge's extra round) clears ``c.stop``; ``settings``: that rerun
    waits on the settings; ``inventory`` and ``liveness`` offer no rerun; ``usage-gate``: its question's rerun.
    """
    if record != "stop":
        return {"gate": "usage-gate", "blocked": "liveness"}.get(record)
    if recovery is not None:
        if recovery["unset"]:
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
                if why := clearable(c) or unset(store):
                    raise HTTPException(409, why)
                if (c.stop.action, c.stop.at) != (body.action, body.at):
                    raise HTTPException(409, "The stop changed since the page showed it; reload")
                store.put_inbox(slug, Recovery(at=datetime.now(UTC), action=body.action, stop_at=body.at))
        except (LockHeldError, StoreError) as exc:
            raise HTTPException(409, f"change: {exc}; try again") from exc
        wake()
        return {"accepted": "recovery"}

    return routes
