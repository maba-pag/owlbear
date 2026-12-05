"""Status-view HTTP API of the host app: Changes, answers, check results and brief approval (D4 §3.2, §3.6)."""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
import sqlite3
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from owlbear_delivery_next.change_contracts import chat_contract, evidence, failures
from owlbear_delivery_next.change_contracts.inbox import (
    AnswerItem,
    CheckResult,
    ConsentItem,
    IntentItem,
    PullItem,
    RestartItem,
    WithdrawItem,
)
from owlbear_delivery_next.change_contracts.models import Change, ErrorKind, Exit, PersonCheck, Waiting
from owlbear_delivery_next.change_flow import loop, moves, rebuilds, round_flow, round_marks, versions
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.project_host import (
    amendment_routes,
    answers,
    audit_routes,
    backlog_routes,
    brief_routes,
    brief_view,
    change_view,
    chat_routes,
    config_routes,
    decision_routes,
    memory_routes,
    pages,
    project_notes,
    release_look,
    screenshots,
    session_slots,
    stop_routes,
    token_guard,
)
from owlbear_delivery_next.project_host.admission import admitted
from owlbear_delivery_next.project_host.change_view import row, shown_suppressions, summary
from owlbear_delivery_next.project_host.launches import Launches, Refused
from owlbear_delivery_next.runtimes import chat_contact, readiness, spend_logs
from owlbear_delivery_next.runtimes.vscode_adapter import open_chat
from owlbear_delivery_next.runtimes.window_files import HARNESS
from owlbear_delivery_next.settings.config import SettingsUnset
from owlbear_delivery_next.state_store import spend_ledger, watch_reports, work_block
from owlbear_delivery_next.state_store.briefs import save_brief, save_visual
from owlbear_delivery_next.state_store.database import DIAGNOSTIC_EVENTS
from owlbear_delivery_next.state_store.store import StoreError
from owlbear_delivery_next.workflow_steps import approvals, captures, check, decision, handover, held, visual

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.inbox import InboxItem
    from owlbear_delivery_next.change_contracts.models import Inputs
    from owlbear_delivery_next.project_host.host import Host, HostRecord
    from owlbear_delivery_next.project_host.launches import Ended
    from owlbear_delivery_next.runtimes.vscode_contract import Outcome
    from owlbear_delivery_next.settings.config import Effective
    from owlbear_delivery_next.state_store.store import Store

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
START_PROMPT = "Start a new Delivery Change: use the owlbear-change-shaping skill to shape a brief with me."
CAPTURE = (  # D-01M61V2GR0C6JV2R6KJ0WR4PNB: the expectations are written against the current pages
    "Delivery now captures the target's current pages: call await_capture (change {change}) and write each state's "
    "expectation against its pictures with the owner, then save again. "
)
PICKER_NOTE = (  # the owner's typed messages run on the picker, not on the role's model (TD-277)
    '\n\nBegin your first message or question to the owner with this line: "Messages you type here run on this '
    "chat's model picker: set it to {model} at {effort} effort.\""
)
SHAPER_MODE = readiness.SHAPER.removesuffix(".agent.md")  # `code chat -m` keeps the shaper for typed messages
LAUNCH_GAP = 5.0  # seconds after a new-Change launch ends before the next may start


class Body(BaseModel):
    """Strict request body."""

    model_config = ConfigDict(extra="forbid")


class CheckBody(Body):
    """Pass or fail of the person-only check that is waiting, with a note."""

    check: str = Field(max_length=64)
    passed: bool
    note: str = Field(default="", max_length=2000)
    inputs: str | None = Field(pattern=r"^[0-9a-f]{64}$")  # the check's snapshot; None: the page showed no token


class ConsentBody(Body):
    """Consent to merge one exact head; void once the PR head differs."""

    head: str = Field(pattern=r"^[0-9a-f]{40}$")


class IntentBody(Body):
    """Pause, resume, abandon or request a change to the approved brief."""

    intent: Literal["pause", "resume", "abandon", "change"]
    text: str = Field(default="", max_length=500)


def link(rec: HostRecord | None) -> str | None:
    """The Changes-page URL with its token, on the record's project under the machine host (TD-242); else None."""
    if not (rec and rec.token):
        return None
    return f"{rec.url}{f'?project={rec.project}' if rec.project else ''}#token={rec.token}"


def fixed_page(html: str) -> Callable[[], HTMLResponse]:
    """A page handler without parameters, so no request can change what it serves."""

    def page() -> HTMLResponse:
        return HTMLResponse(html)

    return page


def snapshot(inputs: Inputs, person: PersonCheck, commit: str = "") -> str:
    """Opaque fingerprint of one check's inputs and shown instructions; a relaunch leaves it unchanged.

    A not-served check's hand-over binds the *commit* it shows as well.
    """
    shown = inputs.model_dump_json() + person.model_dump_json(include={"steps", "expect"}) + commit
    return hashlib.sha256(shown.encode()).hexdigest()


def result_token(c: Change, person: PersonCheck, inputs: Inputs) -> str | None:
    """The check's result token; a waiting hand-over's binds its shown commit and is None while live HEAD differs."""
    p = handover.waiting(c)
    if p is None or p.id != person.id:
        return snapshot(inputs, person)
    commit = handover.shown(c)
    return snapshot(inputs, person, commit) if commit else None


def person_check(c: Change, p: PersonCheck, *, inputs: Inputs | None, waiting: bool) -> dict[str, Any]:
    """A check as shown; a pass with unmatched or unavailable current inputs counts as open (None)."""
    a = p.answer
    held = bool(inputs is not None and a and a.passed and a.inputs and evidence.check_valid(a.inputs, inputs))
    return {
        "id": p.id,
        "steps": p.steps,
        "expect": p.expect,
        "passed": True if held else (False if a and a.passed is False else None),
        "waiting": waiting,
        "url": check.url(c.env) if c.env and c.env.check == p.id and c.env.ready_at else None,
        "inputs": result_token(c, p, inputs) if inputs is not None else None,
    }


def offer(c: Change, events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The merge dialog: the latest offer while the Change waits for consent to merge its exact head."""
    o = c.outcome
    if not (o and o.exit == Exit.ASK and o.cause == loop.CONSENT):
        return None
    last = next((e for e in reversed(events) if e.get("event") == "merge-offer"), None)
    return last and last | {"diff": f"{last['url']}/files"}


def display_prefs(store: Store) -> tuple[dict[str, bool | None], str | None]:
    """The merge and branch preferences the page shows, None where unset; an unreadable layer is a reported fault."""
    try:
        prefs = store.settings().prefs
    except StoreError as exc:
        return {"asks_merge": None, "deletes_branch": None}, str(exc)
    return {"asks_merge": prefs.ask_before_merge, "deletes_branch": prefs.delete_remote_branch}, None


def watcher(store: Store, slug: str) -> dict[str, Any]:
    """The Change's watcher list: its newest reports, their counts and whether the Spotter watches (None: unknown)."""
    try:
        switch = store.settings().spotter.switch
    except StoreError:
        switch = None
    on = None if switch is None else switch == "on"
    return {"on": on, "reports": watch_reports.reports(store.db, slug)} | watch_reports.counts(store.db, slug)


def new_chat(
    repo: Path,
    shaper: Effective,
    prompt: str = START_PROMPT,
    start: Callable[[Path, Effective, str], tuple[Outcome, str]] = open_chat,
) -> dict[str, str]:
    """Open the shaping chat in *repo*'s window on the shaper role (TD-83): its launch's ending state."""
    out, warning = start(repo, shaper, prompt)
    if out.end == "started":
        ending = {"state": "open"}
        if out.session and out.chat:
            try:
                sid = chat_contact.default_sdk_session(out.session, out.chat)
            except (sqlite3.Error, ValueError, chat_contact.ChatError) as exc:
                warning = "\n".join(filter(None, (warning, f"Shaping spend was not registered: {failure(exc)}")))
            else:
                spend_ledger.started(f"shaping:{sid}", sid, agent="shaper", job=spend_logs.SHAPING,
                                     model=shaper.model, before={})  # fmt: skip
    else:
        why = f"the Copilot chat did not start ({out.end}: {out.detail})"
        if out.end == "unbound":  # the window opened a Local chat: it reads the harness key only when it starts
            why += (
                f"; if a Local chat opened, set {HARNESS} to true in .vscode/settings.json (`owlbear-next setup` "
                "offers it), reload the window (Developer: Reload Window) and try again"
            )
        ending = {"state": "failed", "reason": f"{why}; run this in {repo}"}
    return ending | ({"warning": warning} if warning else {})


def create_app(  # noqa: C901, PLR0915 - one closure per route; seams the tests replace
    store: Store,
    token: str,
    host: Host | None,
    *,
    launch: Callable[[Path, Effective, str], dict[str, str]] = new_chat,
    which: Callable[[str], str | None] = shutil.which,
) -> FastAPI:
    """Return the host's app: its pages without data, and a guarded API under ``/api/next``."""
    app = FastAPI(title="OwlBear Delivery", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(Exception, token_guard.uncaught)
    expected = f"Bearer {token}".encode()
    launches = Launches(LAUNCH_GAP, time.monotonic)

    @app.middleware("http")
    async def local_only(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.headers.get("host", "").rsplit(":", 1)[0] not in LOCAL_HOSTS:  # DNS rebinding
            return JSONResponse({"detail": "host not allowed"}, status_code=403)
        sent = request.headers.get(chat_contract.HEADER)
        if not chat_contract.served(sent, request.headers.get(chat_contract.USE)):
            return JSONResponse(chat_contract.refusal(sent or ""), status_code=409)
        return await call_next(request)

    def auth(request: Request) -> None:
        token_guard.admit(request, expected)

    def read(slug: str) -> Change:
        if not SLUG.fullmatch(slug) or slug not in store.slugs():
            raise HTTPException(404, "no such Change")
        try:
            return store.read(slug)
        except StoreError as exc:
            raise HTTPException(409, failure(exc)) from exc

    def put(slug: str, item: InboxItem) -> dict[str, str]:
        if not isinstance(item, AnswerItem):
            store.put_inbox(slug, item)
        elif why := store.put_answer(slug, item):
            raise HTTPException(409, why)
        host.wake.set()
        return {"accepted": item.kind}

    def save(body: object, *, visual: bool = False) -> tuple[int, dict[str, Any]]:
        write = save_visual if visual else save_brief
        code, out = write(store, body)
        if code == 200:  # noqa: PLR2004 - HTTP OK
            host.wake.set()  # a version saved after its loop ended gets its challenge's start time at once (#986)
            out["next"] = (
                (CAPTURE.format(change=out["change"]) if out.get("capturing") else "")
                + f"Once the draft is ready, ask for its challenge with challenge_brief (change {out['change']}, "
                f"version {out['version']}); the owner approves it in the Changes page after: {link(host.record)}"
            )
        return code, out

    pages.assets(app)
    for path, html in pages.pages().items():
        app.add_api_route(path, fixed_page(html), methods=["GET"], response_class=HTMLResponse)

    def by_hand(prompt: str) -> str:
        # `code chat` opens the chat on the folder it runs in, and two projects can share a Change's handle
        return f"cd {shlex.quote(str(host.repo))} && {shlex.join(['code', 'chat', '-m', SHAPER_MODE, prompt])}"

    def start_chat(prompt: str, done: Ended | None = None) -> dict[str, Any]:
        """Open the shaping chat for ``prompt`` in the background, else say why and, unless work waits, the command."""
        if why := work_block.of_store(store).text():
            return {"started": False, "reason": why}
        try:
            shaper = store.settings().agent("shaper")
        except (SettingsUnset, StoreError) as exc:  # unset or broken just after the check
            return {"started": False, "reason": str(exc)}
        prompt += PICKER_NOTE.format(model=shaper.model, effort=shaper.effort)
        command = by_hand(prompt)
        if not which("code"):
            return {"started": False, "command": command, "reason": f"`code` is not on PATH; run this in {host.repo}"}

        def open_in_project() -> dict[str, str]:
            with spend_ledger.at(spend_ledger.Where.of(store, host.repo)):
                return launch(host.repo, shaper, prompt)

        try:
            with admitted(host):
                if why := work_block.of_store(store).text():  # again under the lock: unset while it waited for it
                    return {"started": False, "reason": why}
                started = launches.start(open_in_project, command, done)
                return {"started": True, "launch": started}
        except Refused as exc:
            raise HTTPException(exc.status, exc.text) from exc

    router = APIRouter(prefix="/api/next", dependencies=[Depends(auth)])

    @router.post("/briefs")
    async def brief(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = ""
        code, out = save(body)
        return JSONResponse(out, status_code=code)

    @router.post("/briefs/visual")
    async def brief_visual(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = ""
        code, out = save(body, visual=True)
        return JSONResponse(out, status_code=code)

    @router.get("/changes")
    def changes(request: Request) -> list[dict[str, Any]]:
        chat = request.headers.get(chat_contract.HEADER)  # a chat's status holds each Change's tool use; no page does
        with store.db.read():  # one hold of the database's fence for every row's reads
            return [
                summary(store, slug, host.activity(slug), datetime.now(UTC), chat=chat is not None)
                for slug in store.slugs()
            ]

    router.add_api_route("/project", project_notes.reader(store, host), methods=["GET"])

    @router.post("/new-change")
    def new_change() -> dict[str, Any]:
        return start_chat(START_PROMPT)

    @router.get("/new-change/{launch_id}")
    def new_change_state(launch_id: str) -> dict[str, Any]:
        if (state := launches.state(launch_id)) is None:
            raise HTTPException(404, "no such launch")
        return state

    @router.get("/changes/{slug}")
    def detail(slug: str) -> dict[str, Any]:
        c = read(slug)
        o = c.outcome
        act = host.activity(slug)  # read once: it holds the Change's events
        events = list(act.events)
        merge = offer(c, events)
        q = loop.open_question(c) if not merge else None
        q = q.model_copy(update={"options": held.offered(store, c, q)}) if q else None
        out = row(store, c, act, datetime.now(UTC), page=True)
        reading = out["reading"]
        # a usage gate this reading shows with its evidence held apart: its details show once, in the stop notice
        apart = reading.get("record") == "gate" and reading.get("apart") and reading.get("evidence")
        said = {"id", "text", "headline", "parts", "cause", "options"} | (set() if apart else {"details"})
        shown = q and (q.model_dump(mode="json", include=said) | answers.shown(q, events) | approvals.presentation(q))
        waiting = o and o.exit == Exit.PENDING and o.waiting == Waiting.PERSON_CHECK and o.who == "you"
        unread = q and q.cause == failures.cause_key(ErrorKind.STATE, q.step, failures.READ_ONLY_UNREAD)
        checks = [
            person_check(
                c,
                p,
                inputs=None if unread else evidence.check_inputs(c, p, check.fingerprints(c, p)),
                waiting=bool(waiting and c.step.task == p.id),
            )
            for p in c.checks
        ]
        prefs, fault = display_prefs(store)
        recovery = stop_routes.shown(c, store)
        if offered := stop_routes.offered(c, recovery, reading.get("record", "")):
            reading["offered"] = offered
        if recovery and reading.get("record") == "blocked":  # the rerun clears the earlier stop, not the blocker
            recovery["earlier"] = True
        return (
            out
            | shown_suppressions(store, c)
            | {
                "brief": brief_view.shown(store, c),
                "criteria": [k.model_dump() for k in c.brief.criteria],
                "plan": [t.model_dump() for t in c.plan.tasks] if c.plan else [],
                "plan_versions": versions.plan(c),
                "open_task": t.id if (t := moves.open_task(c)) else None,  # a repair part runs before later tasks
                "handled": [
                    h.model_dump(mode="json", include={"item", "kind", "url", "how", "text", "resolved", "at"})
                    for h in c.handled
                ],
                "question": shown,
                "retry": rebuilds.shown(c, q),  # TD-217: the plan tasks beside the final review's retry question
                "rounds": round_marks.shown(c),  # TD-217: each loop's round markers, details and what is left
                "checks": checks,
                "pr": c.names.pr,
                "target": c.names.target,
                "asks_merge": prefs["asks_merge"],  # None while unset: the page asks the owner
                "deletes_branch": prefs["deletes_branch"],
                "settings_fault": fault,  # set while a layer is unreadable: the page says so, nothing is assumed
                "paused": c.intent.paused_at is not None,
                "finished": c.finished_at is not None,
                "merge": merge,
                "consent": c.consent.model_dump(mode="json") if c.consent else None,
                "fixes": [f"fix Change {e['fix']} drafted" for e in events if e.get("event") == "fix-drafted"],
                "visual": c.visual.model_dump(mode="json") if c.visual else None,
                "visual_existing_errors": visual.existing(c),
                "before": c.before.model_dump(mode="json") if c.before else None,
                "reference": c.reference.result.model_dump(mode="json") if c.reference and c.reference.result else None,
                "visual_round": (
                    c.visual_rounds[-1].model_dump(mode="json")
                    | {
                        "proposed": decision.proposed(c.visual_rounds[-1]),
                        "departs": decision.departs(c, c.visual_rounds[-1]),
                    }
                )
                if c.visual_rounds
                else None,
                "owner_criteria": [k.model_dump(mode="json") for k in c.owner_criteria if k.withdrawn_at is None],
                "amendments": amendment_routes.shown(c),  # TD-185
                "restartable": not round_flow.restartable(c),
                "recovery": recovery,  # #754: the stop the owner may clear, or None
                "activity": events[-20:],
                "diagnostics": [e for e in events if e.get("event") in DIAGNOSTIC_EVENTS],
                "watcher": watcher(store, slug),
            }
        )

    @router.post("/changes/{slug}/criteria/{criterion}/withdraw")
    def withdraw(slug: str, criterion: str) -> dict[str, str]:
        if not any(k.id == criterion and k.withdrawn_at is None for k in read(slug).owner_criteria):
            raise HTTPException(404, f"no criterion {criterion} is in force")
        return put(slug, WithdrawItem(at=datetime.now(UTC), criterion=criterion))

    @router.post("/changes/{slug}/check-results")
    def check_result(slug: str, body: CheckBody) -> dict[str, str]:
        c = read(slug)
        person = next((p for p in c.checks if p.id == body.check), None)
        served = person and person.served and c.env and c.env.check == body.check and c.env.ready_at
        handed = (h := handover.waiting(c)) is not None and h.id == body.check  # no environment to be ready
        if person is None or not (served or handed):
            raise HTTPException(409, f"check {body.check} is not waiting for a result")
        if not (body.passed or body.note.strip()):
            raise HTTPException(422, "a failed check says what failed: the note becomes the builder's fix task")
        inputs = evidence.check_inputs(c, person, check.fingerprints(c, person))
        if body.inputs is None or result_token(c, person, inputs) != body.inputs:
            raise HTTPException(409, "This check changed since you opened it; reload")
        item = CheckResult(at=datetime.now(UTC), check=person.id, passed=body.passed, note=body.note, inputs=inputs)
        return put(slug, item)

    @router.post("/changes/{slug}/merge-consent")
    def consent(slug: str, body: ConsentBody) -> dict[str, str]:
        merge = offer(read(slug), store.events(slug))
        if merge is None or merge["head"] != body.head:
            shown = merge["head"] if merge else "none"
            raise HTTPException(409, f"head {body.head[:7]} is not the head waiting for consent ({shown[:7]})")
        return put(slug, ConsentItem(at=datetime.now(UTC), head=body.head, delta=merge.get("delta") or ""))

    @router.post("/changes/{slug}/intent")
    def intent(slug: str, body: IntentBody) -> dict[str, str]:
        c = read(slug)
        if body.intent == "change":
            amendment_routes.admit_request(c, body.text)
        return put(slug, IntentItem(at=datetime.now(UTC), intent=body.intent, text=body.text))

    @router.post("/changes/{slug}/pull")
    def pull(slug: str) -> dict[str, str]:
        read(slug)
        return put(slug, PullItem(at=datetime.now(UTC)))

    @router.post("/changes/{slug}/restart-review")
    def restart_review(slug: str) -> dict[str, str]:
        if why := round_flow.restartable(read(slug)):
            raise HTTPException(409, f"the review loop cannot restart: {why}")
        if host.activity(slug).runner_alive:
            raise HTTPException(409, "a step is running; restart the review loop once it has ended")
        return put(slug, RestartItem(at=datetime.now(UTC)))

    router.include_router(config_routes.router(store, host))
    router.include_router(answers.router(store, read, put))
    router.include_router(amendment_routes.router(read, put))
    router.include_router(chat_routes.router(store, read, lambda slug, s: captures.folder(store, slug, s)))
    router.include_router(screenshots.router(store, read))
    wake, ending = lambda: host.wake.set(), lambda: host.draining()  # noqa: PLW0108 - read late
    router.include_router(brief_routes.router(store, read, wake, ending))
    router.include_router(brief_routes.revising(read, start_chat))
    router.include_router(stop_routes.router(store, read, wake))
    router.include_router(release_look.router(store, read))
    router.include_router(change_view.router(store, read))
    router.include_router(backlog_routes.router(store, start_chat, lambda: host.record.project))
    router.include_router(memory_routes.router(store))
    router.include_router(decision_routes.project(store))
    if host is not None and host.maintenance is not None:
        session_slots.restore(host.maintenance, session_slots.project(host), store.root)
    app.state.busy = audit_routes.bind(router, store, host, lambda: launches.opening)
    app.include_router(router)
    return app
