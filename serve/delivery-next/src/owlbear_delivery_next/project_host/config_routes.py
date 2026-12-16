"""The Settings page API: read the layers and the resolved values, save one layer.

A save names the revision it was based on, so a page opened earlier never overwrites a newer save. The global and
project layers live in the shared repository, where each save is committed and pushed. Without sharing, only the
project layer is editable, in the project's OwlBear store.
"""

from __future__ import annotations

import contextlib
import hashlib
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from owlbear_delivery_next.change_contracts.round_records import RoundPolicy
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.github import account
from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.runtimes import model_choices
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, resolve
from owlbear_delivery_next.state_store.store import StoreError, read_layer_bytes

if TYPE_CHECKING:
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
RULE_SECONDS = 3.0  # the GitHub account row waits this long for gh, inside the page's 5 s; past it, the row shows why


class Save(BaseModel):
    """One layer as the page edited it, and the revision of the layer it started from."""

    rev: str
    layer: dict[str, Any]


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


def _save[T: Layer](store: Store, path: Path, model: type[T], body: Save) -> str:
    """Validate the edited layer, write it if its file is still at ``body.rev``, publish it; return the notice."""
    try:
        new = model.model_validate(body.layer)
        _combined(store, new)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False)) from exc
    except StoreError as exc:
        raise HTTPException(409, failure(exc)) from exc

    def change(_current: T) -> T:
        if _rev(path) != body.rev:
            raise HTTPException(409, "the settings changed since this page loaded them")
        return new

    try:
        label = "global" if isinstance(new, GlobalLayer) else store.name or "the project"
        return store.save(path, model, change, f"{label}: from the settings page")
    except StoreError as exc:
        raise HTTPException(409, failure(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, f"the settings could not be saved: {failure(exc)}") from exc


def router(store: Store, host: Host) -> APIRouter:
    """The settings routes; the caller adds the token check."""
    routes = APIRouter()
    offered = getattr(host, "offered", None) or model_choices.Offered()

    @routes.get("/config/models")
    def models(*, cached: bool = False) -> dict[str, Any]:
        return offered() if cached else offered.refresh()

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
            raise HTTPException(
                409, "no shared settings location is set up; run `owlbear data URL`, then `owlbear restart`"
            )
        notice = _save(store, store.global_path, GlobalLayer, body)
        return state(notice) | {"unpublished": notice}

    return routes
