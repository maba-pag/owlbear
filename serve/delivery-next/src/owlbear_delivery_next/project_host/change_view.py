"""The Changes list's status row, and what only a selected Change shows: its exception verdicts and its tool use."""

from __future__ import annotations

import functools
import subprocess
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter
from owlbear_quality import ledger
from owlbear_quality.inspect import added

from owlbear_delivery_next.change_flow import exception_gate, loop, quality, worktree
from owlbear_delivery_next.change_flow.progress import progress
from owlbear_delivery_next.change_flow.status import card, told, unloadable, unloadable_told
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.project_host import release_look, stop_routes
from owlbear_delivery_next.state_store import spend_ledger, tool_metrics
from owlbear_delivery_next.state_store.store import HANDLE, StoreError
from owlbear_delivery_next.workflow_steps import approvals, handover, held

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from owlbear_quality.inspect import Addition

    from owlbear_delivery_next.change_contracts.models import Change, Question
    from owlbear_delivery_next.change_flow.status import Activity
    from owlbear_delivery_next.state_store.store import Store


def row(store: Store, c: Change, act: Activity, now: datetime, *, page: bool = False) -> dict[str, Any]:
    """The status row of a loaded Change, as the list and its detail both show it; *act* holds its events.

    With *page*, ``reading`` holds the parts the Changes page reads in their order (``Told.parts``); a chat's row
    never has them.
    """
    return _row(store, c, act, now, view="detail" if page else "chat")


def _row(
    store: Store, c: Change, act: Activity, now: datetime, *, view: Literal["chat", "detail", "list"]
) -> dict[str, Any]:
    """`row` for a chat, the detail or the list; only the list's row holds ``waiting`` (`summary`)."""
    page = view != "chat"
    slug, tool = c.slug, store.now(c.slug)
    s, said = told(c, act, now, tool)
    if (kept := handover.kept(c, s.line)) != s.line and c.outcome:  # a pause replaced the hand-over's wait
        extra = c.outcome.reason
        said = replace(said, why=extra) if not said.why else replace(said, happened=f"{said.happened} · {extra}")
    s = replace(s, line=kept)
    out = {"slug": slug, "handle": c.handle, "step": c.step.kind, **asdict(s)}
    if page:
        out["reading"] = said.parts() | _overlaps(store, c)
        if first := stop_routes.settings_first(c, store, said.record):
            out["reading"]["settings"] = first
    out["title"] = c.brief.title
    out |= card(c, act, now, tool, waiting_since=said.since if view == "list" else None)
    out["progress"] = asdict(progress(c))
    out["spend"] = c.spend.model_dump()
    out["pullback"] = c.pullback.model_dump(mode="json") if c.pullback else None
    out["release_look"] = release_look.shown(store, c)
    return out


def _overlaps(store: Store, c: Change) -> dict[str, list[str]]:
    """The page's overlap lines, each other Change named by its handle, only while both can still collide.

    A finished or abandoned Change shows none; an overlap is hidden when every Change its recorded other names,
    by handle or slug, is finished. One recorded by its slug gets the handle its record holds, else its slug,
    labelled as one. The shared ``overlaps`` keeps what was recorded.
    """
    if not c.overlaps or _done(c):
        return {}
    finished = _finished(store)

    def named(other: str) -> str:
        return other if HANDLE.fullmatch(other) else store.raw_handle(other) or f"slug: {other}"

    lines = [
        f"overlaps with {named(o.other)}: {', '.join(o.paths[:5])}"
        for o in c.overlaps
        if not (states := finished.get(o.other)) or not all(states)
    ]
    return {"overlaps": lines} if lines else {}


def _done(c: Change) -> bool:
    return bool(c.finished_at or c.intent.abandoned_at)


def _finished(store: Store) -> dict[str, list[bool]]:
    """Whether each Change of the store is finished, under its slug and its handle; one that cannot be read is not."""
    out: dict[str, list[bool]] = {}
    for slug in store.slugs():
        try:
            o = store.read(slug)
            handle, done = o.handle, _done(o)
        except StoreError:
            handle, done = store.raw_handle(slug), False
        for name in {slug, handle or slug}:
            out.setdefault(name, []).append(done)
    return out


def summary(store: Store, slug: str, act: Activity, now: datetime, *, chat: bool = False) -> dict[str, Any]:
    """One Change's row in the list; its tool use only for a *chat*: a page reads that apart (`router`).

    The open question is the list's own: the detail holds it in full. A page's row also
    holds what the page reads (`row`), an unloadable one there the handle its record still names, else None, and
    ``waiting``: how long the owner has waited, where the status records when his wait began.
    """
    page = not chat
    try:
        c = store.read(slug)
    except StoreError as exc:
        stop = exc.stop(now).model_copy(update={"reason": failure(exc)})
        out = {"slug": slug, **asdict(unloadable(stop))}
        if page:
            out["reading"] = unloadable_told(stop).parts() | {"handle": store.raw_handle(slug)}
        return out
    out = _row(store, c, act, now, view="list" if page else "chat")
    if chat:
        out["tool_use"] = tool_use(store, slug)
    if q := loop.open_question(c):
        out["question"] = _question(store, c, q)
    return out


def _question(store: Store, c: Change, q: Question) -> dict[str, Any]:
    """The open *q* in the order a chat relays it; one saved before headlines keeps its single text."""
    offered, where = held.offered(store, c, q), "chat" if loop.ordinary(q) else "changes-page"
    qid = f"{c.handle or c.slug}.{q.id}"
    if not q.headline:
        options = [o.model_dump(include={"id", "label"}) for o in offered]
        return {"id": qid, "text": q.text, "cause": q.cause, "options": options, "answer_in": where}
    return {
        "id": qid,
        "headline": q.headline,
        "parts": [p.model_dump() for p in q.parts],
        "options": [{"id": o.id, "label": o.short or o.label, "effect": o.effect} for o in offered],
        "details": approvals.details(q),
        "cause": q.cause,
        "answer_in": where,
    }


def tool_use(store: Store, slug: str) -> dict[str, Any]:
    """A Change's tool use, derived from the spend ledger: a chat's rows hold it, a page reads it by its own route."""
    return tool_metrics.of_change(spend_ledger.Where.of(store).clone, slug).model_dump()


def router(store: Store, read: Callable[[str], Change]) -> APIRouter:
    """What a Change's page reads apart from its detail, whose every refresh would wait for it.

    GET /changes/{slug}/tool-use: the tool use it shows with its details.
    """
    routes = APIRouter()

    @routes.get("/changes/{slug}/tool-use")
    def shown_tool_use(slug: str) -> dict[str, Any]:
        read(slug)  # 404 for no such Change
        return tool_use(store, slug)

    return routes


@functools.lru_cache(maxsize=32)
def _added(root: Path, base: str, head: str) -> list[Addition]:
    """What two commits add never changes, and the page asks every few seconds: read each pair once."""
    return added(quality.git, root, base, head)


def shown_suppressions(store: Store, c: Change) -> dict[str, Any]:
    """The detail's added suppressions, or why they could not be read.

    Only the selected Change's detail shows them: on the list, Git and the verdict ledger's lock for every row on
    every refresh kept the Changes page from answering.
    """
    try:
        return {"suppressions": suppressions(store, c)}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"suppressions_fault": failure(exc)}


def suppressions(store: Store, c: Change) -> list[dict[str, str]]:
    """Current added copies or the recorded verdicts when the worktree is gone."""
    if not c.names.worktree or not (root := Path(c.names.worktree)).exists():
        return [
            {key: row.get(key, "") for key in ("place", "directive", "verdict", "reason", "by")}
            for row in ledger.counting_scope(store.root, c.slug)
        ]
    if not c.names.target:
        return []
    head = worktree.head(root)
    target = worktree.tracking(root, c.names.target)
    base = worktree.git(root, "merge-base", target, head).strip()
    found = []
    additions = _added(root, base, head)
    verdicts = ledger.current(store.root) if additions else {}  # one lock for all copies, not one per copy
    for addition in additions:
        rows = exception_gate.ordered([v for v in verdicts.get(addition.identity, []) if v["for"] == c.slug])
        for n, place in enumerate(addition.places[: addition.count]):
            row = rows[n] if n < len(rows) else {}
            found.append(
                {
                    "place": f"{place.path}:{place.line}",
                    "directive": place.directive,
                    "verdict": row.get("verdict", "not judged"),
                    "reason": row.get("reason", "No verdict has been given for this Change."),
                    "by": row.get("by", ""),
                }
            )
    return found
