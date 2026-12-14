"""The Settings page API: read the layers and the resolved values, save one layer.

A save names the revision it was based on, so a page opened earlier never overwrites a newer save. The global and
project layers live in the shared repository, where each save is committed and pushed. Without sharing, only the
project layer is editable, in the project's OwlBear store. Its shared folder can be renamed while no runner or
memory curation works in it.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from owlbear_delivery_next.change_contracts.round_records import RoundPolicy
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.github import account
from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.local_system.data_repo import DataRepoError
from owlbear_delivery_next.project_host import memory_routes
from owlbear_delivery_next.runtimes import settings_read
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, resolve
from owlbear_delivery_next.state_store.store import StoreError, read_layer_bytes

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.project_host.host import Host
    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.state_store.store import Store

APPLIED = [
    "agents.*.context",
    "agents.*.effort",
    "agents.*.model",
    "widths",
    "preparations",
    "data",
    "design_failures",
    "agents.builder.max_rounds",
    "agents.builder.max_findings",
    "agents.builder.last_round_at",
    "agents.builder.ask_owner_at",
    "agents.planner.max_rounds",
    "agents.planner.max_findings",
    "agents.planner.last_round_at",
    "agents.planner.ask_owner_at",
    "agents.shaper.max_rounds",
    "agents.shaper.max_findings",
    "agents.shaper.last_round_at",
    "agents.shaper.ask_owner_at",
    "agents.shaper.challenge_wait",
    "final_review",
    *(f"agents.{role}.minutes" for role in ("planner", "builder", "reviewer", "challenger", "design-judge")),
    "agents.preparer.minutes",
    "agents.picker.minutes",
    "agents.quality-judge.minutes",
    "pr_labels",
    "pr_marker",
    "load_user_instructions",  # D-01M5YE4P5317N1HWD0QN6N05E0
    "load_user_skills",
    "load_user_memory",  # D-01M69EBRBBW97001KZ43C0BJM1
    "github_account",  # TD-402
    "prefs.merge_method",
    "prefs.delete_remote_branch",
    "prefs.ci_poll_seconds",
    "prefs.ci_start_window_seconds",
    "prefs.ask_before_merge",
    *(f"agents.{role}.subagents" for role in ("planner", "builder", "reviewer", "challenger", "design-judge")),
    "agents.preparer.subagents",
    "agents.quality-judge.subagents",
    "sessions",  # TD-336
]  # the settings Delivery uses today
STARTING = 5.0  # seconds a folder rename waits for a runner launch or the host's folder check to end
RULE_SECONDS = 3.0  # the GitHub account row waits this long for gh, inside the page's 5 s; past it, the row shows why


class Save(BaseModel):
    """One layer as the page edited it, and the revision of the layer it started from."""

    rev: str
    layer: dict[str, Any]


class Folder(BaseModel):
    """The new name of the project's folder in the shared repository."""

    name: str


def _rev(path: Path | None) -> str:
    """The layer file's content hash; an absent file has the hash of nothing."""
    data = path.read_bytes() if path and path.exists() else b""
    return hashlib.sha256(data).hexdigest()


def _state(store: Store, notice: str = "") -> dict[str, Any]:
    """The layers and resolved settings; ``write_notice`` distinguishes an operation's notice from standing ones."""
    write_notice = notice
    global_path = store.global_path
    try:
        glob, glob_raw = read_layer_bytes(global_path, GlobalLayer) if global_path else (None, b"")
        project, project_raw = read_layer_bytes(store.config_path, Layer)
    except StoreError as exc:
        raise HTTPException(409, failure(exc)) from exc
    here, alone = list[str](), list[str]()
    settings, below = resolved(glob, project, here), resolved(glob, Layer(), alone)
    if here:
        notice = (
            f"The challenge-round values in use here do not fit together ({here[0]}); steps stop until you fix them"
        )
    elif alone:
        notice = (
            f"The challenge-round values of Global do not fit together ({alone[0]}); "
            "a project without its own values stops until you fix them"
        )
    try:
        store.read_profile()
    except StoreError as exc:  # a profile this build cannot read is shown as its repair notice, never a 500
        why = failure(exc)
        notice = notice or f"{why}; repair or replace the profile file, or update OwlBear if it is newer, then reload"
    return {
        "project": project.model_dump(mode="json"),
        "project_rev": hashlib.sha256(project_raw).hexdigest(),
        "machine": {"agents": {}},  # The v2.58 Settings page clones this layer on a poll-triggered refresh.
        "global": glob.model_dump(mode="json") if glob else None,
        "global_rev": hashlib.sha256(glob_raw).hexdigest(),
        "global_location": global_path is not None,
        "folder": store.name or None,
        "notice": notice or (store.shared.pending() if store.shared else ""),
        "write_notice": write_notice,
        "settings": settings.model_dump(mode="json"),
        "inherited": {
            "project": below.model_dump(mode="json"),
            # The v2.58 Settings page indexes sources and roles on a poll-triggered refresh.
            "machine": {"sources": {}, "agents": {role: {} for role in settings.agents}},
            "global": resolve(None, Layer()).model_dump(mode="json"),
        },
        "applied": APPLIED,
    }


def _github_rule(repo: Path, until: float) -> dict[str, str]:
    """What ``repository-owner`` resolves to on the project's origin now: the account and why, never a token."""
    remaining = until - time.monotonic()
    if remaining <= 0:
        exc = account.AccountMissing("no time was left to read the project's origin and choose its GitHub account")
        return {"error": failure(exc)}
    try:
        origin = account.Origin.of(repo, timeout=remaining)
        chosen = account.resolve(account.REPOSITORY_OWNER, origin, until=until)
    except account.AccountMissing as exc:
        return {"error": failure(exc)}
    return {"login": chosen.login, "why": chosen.why}


def resolved(glob: GlobalLayer | None, project: Layer, misfit: list[str]) -> Settings:
    """The settings; when stored round values do not fit together, those without them, the problem in *misfit*.

    A hand edit, two saves at once or another machine's save can store such a combination; the page shows it so the
    owner can fix it, while runners stop on it.
    """
    try:
        return resolve(glob, project)
    except ValidationError as exc:
        misfit.append("; ".join(e["msg"] for e in exc.errors(include_url=False)))
        return resolve(_unrounded(glob), _unrounded(project))


def _unrounded[T: Layer](layer: T | None) -> T | None:
    if layer is None:
        return None
    agents = {role: a.model_copy(update=dict.fromkeys(RoundPolicy.model_fields)) for role, a in layer.agents.items()}
    return layer.model_copy(update={"agents": agents, "final_review": None})


def _others(store: Store) -> list[Layer]:
    """The other projects' layers in the shared repository; one that does not read is that project's to fix."""
    layers = []
    for path in sorted(store.shared.root.glob(f"*/{data_repo.CONFIG}")) if store.shared else []:
        if path != store.config_path:
            with contextlib.suppress(StoreError):
                layers.append(read_layer_bytes(path, Layer)[0])
    return layers


def _combined(store: Store, new: Layer) -> None:
    """Resolve *new* wherever it applies; a ValidationError says the settings do not fit."""
    glob = read_layer_bytes(store.global_path, GlobalLayer)[0] if store.global_path else None
    if isinstance(new, GlobalLayer):
        for layer in [store.read_config(), *_others(store), Layer()]:
            resolve(new, layer)
    else:
        resolve(glob, new)


def _save[T: Layer](
    store: Store,
    path: Path,
    model: type[T],
    body: Save,
    *,
    written: Callable[[T, T], None] | None = None,
) -> str:
    """Validate the edited layer, write it if its file is still at ``body.rev``, publish it; return the notice.

    *written* gets the layer before and after, right after the write and before anything is pulled.
    """
    try:
        new = model.model_validate(body.layer)
        _combined(store, new)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False)) from exc
    except StoreError as exc:
        raise HTTPException(409, failure(exc)) from exc

    pair: list[T] = []

    def change(current: T) -> T:
        if _rev(path) != body.rev:
            raise HTTPException(409, "the settings changed since this page loaded them")
        pair[:] = [current, new]
        return new

    hook = (lambda: written(*pair)) if written else None
    try:
        label = "global" if isinstance(new, GlobalLayer) else store.name or "the project"
        return store.save(path, model, change, f"{label}: from the settings page", on_written=hook)
    except StoreError as exc:
        raise HTTPException(409, failure(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, f"the settings could not be saved: {failure(exc)}") from exc


def _working(store: Store, host: Host) -> list[str]:
    """The Changes whose runner may still run, or whose lock another process holds: they may use the old folder."""
    out = []
    for slug in store.slugs():
        rec, holder = host.runner(slug), store.holder(slug)
        if (rec and host.alive(rec.pid, rec.created) is not False) or (holder and holder.pid != host.record.pid):
            out.append(slug)
    return out


def _rename(store: Store, host: Host, name: str) -> str:
    """Move the project's folder while no runner of any clone using it can start or run; the publication notice.

    The machine's other clones of the project share the folder (TD-242): each one's launch mutex is held too. The
    machine's memory curation holds the folder too, so no curator works in it while it moves.
    """
    if store.shared is None:
        raise HTTPException(409, "no shared settings location is set up; run `owlbear-next data PATH`")
    held: list[Host] = []
    try:
        for h in sorted([host, *host.peers()], key=id):  # one order, so two renames never wait for each other
            if not h.launching.acquire(timeout=STARTING):
                raise HTTPException(409, "a runner is starting; try again")
            held.append(h)
        if busy := [s for h in held for s in _working(h.store, h)]:
            raise HTTPException(409, f"steps of {', '.join(busy)} are running; rename once they have finished")
        with host.curating(store.name) as curating:  # no curation runs in it, nor starts while it moves
            if curating:
                raise HTTPException(409, curating)
            until = time.monotonic() + data_repo.SAVE_SECONDS
            with store.shared.locked():
                memory_routes.unmoved(store.shared, f"the folder {store.name}")
                old = store.name
                notice = store.shared.rename(old, name, until)
                for h in held:
                    h.store.name = name
                notice = notice or memory_routes.reorigin(store.shared, old, name, until)  # Global keeps its way home
    except DataRepoError as exc:
        raise HTTPException(409, failure(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, f"the folder could not be renamed: {failure(exc)}") from exc
    finally:
        for h in held:
            h.launching.release()
    return notice


def _reader(store: Store, host: Host) -> Callable[[], settings_read.Reader]:
    """The machine's reader; a host without a machine (tests, a lone project host) builds its own once."""
    say = getattr(host, "say", lambda _text: None)
    own = functools.cache(lambda: settings_read.Reader(say, lambda: [store]))
    return lambda: getattr(host, "reads", None) or own()


def _read_routes(routes: APIRouter, reads: Callable[[], settings_read.Reader]) -> None:
    """The outside reads' routes: the offered models, the read state, and a read now."""

    @routes.get("/config/models")
    def models() -> dict[str, Any]:
        return reads().offered()

    @routes.get("/config/read")
    def read_state() -> dict[str, Any]:
        return {"reads": reads().shown()}  # never the layers: it answers while one of them does not read

    @routes.post("/config/read")
    def read_again() -> dict[str, Any]:
        reads().read()
        return {"reads": reads().shown()}


def _save_global(store: Store, path: Path, body: Save, reads: settings_read.Reader) -> tuple[str, str]:
    """Return the publication failure, if any, separately from the full notice shown on the page."""
    unrecorded: list[str] = []

    def own(before: GlobalLayer, after: GlobalLayer) -> None:
        # this machine's change of Global is never noticed as one from elsewhere; if it was not recorded, say so
        unrecorded.append(reads.ledger.own(before, after))

    notice = _save(store, path, GlobalLayer, body, written=own)
    return notice, "; ".join(filter(None, [notice, *unrecorded]))


def router(store: Store, host: Host) -> APIRouter:
    """The settings routes; the caller adds the token check."""
    routes, reads = APIRouter(), _reader(store, host)
    _read_routes(routes, reads)

    def state(notice: str = "") -> dict[str, Any]:
        until = time.monotonic() + RULE_SECONDS
        return _state(store, notice) | {"github_rule": _github_rule(host.repo, until)}

    @routes.get("/config")
    def read() -> dict[str, Any]:
        return state()

    @routes.put("/config/project")
    def put_project(body: Save) -> dict[str, Any]:
        notice = _save(store, store.config_path, Layer, body)
        return state(notice) | {"unpublished": notice}

    @routes.put("/config/global")
    def put_global(body: Save) -> dict[str, Any]:
        if store.global_path is None:
            raise HTTPException(409, "no shared settings location is set up; run `owlbear-next data PATH`")
        unpublished, notice = _save_global(store, store.global_path, body, reads())
        return state(notice) | {"unpublished": unpublished}

    @routes.put("/config/folder")
    def put_folder(body: Folder) -> dict[str, Any]:
        return state("" if body.name == store.name else _rename(store, host, body.name))

    return routes
