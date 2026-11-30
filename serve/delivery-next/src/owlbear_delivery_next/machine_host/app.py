"""The machine host's HTTP surface (TD-242): pages, machine routes and each project's API by its id.

Pages are at ``/``, machine routes under ``/api/next/`` (OwlBear's own decisions under ``/api/next/owlbear/``, TD-435)
and each project's own API, unchanged, under ``/p/{id}/api/next/``, chosen by a small ASGI dispatcher. One token and
the Host-header check guard everything; the token is no project boundary (one owner, loopback).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import Field

from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import codebase, data_place, data_repo, leases, local_home
from owlbear_delivery_next.machine_host import (
    control,
    improvement_routes,
    onboarding_routes,
    update_job_routes,
    update_routes,
    versions,
)
from owlbear_delivery_next.machine_host.machine import Machine, MachineError
from owlbear_delivery_next.project_host import (
    api,
    audit_routes,
    chat_routes,
    decision_routes,
    impact_routes,
    maintenance_routes,
    metrics_routes,
    pack_routes,
    pages,
    token_guard,
)
from owlbear_delivery_next.state_store import decision_impact, machine_settings, registry, work_block

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from starlette.responses import Response
    from starlette.types import ASGIApp, Receive, Scope, Send

PROJECT = re.compile(r"^/p/([0-9a-f]{16})(?=/|$)")
OWLBEAR_AUDIT = "/api/next/owlbear/chat/audits/code"
OWLBEAR_EXCEPTIONS = "/api/next/owlbear/chat/exceptions"


class RegisterBody(api.Body):
    """The folder of a clone to serve."""

    path: str = Field(min_length=1, max_length=4096)


class SettingsBody(api.Body):
    """The machine's settings as the page edited them, and the revision it read."""

    rev: str = Field(min_length=1, max_length=64)
    settings: registry.Settings


class DismissBody(api.Body):
    """The notices of Global changes made elsewhere that the owner dismissed."""

    ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]] = Field(min_length=1, max_length=200)


class CurateBody(api.Body):
    """Which memory folder of the shared repository to curate now, or ``all``."""

    folder: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _local(host: str) -> bool:
    return host.rsplit(":", 1)[0] in api.LOCAL_HOSTS


class Dispatcher:
    """Send ``/p/{id}/…`` to that project's app, admitted by its gate; everything else to the machine's app."""

    def __init__(self, app: ASGIApp, machine: Machine, expected: bytes) -> None:
        """Wrap the machine's app."""
        self.app, self.machine, self.expected = app, machine, expected

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route one connection; one that changes anything, or a chat's call, is the owner's use (§7)."""
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            asked = scope.get("method") != "GET" or b"x-owlbear-use" in headers
            if asked and secrets.compare_digest(headers.get(b"authorization", b""), self.expected):
                self.machine.auto.use()
        found = PROJECT.match(scope.get("path", "")) if scope["type"] == "http" else None
        audit = scope["type"] == "http" and scope.get("path") == OWLBEAR_AUDIT and scope.get("method") == "POST"
        exceptions = scope["type"] == "http" and (
            scope.get("path") == OWLBEAR_EXCEPTIONS or scope.get("path", "").startswith(OWLBEAR_EXCEPTIONS + "/")
        )
        if found is None and not (audit or exceptions):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        if not _local(headers.get(b"host", b"").decode("latin-1")):  # DNS rebinding
            await JSONResponse({"detail": "host not allowed"}, 403)(scope, receive, send)
            return
        if not secrets.compare_digest(headers.get(b"authorization", b""), self.expected):
            await JSONResponse({"detail": "token required"}, 401)(scope, receive, send)
            return
        if self.machine.stopping.is_set() or (self.machine.updating and scope.get("method") != "GET"):
            said = (
                "OwlBear is stopping" if self.machine.stopping.is_set() else self.machine.updating
            )  # reads only (§5.3)
            await JSONResponse({"detail": said}, 503)(scope, receive, send)
            return
        if audit or exceptions:
            await self._audit(scope, receive, send)
        elif found is not None:
            await self._serve(scope, receive, send, found[0])

    async def _audit(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Delegate an authenticated machine chat through the fixed project's normal request gate."""
        headers = dict(scope.get("headers", []))
        sent = headers.get(chat_contract.HEADER.lower().encode())
        value = sent.decode("latin-1") if sent is not None else None
        use = headers.get(chat_contract.USE.lower().encode(), b"").decode("latin-1")
        target = (
            _audit_project(self.machine)
            if chat_contract.served(value, use)
            else JSONResponse(chat_contract.refusal(value or ""), 409)
        )
        if isinstance(target, JSONResponse):
            await target(scope, receive, send)
            return
        prefix = f"/p/{target}"
        path = prefix + scope["path"].replace("/api/next/owlbear/", "/api/next/", 1)
        await self._serve({**scope, "path": path, "raw_path": path.encode()}, receive, send, prefix)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, prefix: str) -> None:
        """Count a project's admitted request so removal waits for it and the work it starts."""
        p = self.machine.projects.get(prefix.removeprefix("/p/"))
        if p is None or p.app is None or p.state != "loaded":
            said = f"{p.name} is {p.state}" + (f": {p.reason}" if p.reason else "") if p else "no such project"
            await JSONResponse({"detail": said}, 404)(scope, receive, send)
            return
        if not p.gate.enter():
            await JSONResponse({"detail": f"{p.name} is stopping"}, 503)(scope, receive, send)
            return
        try:
            await p.app({**scope, "root_path": scope.get("root_path", "") + prefix}, receive, send)
        finally:
            p.gate.leave()


def _audit_project(machine: Machine) -> str | JSONResponse:
    """Resolve only the fixed shared-data kind; never open or adopt the caller's checkout."""
    known = [p for p in list(machine.projects.values()) if p.store is not None and p.store.name == "owlbear"]
    loaded = [p for p in known if p.state == "loaded" and p.app is not None and p.host is not None]
    if len(loaded) == 1:
        return loaded[0].entry.id
    page = audit_routes.maintenance_page(machine.record)
    if len(known) == 1:
        p = known[0]
        page = audit_routes.maintenance_page(machine.record.model_copy(update={"project": p.entry.id}))
        why = f"the fixed OwlBear project is {p.state}" + (f": {p.reason}" if p.reason else "")
        if p.state == "loaded":
            why = "the fixed OwlBear project's host or API is unavailable"
    else:
        why = "the fixed OwlBear project is not loaded" if not loaded else "multiple fixed OwlBear projects are loaded"
    return JSONResponse({"detail": why, "maintenance_page": page}, 409)


def create(machine: Machine, ended: Callable[[], None] = lambda: None) -> ASGIApp:
    """The machine host's app: pages, the machine routes and every project's API.

    Its shutdown stops every project, then calls *ended*, inside Uvicorn's own shutdown: a stop signal is
    replayed once Uvicorn returns, so nothing after ``server.run`` may be relied on.
    """

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        await asyncio.to_thread(machine.stop_all)
        ended()

    app = FastAPI(title="OwlBear", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_exception_handler(Exception, token_guard.uncaught)
    expected = f"Bearer {machine.record.token}".encode()

    @app.middleware("http")
    async def local_only(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if not _local(request.headers.get("host", "")):  # DNS rebinding
            return JSONResponse({"detail": "host not allowed"}, status_code=403)
        sent = request.headers.get(chat_contract.HEADER)
        if not chat_contract.served(sent, request.headers.get(chat_contract.USE)):
            return JSONResponse(chat_contract.refusal(sent or ""), status_code=409)
        return await call_next(request)

    def auth(request: Request) -> None:
        token_guard.admit(request, expected)

    pages.assets(app)
    for path, html in pages.pages().items():
        app.add_api_route(path, api.fixed_page(html), methods=["GET"], response_class=HTMLResponse)
    app.include_router(_routes(machine), dependencies=[Depends(auth)])
    return Dispatcher(app, machine, expected)


def _update_while_paused() -> bool:
    try:
        return machine_settings.current().update_while_paused is True
    except registry.RegistryError:  # every loaded project names it as its block
        return False


def _shared_notice(machine: Machine) -> str:
    if machine.unshared:
        place = data_place.describe()  # may migrate the legacy pointer; never rebinds loaded Stores
        if place.root is not None and place.kind in {"default", "override"} and not place.problem:
            machine.unshared = ""
    return machine.unshared


def _routes(machine: Machine) -> APIRouter:
    routes = APIRouter(prefix="/api/next")

    def answer[T](work: Callable[[], T]) -> T:
        try:
            return work()
        except MachineError as exc:
            raise HTTPException(exc.status, exc.text) from exc

    @routes.get("/projects")
    def projects() -> dict[str, Any]:
        here = work_block.machine()
        listed = [p.info(here) for p in list(machine.projects.values())]
        stop = _stop_state(machine)
        waiting = machine.waiting() if machine.paused else 0  # it reads every Change; shown only while paused
        return {
            "paused": machine.paused, "waiting": waiting, "projects": listed, "ending": machine.ending,
            **stop,
            "update_while_paused": _update_while_paused(),
            "update": machine.updater.read(), "updated": machine.updated or versions.running(),
            "announce": machine.auto.read(), "pack": machine.impeccable.read(), "reads": machine.reads.polled(),
            "unretried": machine.unretried, "unshared": _shared_notice(machine), "undecided": list(machine.undecided),
        }  # fmt: skip

    @routes.post("/projects")
    def register(body: RegisterBody) -> dict[str, Any]:
        return answer(lambda: machine.register(Path(body.path).expanduser()).info())

    @routes.delete("/projects/{pid}")
    def remove(pid: str) -> dict[str, str]:
        answer(lambda: machine.remove(pid))
        return {"removed": pid}

    @routes.post("/projects/{pid}/adopt")
    def adopt(pid: str) -> dict[str, Any]:
        return answer(lambda: machine.adopt(pid).info())

    @routes.get("/decisions/{decision_id}/changes")
    def pinned(decision_id: str) -> dict[str, Any]:
        """The Changes of every loaded project whose decision baseline pins the decision (TD-419 slice 5a)."""
        listed = [
            c | {"project": p.name, "pid": p.entry.id}
            for p in list(machine.projects.values())
            if p.store is not None and p.state == "loaded"
            for c in decision_impact.pinning(p.store, decision_id)
        ]
        return {"changes": listed}

    routes.include_router(impact_routes.router(_shared, lambda: _places(machine), [Depends(decision_routes.owner)]))

    def fenced(request: Request) -> None:
        """Fenced as a project's API is: nothing while stopping, reads only while an update runs (§5.3)."""
        if machine.stopping.is_set() or (machine.updating and request.method != "GET"):
            raise HTTPException(503, "OwlBear is stopping" if machine.stopping.is_set() else machine.updating)

    owlbear = decision_routes.router(_shared, lambda: decision_routes.OWLBEAR, lambda: _places(machine))
    routes.include_router(owlbear, prefix="/owlbear", dependencies=[Depends(fenced)])  # chats in OwlBear's workspace
    routes.add_api_route("/chat/contract", chat_routes.contract, methods=["GET"])  # what a chat server asks first
    _machine_routes(routes, machine)
    routes.include_router(maintenance_routes.router(machine))  # machine-wide: every project's held sessions
    routes.include_router(metrics_routes.router(lambda: _stores(machine), lambda: _loaded(machine)))  # all spend
    routes.include_router(improvement_routes.router(machine, _shared))  # the Spotter, Retro, cases and proposals
    _curation_routes(routes, machine)
    _update_routes(routes, machine)
    routes.include_router(update_routes.router(machine))  # the update checks (D-01M63CCVRK8ZKFENY9F4A2K11A)
    _pack_routes(routes, machine)
    routes.include_router(update_job_routes.router(machine.updates, machine.updates.pack, "/impeccable"))
    routes.include_router(update_job_routes.router(machine.updates, machine.updates.pds, "/pds"))
    routes.include_router(update_job_routes.audit_routes(machine.updates))
    routes.include_router(update_job_routes.replay_routes(machine.updates))
    routes.include_router(update_job_routes.read_routes())
    routes.include_router(onboarding_routes.router(machine))  # Add project (item 15)
    return routes


def _stores(machine: Machine) -> list[tuple[Any, Path | None]]:
    """Each served project's store and clone, for the spend metrics' reconciling pass."""
    return [(p.store, Path(p.entry.path)) for p in list(machine.projects.values()) if p.store is not None]


def _loaded(machine: Machine) -> list[tuple[str, Any]]:
    """Each loaded project's id and store, for the links from Metrics to its settings."""
    return [(pid, p.store) for pid, p in list(machine.projects.items()) if p.store is not None and p.state == "loaded"]


def _shared() -> data_repo.DataRepo | None:
    try:
        return data_repo.locate()
    except data_repo.DataRepoError:
        return None


def _places(machine: Machine) -> list[decision_impact.Place]:
    """Every project the machine serves, for a decision's impact; one not loaded says why (TD-428)."""
    return [
        decision_impact.Place(p.name, Path(p.entry.path), p.store)
        if p.store is not None and p.state == "loaded"
        else decision_impact.Place(p.name, why=f"{p.name} is {p.state}" + (f": {p.reason}" if p.reason else ""))
        for p in list(machine.projects.values())
    ]


def _machine_routes(routes: APIRouter, machine: Machine) -> None:
    """The machine's own values and its Resume and stop."""

    @routes.get("/machine")
    def values() -> dict[str, Any]:
        return machine_values(machine)

    @routes.put("/machine/settings")
    def configure(body: SettingsBody) -> dict[str, Any]:
        try:
            registry.configure(body.settings, body.rev)
        except registry.RegistryError as exc:
            raise HTTPException(409, str(exc) if str(exc) == registry.STALE else failure(exc)) from exc
        return values()

    @routes.post("/settings-read/dismiss")
    def dismiss(body: DismissBody) -> dict[str, Any]:
        machine.reads.ledger.dismiss(body.ids)  # machine-wide: every page and project stops showing them
        return machine.reads.polled()

    @routes.post("/resume")
    def resume() -> dict[str, bool]:
        machine.resume()
        return {"paused": machine.paused}

    @routes.post("/pause")
    def pause() -> dict[str, bool]:
        machine.pause()
        return {"paused": machine.paused}

    @routes.post("/pause-stop")
    def pause_stop() -> dict[str, bool]:
        machine.pause_stop()
        return {"paused": machine.paused, "ending": machine.ending}

    @routes.post("/stop")
    def stop() -> dict[str, bool]:
        machine.say("stopping: asked through the stop route")
        machine.on_stop()
        return {"stopping": True}


def _curation_routes(routes: APIRouter, machine: Machine) -> None:
    """Automatic memory curation: each folder's last run, and the Maintenance page's button."""

    @routes.get("/curation")
    def curation() -> dict[str, Any]:
        """Each memory folder's last automatic curation, and what waits (item 5 slice 4)."""
        return machine.curation.read() | {"inspection_error": machine.uncurated}

    @routes.post("/curation")
    def curate(body: CurateBody) -> dict[str, Any]:
        """The Maintenance page's button: curate one folder, or all, now; also while paused (the owner, 2026-10-22)."""
        if why := machine.updating or ("OwlBear is stopping" if machine.stopping.is_set() else ""):
            raise HTTPException(503, why)
        try:
            started = machine.curation.start(body.folder)
        except data_repo.DataRepoError as exc:
            raise HTTPException(409, failure(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return machine.curation.read() | {"started": started}


def _stop_state(machine: Machine) -> dict[str, Any]:
    if not machine.ending:
        return {"left": [], "stop_error": ""}
    try:
        left = machine.left()
    except Exception as exc:  # noqa: BLE001 - presentation must not turn a failed inspection into empty work
        fresh = failure(exc)
        why = "\n".join(dict.fromkeys(filter(None, (machine.unstopped, fresh))))
        if fresh != machine.unstopped:
            machine.say(f"looking whether OwlBear may stop failed: {fresh}")
        machine.unstopped = fresh
        return {"left": None, "stop_error": why}
    return {"left": left, "stop_error": machine.unstopped}


def machine_values(machine: Machine) -> dict[str, Any]:
    """The machine's own values (TD-243): its settings, Resume, the login item and a kept legacy runtime."""
    login = control.autostarts() if sys.platform == "darwin" else "not available on this system"
    saved = registry.load()
    return {
        "paused": machine.paused, "resumed_at": saved.resumed_at, "login_item": login,
        "settings": saved.settings.model_dump(), "settings_rev": registry.revision(saved.settings),
        "resolved": machine_settings.current(saved.settings).model_dump(),  # with Global's, unset ones listed
        "pending": saved.settings_pending,  # why moving this machine's settings into Global is not done yet
        "legacy": [str(p) for p in versions.legacy()],
    }  # fmt: skip


def _update_routes(routes: APIRouter, machine: Machine) -> None:
    """Run updates now, its state, and the removal of the runtime the first update put away (self-update §3, §5)."""

    @routes.get("/update")
    def update_state() -> dict[str, Any]:
        """The update's state, its ten steps and log, and whether Start update now may start one, or why not."""
        return machine.updater.report()

    @routes.post("/update")
    def update_now() -> dict[str, Any]:
        """Run updates now (TD-352, TD-353): no waiting for idle time; it still waits for running steps."""
        return machine.updater.run_now()

    _start_route(routes, machine)

    @routes.post("/seen")
    def seen() -> dict[str, bool]:
        """A page's word that the owner is at it, and Postpone: use, counted where every request comes in (§7)."""
        return {"seen": True}

    @routes.post("/machine/legacy/remove")
    def remove_legacy() -> dict[str, Any]:
        """Remove the runtime folders the first update put away; never a running one (§3)."""
        for path in versions.legacy():
            if path.resolve() == (local_home.root() / local_home.RUNTIME).resolve():
                raise HTTPException(409, f"{path} is the running version")
            if users := leases.unpinned():  # it holds no leases: processes started through the alias before
                pids = ", ".join(map(str, users[:5]))
                said = f"processes {pids} still run it: stop each one; for a chat's server use {codebase.STOP_START}"
                raise HTTPException(409, f"{said}, then try again")
            try:
                versions.keep_data(path)
            except versions.VersionError as exc:
                raise HTTPException(409, failure(exc)) from exc
            shutil.rmtree(path)
        return machine_values(machine)


def _start_route(routes: APIRouter, machine: Machine) -> None:
    """Start update now on Updates ▸ OwlBear (D-01M63CC7CYSMN156SJEBVFAXTQ)."""

    @routes.post("/update/start")
    def start_update() -> dict[str, Any]:
        """Refused with its reason while work runs, never waiting; work starting after this still makes it wait."""
        if why := machine.updater.unstartable():
            raise HTTPException(409, why)
        return machine.updater.run_now()


def _pack_routes(routes: APIRouter, machine: Machine) -> None:
    """Impeccable every page shows: missing or failed with Install, a newer one released with Update now."""

    @routes.get("/impeccable")
    def pack_state() -> dict[str, Any]:
        """The pack's banners: the running pack missing or a pack that failed (Install), a newer one released."""
        return machine.impeccable.read() | update_job_routes.pack(machine.updates)

    @routes.post("/impeccable/install")
    @routes.post(f"{pack_routes.OLD}/install", include_in_schema=False)
    def install_pack() -> dict[str, Any]:
        """Install: the running version's pinned pack when missing, also with no newer version; a failed one's."""
        return machine.impeccable.install()

    @routes.post("/impeccable/look")
    @routes.post(f"{pack_routes.OLD}/look", include_in_schema=False)
    def look_pack() -> dict[str, Any]:
        """Look now whether a released version pins a newer pack; it fetches, and never installs anything."""
        with contextlib.suppress(versions.VersionError, registry.RegistryError):
            machine.checks.look()
        return machine.impeccable.read()

    pack_routes.moved(routes, "")
