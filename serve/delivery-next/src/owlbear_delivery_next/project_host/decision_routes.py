"""The Decisions page's API (TD-419 slice 5a): the project's and Global decisions, one entry, and the owner's actions.

Reads come from the data repository's files (`decision_store.load`), text through the snapshot's search index.
Every action is a `decision_store.save` and answers with its receipts; the owner's actions refuse a chat's call (its
``X-OwlBear-Use`` header): a chat records what the owner confirmed (in force at once, TD-450) or proposes a draft,
retires what he confirmed retiring, queues and records read-backs; only the page activates, promotes, records an
exception, resolves a conflict or ignores a read-back for now. ``where=owlbear`` reads and acts on OwlBear's own
decisions (owlbear-data's ``owlbear/`` folder) and Global, though OwlBear's repository is not a registered project
(TD-435); the machine host mounts the same routes for them, the folder fixed, for chats in OwlBear's workspace. The
list leads with the read-back queue of its scope (TD-427) and carries the scope's decisions recorded per week.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from owlbear_decisions import Origin, ReadBackKind, Scope, State
from owlbear_decisions.models import ID_PATTERN
from owlbear_delivery_next.change_contracts import decision_wording
from owlbear_delivery_next.project_host import (
    decision_history,
    decision_recovery_routes,
    decision_validation,
    exception_routes,
    lookup_routes,
)
from owlbear_delivery_next.state_store import (
    decision_actions,
    decision_batch,
    decision_cache,
    decision_completion,
    decision_origin,
    decision_store,
    read_backs,
)
from owlbear_delivery_next.state_store.decision_actions import Effect
from owlbear_delivery_next.state_store.store import StoreError

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_decisions import Entry
    from owlbear_delivery_next.local_system.data_repo import DataRepo
    from owlbear_delivery_next.state_store.decision_actions import Receipt
    from owlbear_delivery_next.state_store.decision_store import DataView
    from owlbear_delivery_next.state_store.store import Store

_log = logging.getLogger(__name__)
NO_SHARED = "No shared repository is set up, so there are no decisions; set one with `owlbear-next data PATH`"
OWNER_ONLY = "Only the owner does this, on the Decisions page; a chat proposes with record_decision"
UNCONFIRMED = "only the owner retires a decision: read the retirement back to him, then pass confirmed=true"
Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Statement = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
type Where = Literal["project", "global", "all", "owlbear"]
type ReadBack = Literal["", "none", "pending", "done"]
OWLBEAR = "owlbear"  # OwlBear's own folder in owlbear-data, shown beside Global without registering it (TD-435)
WEEKS = 8  # the Decisions page's growth table: the current week and the seven before
WEEK_COUNTS = (*(str(o) for o in Origin), "recorded", "in_force", "retired")


class Shown(BaseModel):
    """The revision of the decision the page or chat read; a later change refuses the action."""

    model_config = ConfigDict(extra="forbid")

    revision: Revision


class Redecide(Shown):
    """``redecide``: the owner confirmed he re-decides a `decided` decision; ``reason``: why the rule changes."""

    redecide: bool = False
    reason: Text = ""


class WithdrawBody(Redecide):
    """Why it no longer applies (``reason``, required); said in the commit and its rationale."""


class RetireBody(WithdrawBody):
    """A chat's withdrawal: ``confirmed`` says the owner confirmed retiring it there."""

    confirmed: bool = False


class CompletionBody(Shown):
    """The lead's exact finite-condition quote and proof, not another owner confirmation."""

    condition: Annotated[Text, Field(min_length=1)]
    evidence: Annotated[Text, Field(min_length=1)]


class Promotion(Shown):
    """Why the decision widens."""

    reason: Text = ""


class SuccessorBody(Redecide):
    """The owner's new rule: a successor that replaces the decision, or an exception to a Global one.

    Made on the page, it is his and confirmed today; ``confirmed`` says so and carries no words (TD-449).
    """

    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    statement: Statement
    rationale: Text = ""
    confirmed: bool = False


class ReplaceBody(SuccessorBody):
    """``effect``: the owner's mark, forbids existing behaviour or wording only; empty is unknown (TD-428)."""

    effect: Effect = ""


class ActivateBody(Redecide):
    """Activating a draft; ``effect`` marks a replacement as for `ReplaceBody`."""

    effect: Effect = ""


class KeepBody(BaseModel):
    """The revisions the page showed of the decision kept and of each competing successor, and why it stays."""

    model_config = ConfigDict(extra="forbid")

    revisions: dict[Annotated[str, StringConstraints(pattern=ID_PATTERN)], Revision] = Field(max_length=20)
    reason: Text = ""


class ReadBackBody(Shown):
    """``confirmed``: the owner confirmed the statement as it stands, read back to him; no answer is sent."""

    confirmed: bool = False


class CorrectBody(ReadBackBody):
    """``origin``: the lower origin the owner stated; ``reason``: why, in the shaper's words, never his."""

    origin: Literal["approved", "autonomous"]
    reason: Text = ""


class QueueBody(BaseModel):
    """Why the decision is read back again and how urgent, against the revision the caller read."""

    model_config = ConfigDict(extra="forbid")

    why: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    kind: ReadBackKind
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ProposalBody(BaseModel):
    """A chat's decision: in force at once when the owner confirmed it (``confirmed``), else a draft he activates.

    ``origin``: `approved` when he took its recommendation as shown, only ``confirmed``. ``scope``: its folder or
    Global. A replacement names the ``revision`` it read, the owner's re-decision (``redecide``), ``effect`` (TD-428).
    """

    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    topic: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""
    statement: Statement
    rationale: Text = ""
    confirmed: bool = False
    origin: Literal["decided", "approved"] = "decided"
    scope: Literal["here", "global"] = "here"
    replaces: Annotated[str, StringConstraints(pattern=f"{ID_PATTERN}|^$")] = ""
    revision: Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{64})?$")] = ""
    reason: Text = ""
    redecide: bool = False
    effect: Effect = ""


def owner(request: Request) -> None:
    """Refuse a chat tool's call: these writes are the owner's, made on the page."""
    if request.headers.get("x-owlbear-use", "").lower() == "chat":
        raise HTTPException(403, OWNER_ONLY)


def _row(view: DataView, entry: Entry) -> dict[str, Any]:
    d = entry.decision
    out = d.model_dump(mode="json", include={"id", "aliases", "title", "topic", "statement", "scope", "project"})
    out |= d.model_dump(mode="json", include={"change", "origin", "state", "conflict", "read_back", "inherited"})
    out |= d.model_dump(mode="json", include={"created_at"})
    found = view.snapshot.findings_for(d.id)
    return out | {"revision": d.revision, "active": view.snapshot.active(d.id), "findings": len(found)}


def _linked(view: DataView, entry: Entry) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Its links, then the links to it, each with the other decision's title and state when it is in view."""

    def named(link_type: str, other: str) -> dict[str, str]:
        found = view.snapshot.get(other)
        d = found.decision if found else None
        title, state, origin = (d.title, str(d.state), str(d.origin)) if d else ("not in this view", "", "")
        return {"type": link_type, "id": other, "title": title, "state": state, "origin": origin}

    out = [named(str(link.type), link.target) for link in entry.decision.links]
    into = [
        named(str(link.type), e.decision.id)
        for e in view.snapshot.entries
        for link in e.decision.links
        if link.target == entry.decision.id
    ]
    return out, into


def _shown(d: dict[str, Any], where: Where, state: str, read_back: ReadBack, *, retired: bool) -> bool:
    """Within the scope filter, and in the state asked for: by default every one but the retired ones."""
    scope = _within(d, where)
    kept = d["state"] == state if state else retired or d["state"] not in {str(s) for s in decision_actions.RETIRED}
    back = read_back in {"", d["read_back"]} or (read_back == "done" and d["read_back"] not in {"none", "pending"})
    return scope and kept and back


def _within(d: dict[str, Any], where: Where) -> bool:
    """Whether the decision lies in the scope filter; OwlBear's view holds OwlBear's decisions and Global ones."""
    return where in {"all", OWLBEAR} or (d["scope"] == "global") == (where == "global")


def _now() -> datetime:
    return datetime.now(UTC)


def _weeks(view: DataView, where: Where) -> list[dict[str, Any]]:
    """The scope's decisions recorded in each of the last `WEEKS` calendar weeks (Monday to Sunday, UTC), newest first.

    Every decision within the scope filter counts, whatever the list's other filters say: by its origin as stored,
    as still in force, or as no longer in force (retired); a draft counts as recorded only.
    """
    today = _now().astimezone(UTC).date()
    monday = today - timedelta(days=today.weekday())
    rows = {
        start: {"week": start.isoformat(), **dict.fromkeys(WEEK_COUNTS, 0)}
        for start in (monday - timedelta(weeks=n) for n in range(WEEKS))
    }
    for entry in view.snapshot.entries:
        d = entry.decision
        day = d.created_at.astimezone(UTC).date()
        row = rows.get(day - timedelta(days=day.weekday()))
        if row is None or not _within({"scope": str(d.scope)}, where):
            continue
        row[str(d.origin)] += 1
        row["recorded"] += 1
        if d.state is State.IN_FORCE:
            row["in_force"] += 1
        elif d.state in decision_actions.RETIRED:
            row["retired"] += 1
    return list(rows.values())


def _receipts(work: Callable[[], list[Receipt]]) -> dict[str, Any]:
    try:
        done = work()
    except decision_actions.Refused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except decision_store.DecisionsUnavailable as exc:
        _log.warning("decisions unavailable: %s (%s)", exc, exc.action)
        raise HTTPException(409, f"{exc} ({exc.action})") from exc
    except decision_wording.WordingError as exc:
        raise HTTPException(409, f"{exc}; nothing was saved: confirm its full wording") from exc
    for r in [r for r in done if r.notice]:  # a refused or partial save: the host log keeps it whole
        _log.warning("decision %s %s: %s", r.id, "saved" if r.saved else "not saved", r.notice)
    return {"receipts": [asdict(r) for r in done], "saved": bool(done) and all(r.saved for r in done)}


def _view(shared: DataRepo | None, project: str) -> DataView:
    try:
        return decision_store.load(shared, project)
    except decision_store.DecisionsUnavailable as exc:
        raise HTTPException(409, f"{exc} ({exc.action})") from exc


def _queue(store: Store | None, view: DataView, where: Where) -> list[dict[str, Any]]:
    """The read-backs waiting in the scope filter, in queue order."""
    ignored = read_backs.marks(store)["ignored"]
    items = [read_backs.item(q, ignored) for q in read_backs.waiting(store, view)]
    return [i for i in items if _within(i, where)]


def scoped(where: Where = "all") -> str:
    """OwlBear's folder for ``where=owlbear`` (TD-435), else empty: the host's own project."""
    return OWLBEAR if where == OWLBEAR else ""


In = Annotated[str, Depends(scoped)]  # the project folder a call reads and acts in
# `decision_batch.ADMIT_BY`; a chat learns of it from its contract's `admit_by`, like `chat_contract.HEADER` unlisted
AdmitBy = Annotated[float | None, Header(alias="x-owlbear-admit-by", include_in_schema=False)]


type Shared = Callable[[], DataRepo | None]
type At = Callable[[str], str]  # the folder a call acts in: OwlBear's for ``where=owlbear``, else the router's own


def pinning(store: Store, decision_id: str) -> list[dict[str, Any]]:
    """List unfinished Changes whose baseline pins this decision, and whether it applies to them."""
    found = []
    for slug in store.slugs():
        try:
            c = store.read(slug)
        except StoreError:
            continue
        if c.finished_at:
            continue
        pin = c.decisions_baseline
        if pin and decision_id in pin.revisions:
            found.append({
                "slug": slug, "handle": c.handle, "title": c.brief.title, "step": str(c.step.kind),
                "applies": decision_id in pin.said, "revision": pin.revisions[decision_id],
            })  # fmt: skip
    return found


def project(store: Store) -> APIRouter:
    """A project host's routes over its store's folder."""
    return router(lambda: store.shared, lambda: store.name, store)  # Settings may rename the folder


def router(shared: Shared, folder: Callable[[], str], store: Store | None = None) -> APIRouter:
    """The decision routes over the view of the folder *folder* names at each call; the caller adds the token check.

    Without a project *store* (OwlBear's own decisions on the machine host) ignored read-backs and the Changes
    pinning a decision are left out.
    """
    routes = APIRouter(route_class=decision_validation.Quiet)
    mine: list[Any] = [Depends(owner)]

    def at(scope: str) -> str:
        return scope or folder()

    routes.include_router(decision_recovery_routes.router(shared, mine))  # before /decisions/{decision_id}

    @routes.get("/decisions")
    def listed(  # noqa: PLR0913 - the page's filters
        *,
        where: Where = "all",
        text: Annotated[str, Query(max_length=200)] = "",
        topic: Annotated[str, Query(max_length=80)] = "",
        origin: Annotated[str, Query(max_length=16)] = "",
        state: Annotated[str, Query(max_length=16)] = "",
        read_back: ReadBack = "",
        retired: bool = False,
    ) -> dict[str, Any]:
        if (data := shared()) is None:
            return {"available": False, "reason": NO_SHARED, "decisions": []}
        project = at(scoped(where))
        try:
            view = decision_store.load(data, project)
            ids = decision_cache.search(view.snapshot, text, include_retired=True) if text.strip() else None
        except StoreError as exc:
            return {"available": False, "reason": f"{exc} ({exc.action})", "decisions": []}
        rows = [_row(view, e) for e in view.snapshot.entries if ids is None or e.decision.id in ids]
        topics = sorted({e.decision.topic for e in view.snapshot.entries if e.decision.topic})
        kept = [
            r
            for r in rows
            if _shown(r, where, state, read_back, retired=retired) and topic in {"", r["topic"]}
            and origin in {"", r["origin"]}
        ]  # fmt: skip
        return {
            "available": True, "project": project, "commit": view.commit, "topics": topics,
            "states": [str(s) for s in State], "total": len(view.snapshot.entries), "decisions": kept,
            "queue": _queue(store, view, where), "weeks": _weeks(view, where),
        }  # fmt: skip

    @routes.get("/decisions/{decision_id}")
    def one(decision_id: str, project: In) -> dict[str, Any]:
        data = shared()
        view = _view(data, at(project))
        entry = view.snapshot.get(decision_id)
        if entry is None:
            raise HTTPException(404, "no such decision in this project's view")
        d, (links, linked_from) = entry.decision, _linked(view, entry)
        more = d.model_dump(mode="json", include={"rationale", "consequences", "actor", "source"})
        problems = [{"rule": f.rule, "message": f.message} for f in view.snapshot.findings_for(d.id)]
        rivals = [r.model_dump(mode="json", include={"id", "title"}) | {"revision": r.revision}
                  for r in decision_actions.rivals(view, d, data)]  # fmt: skip
        try:
            redecide = d.state is State.DRAFT and decision_actions.redecision(data, view, d)
        except decision_store.DecisionsUnavailable as exc:
            raise HTTPException(409, f"{exc} ({exc.action})") from exc
        return _row(view, entry) | more | {
            "links": links,
            "linked_from": linked_from, "problems": problems, "history": decision_history.read(data, entry),
            "changes": pinning(store, d.id) if store else [], "rivals": rivals, "redecide": redecide,
        }  # fmt: skip

    _owner_routes(routes, shared, at, mine)
    if store is not None:
        _ignore_route(routes, store, at, mine)
        routes.include_router(exception_routes.router(store))
    _shared_routes(routes, shared, at)
    routes.include_router(lookup_routes.router(shared, folder, store))
    return routes


def _confirmed(body: SuccessorBody) -> None:
    """A successor is the owner's confirmed rule (`decided`, read back today); an unconfirmed one is refused."""
    if not body.confirmed:
        raise HTTPException(422, decision_actions.NOT_CONFIRMED)


def _owner_routes(routes: APIRouter, shared: Shared, at: At, mine: list[Any]) -> None:
    """The owner's actions; a chat's call is refused."""
    act = decision_actions

    @routes.post("/decisions/{decision_id}/replace", dependencies=mine)
    def replace(decision_id: str, body: ReplaceBody, project: In) -> dict[str, Any]:
        _confirmed(body)
        return _receipts(lambda: act.replace(
            shared(), at(project), decision_id, body.revision, title=body.title, statement=body.statement,
            rationale=body.rationale, reason=body.reason, redecided=body.redecide,
            effect=body.effect,
        ))  # fmt: skip

    @routes.post("/decisions/{decision_id}/withdraw", dependencies=mine)
    def withdraw(decision_id: str, body: WithdrawBody, project: In) -> dict[str, Any]:
        return _receipts(lambda: act.withdraw(
            shared(), at(project), decision_id, body.revision, reason=body.reason,
            redecided=body.redecide))  # fmt: skip

    @routes.post("/decisions/{decision_id}/activate", dependencies=mine)
    def activate(decision_id: str, body: ActivateBody, project: In) -> dict[str, Any]:
        return _receipts(lambda: act.activate(
            shared(), at(project), decision_id, body.revision, reason=body.reason,
            redecided=body.redecide, effect=body.effect))  # fmt: skip

    @routes.post("/decisions/{decision_id}/promote", dependencies=mine)
    def promote(decision_id: str, body: Promotion, project: In) -> dict[str, Any]:
        return _receipts(lambda: act.promote(
            shared(), at(project), decision_id, body.revision, reason=body.reason))  # fmt: skip

    @routes.post("/decisions/{decision_id}/exception", dependencies=mine)
    def exception(decision_id: str, body: SuccessorBody, project: In) -> dict[str, Any]:
        _confirmed(body)
        return _receipts(lambda: act.exception(
            shared(), at(project), decision_id, body.revision, title=body.title, statement=body.statement,
            rationale=body.rationale,
        ))  # fmt: skip

    @routes.post("/decisions/{decision_id}/keep", dependencies=mine)
    def keep(decision_id: str, body: KeepBody, project: In) -> dict[str, Any]:
        return _receipts(lambda: act.keep(
            shared(), at(project), decision_id, body.revisions, reason=body.reason))  # fmt: skip


def _ignore_route(routes: APIRouter, store: Store, at: At, mine: list[Any]) -> None:
    """The owner's "ignore for now", marked in the project's store (TD-427)."""

    @routes.post("/decisions/{decision_id}/ignore-read-back", dependencies=mine)
    def ignore(decision_id: str, body: Shown, project: In) -> dict[str, Any]:
        try:
            return read_backs.ignore(store, at(project), decision_id, body.revision)
        except decision_actions.Refused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except decision_store.DecisionsUnavailable as exc:
            raise HTTPException(409, f"{exc} ({exc.action})") from exc


def _shared_routes(routes: APIRouter, shared: Shared, at: At) -> None:
    """What a chat may do as well as the page: record or propose, retire, queue a read-back and record one."""

    @routes.post("/decisions/propose")
    def propose(body: ProposalBody, project: In, admit_by: AdmitBy = None) -> dict[str, Any]:
        scope = Scope.GLOBAL if body.scope == "global" else Scope.PROJECT
        with decision_batch.ADMIT_BY.set(admit_by):  # a chat's deadline for the save to start; the page sends none
            return _receipts(lambda: decision_actions.propose(
                shared(), at(project), title=body.title, topic=body.topic, statement=body.statement,
                reason=body.reason, rationale=body.rationale, confirmed=body.confirmed, replaces=body.replaces,
                scope=scope, revision=body.revision, redecided=body.redecide, effect=body.effect,
                origin=Origin(body.origin),
            ))  # fmt: skip

    @routes.post("/decisions/{decision_id}/retire")
    def retire(decision_id: str, body: RetireBody, project: In) -> dict[str, Any]:
        if not body.confirmed:
            raise HTTPException(422, UNCONFIRMED)
        return _receipts(lambda: decision_actions.withdraw(
            shared(), at(project), decision_id, body.revision, reason=body.reason, redecided=body.redecide,
        ))  # fmt: skip

    @routes.post("/decisions/{decision_id}/complete")
    def complete(decision_id: str, body: CompletionBody, project: In) -> dict[str, Any]:
        proof = decision_completion.Proof(body.condition, body.evidence)
        return _receipts(lambda: decision_completion.complete(shared(), at(project), decision_id, body.revision, proof))

    @routes.post("/decisions/{decision_id}/queue-read-back")
    def queue_read_back(decision_id: str, body: QueueBody, project: In) -> dict[str, Any]:
        return _receipts(lambda: decision_actions.queue_read_back(
            shared(), at(project), decision_id, why=body.why, kind=body.kind, revision=body.revision))  # fmt: skip

    @routes.post("/decisions/{decision_id}/read-back")
    def read_back(decision_id: str, body: ReadBackBody, request: Request, project: In) -> dict[str, Any]:
        by = "chat" if request.headers.get("x-owlbear-use", "").lower() == "chat" else "owner"
        return _receipts(lambda: decision_actions.read_back(
            shared(), at(project), decision_id, body.revision, confirmed=body.confirmed, by=by))  # fmt: skip

    @routes.post("/decisions/{decision_id}/correct-origin")
    def correct_origin(decision_id: str, body: CorrectBody, request: Request, project: In) -> dict[str, Any]:
        by = "chat" if request.headers.get("x-owlbear-use", "").lower() == "chat" else "owner"
        return _receipts(lambda: decision_origin.correct_origin(
            shared(), at(project), decision_id, body.revision, origin=Origin(body.origin), reason=body.reason,
            confirmed=body.confirmed, by=by))  # fmt: skip
