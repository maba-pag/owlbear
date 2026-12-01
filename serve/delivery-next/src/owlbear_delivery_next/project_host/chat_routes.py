"""The host's reads for shaping chats: drafts, challenge and capture progress, and decisions in force."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_flow import brief_rounds, brief_snapshot, shaping_capture
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.state_store import decision_store, identities
from owlbear_delivery_next.workflow_steps import decisions_gate, lookup

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.change_contracts.visual_records import ShapingCapture
    from owlbear_delivery_next.state_store.store import Store

INLINE = 4 * 1024 * 1024  # bytes of one picture the chat gets inline; a larger one it opens on the Changes page


def brief(change: Change) -> dict[str, Any]:
    """The Change's current brief as the chat saved it, problem, decisions and non-goals included, to read back."""
    out = brief_snapshot.draft(change)
    out |= {"version": change.brief.version, "states": out["visual"]}
    # a candidate the owner adopts in chat, such as a merged Change's follow-up; the rest went their path (TD-185)
    shown = {"field", "key", "remove", "old", "new", "why", "path", "actions", "steps", "covers", "visual", "served",
             "question"}  # fmt: skip
    proposed = [i.model_dump(mode="json", include=shown) | {"verdict": a.verdict or "not judged"}
                for a in change.amendments if a.state == "recorded" for i in a.items]  # fmt: skip
    out |= {"challenge": brief_rounds.status(change)}  # TD-221: the brief challenge's findings by ID
    return out | {"proposed_wording": proposed}


def capture(c: Change, folder: Path) -> dict[str, Any]:
    """The draft's shaping capture (D-01M61V2GR0C6JV2R6KJ0WR4PNB): running, or its pictures and findings.

    Each state's picture at the first width comes in base64, none when over `INLINE` or missing; findings come whole.
    """
    b, s, out = c.brief, c.shaped, {"version": c.brief.version}
    if not shaping_capture.needed(b):
        return out | {"running": False, "needed": False}
    if shaping_capture.waiting(c) or s is None or s.result is None:
        return out | (
            {"running": True}
            if shaping_capture.owed(c)
            else {"running": False, "states": [], "findings": [shaping_capture.UNAVAILABLE]}
        )
    r, states = s.result, []
    width = r.widths[0] if r.widths else 0
    held = {p.name: p for p in folder.iterdir() if p.is_file()} if folder.is_dir() else {}  # the folder's own files
    for v in b.visual:
        name = f"{v.name}-{width}.png"
        data = held[name].read_bytes() if name in r.files and name in held else b""
        shown = base64.b64encode(data).decode() if data and len(data) <= INLINE else None
        states.append({"name": v.name, "width": width, "bytes": len(data), "png": shown})
    return out | {"running": False, "head": r.head, "at": r.at.isoformat(), "states": states, "findings": r.findings}


def contract() -> dict[str, Any]:
    """The chat contracts this host serves, and that it refuses a chat's save past its deadline (`admit_by`, #846)."""
    return {"supported": sorted(chat_contract.SUPPORTED), "admit_by": True}


def decisions(store: Store, change: Change | None) -> dict[str, list[dict[str, str]]]:
    """The project and Global decisions in force, with the named Change's own: its brief's and those of its work."""
    if store.shared is None:
        return {"decisions_in_force": []}
    try:
        view = decision_store.load(store.shared, store.name)
    except decision_store.DecisionsUnavailable as exc:
        raise HTTPException(409, chat_contract.DECISIONS_UNREADABLE + failure(exc)) from exc
    found = decisions_gate.in_force(view.snapshot, change)
    if why := decisions_gate.unreadable(found):
        raise HTTPException(409, why)
    if change is not None:
        found += lookup.own(change, store.name, found)
    return {"decisions_in_force": [lookup.row(d, "") for d in found]}


def router(store: Store, read: Callable[[str], Change], folder: Callable[[str, ShapingCapture], Path]) -> APIRouter:
    """Project-local status reads for shaping chats, answered from the host's state.

    *folder* is where a Change's ended shaping capture keeps its pictures.
    """
    routes = APIRouter()

    @routes.get("/chat/decisions")
    def chat_decisions(change: str = "") -> dict[str, list[dict[str, str]]]:
        slug = identities.handles(store).get(change) if change else None
        if change and slug is None:
            raise HTTPException(422, f"change: {change} is not a Change here - use a handle from show_status")
        return decisions(store, read(slug) if slug else None)

    @routes.get("/chat/brief/{slug}")
    def chat_brief(slug: str) -> dict[str, Any]:
        return brief(read(slug))

    @routes.get("/chat/challenge/{slug}")
    def chat_challenge(
        slug: str,
        version: Annotated[int, Query(ge=0)],
        number: Annotated[int | None, Query(ge=0, alias="round")] = None,
    ) -> dict[str, Any]:
        c = read(slug)
        if version != c.brief.version:
            raise HTTPException(409, f"brief v{version} is not the current draft v{c.brief.version}")
        status = brief_rounds.status(c)
        if not status["round"]:
            raise HTTPException(409, f"no read has been requested for brief v{version}")
        if number is not None and number != status["round"]:
            raise HTTPException(409, f"round {number} is not the current read of brief v{version}")
        if c.stop and c.stop.reason.startswith(chat_contract.DECISIONS_UNREADABLE):
            return status | {"running": False, "approvable": False, "next": c.stop.reason}
        return status

    @routes.get("/chat/capture/{slug}")
    def chat_capture(slug: str) -> dict[str, Any]:
        c = read(slug)  # one of the store's own Changes: its folder comes from the record
        return capture(c, folder(c.slug, c.shaped) if c.shaped and c.shaped.result else Path())

    routes.add_api_route("/chat/contract", contract, methods=["GET"])
    return routes
