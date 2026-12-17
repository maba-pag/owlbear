"""The pages under the machine host (TD-242, TD-241): Changes of all projects or one, chosen in the top row."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from copilot import JsonRpcError
from fastapi.testclient import TestClient
from playwright.sync_api import Error, expect
from websockets.exceptions import InvalidHandshake

from owlbear_decisions import Decision, Origin, Scope, State, new_id, write
from owlbear_delivery_next.change_contracts import owner_look
from owlbear_delivery_next.change_contracts.brief_review import BriefRead, Request, Snapshot
from owlbear_delivery_next.change_contracts.decision_records import BriefDecision
from owlbear_delivery_next.change_contracts.failures import UNREAD as USAGE_UNREAD
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.merge_records import Pullback, ReleaseLook
from owlbear_delivery_next.change_contracts.models import (
    VISUAL,
    Brief,
    Budget,
    Budgets,
    Change,
    Environment,
    ErrorKind,
    Exit,
    Intent,
    Names,
    Option,
    Outcome,
    Overlap,
    Part,
    Plan,
    Question,
    Step,
    StepKind,
    Stop,
    Task,
    VisualState,
    Waiting,
)
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_contracts.round_records import RoundLoop, RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.spend import Spend
from owlbear_delivery_next.change_contracts.visual_records import (
    DetectorFinding,
    DetectorScan,
    JudgeFinding,
    JudgeVerdict,
    VisualResult,
    VisualRound,
)
from owlbear_delivery_next.change_flow import budgets, loop, moves, round_flow
from owlbear_delivery_next.change_flow.budgets import DEFECT_LIMIT, RETRY_LIMIT
from owlbear_delivery_next.commands import cli, runner
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github.gh import GhProvider
from owlbear_delivery_next.github.provider import PullRequest
from owlbear_delivery_next.impeccable import pack_files
from owlbear_delivery_next.impeccable.detector import DetectorError
from owlbear_delivery_next.local_system import (
    codebase,
    data_place,
    data_repo,
    local_home,
    maintenance,
    processes,
)
from owlbear_delivery_next.machine_host import app, project, update_checks, update_steps, versions
from owlbear_delivery_next.machine_host import impeccable as machine_impeccable
from owlbear_delivery_next.machine_host import serve as host_start
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.machine_host.update import Updater
from owlbear_delivery_next.project_host import api, pack_routes, release_look, runner_end
from owlbear_delivery_next.project_host import host as host_module
from owlbear_delivery_next.project_host import leftovers as host_leftovers
from owlbear_delivery_next.project_host.host import Host, HostRecord
from owlbear_delivery_next.runtimes import ahp, copilot_cli, readiness, sdk_spend, vscode_adapter
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import carried, config, profile
from owlbear_delivery_next.state_store import (
    curation_runs,
    registry,
)
from owlbear_delivery_next.state_store.store import Store, StoreError
from owlbear_delivery_next.workflow_steps import captures, decision, design, judges, publish, retry, visual
from owlbear_delivery_next.workflow_steps.engine import Ctx

from .test_decisions_page import begin, open_entry
from .test_delivery_target_page import in_dom_order

if TYPE_CHECKING:
    from playwright.sync_api import Page


def clone(path: Path, slug: str = "", origin: str = "") -> Path:
    """A clone with one Change in Build; *origin*, when given, is its remote, so its store claims that folder."""
    for args in (["init", "-q", str(path)], ["-C", str(path), "commit", "-q", "--allow-empty", "-m", "i"]):
        subprocess.run(  # noqa: S603 - Inline fixture Git init/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True
        )
    if origin:
        subprocess.run(  # noqa: S603 - Fixture Git remote argv with origin/path operands; no shell.
            [resolve_git_executable(), "-C", str(path), "remote", "add", "origin", origin], check=True
        )
    store = Store.open(path)
    slug = slug or f"{path.name}-1"
    with store.lock(slug) as lock:
        store.write(lock, Change(slug=slug, step=Step(kind=StepKind.BUILD)))
    return path.resolve()


@contextmanager
def serve() -> Iterator[tuple[Machine, uvicorn.Server, str]]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        now = datetime.now(UTC)
        machine = Machine(HostRecord(url=f"{base}/", token="t", pid=1, started_at=now, code=codebase.CURRENT))  # noqa: S106
        machine.load_all()
        # longer than the pages' polls: route.fetch() reuses a pooled socket, which uvicorn's 5 s default closes
        server = uvicorn.Server(uvicorn.Config(app.create(machine), log_level="warning", timeout_keep_alive=60))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the owned page server stopped before startup"
                time.sleep(0.05)
            yield machine, server, base
        finally:
            server.should_exit = True
            try:
                machine.stop_all()
            finally:
                thread.join(5)
                assert not thread.is_alive(), "the owned page server did not stop"


@contextmanager
def page_at(
    base: str, pds, size: tuple[int, int] = (1280, 720), *, details: bool = False, required: bool = False
) -> Iterator[Page]:
    """One actual Chromium Page, its viewport and PDS access; the caller owns the server and navigation."""
    from playwright.sync_api import Error, sync_playwright  # noqa: PLC0415 - the optional browser runtime

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Error as exc:
            if required:
                raise
            pytest.skip(f"no Playwright Chromium: {exc}")
        try:
            width, height = size
            page = browser.new_page(viewport={"width": width, "height": height})
            if details:
                page.add_init_script("localStorage.setItem('owlbear-improvement-detail', 'on');")
            pds.only(page, base)
            yield page
        finally:
            browser.close()


@contextmanager
def browsing(
    monkeypatch, pds, width: int = 1280, *, details: bool = False, required: bool = False
) -> Iterator[tuple[Page, str]]:
    """A Chromium page at *width*, the Change page's details shown or not, that reaches only a machine host serving the
    registered projects and the PDS CDN, and the host's address; the scheduler runs, no runner starts. *required*: a
    missing browser fails rather than skips."""
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)
    page_size = (width, 800)
    with (
        serve() as (_machine, _server, base),
        page_at(base, pds, page_size, details=details, required=required) as page,
    ):
        yield page, base


@contextmanager
def logged(caplog) -> Iterator[None]:
    """Uvicorn's records for the host log in *caplog*: its logger does not pass them on to the root, where caplog
    listens. Enter it once the server runs, as starting one sets up that logger afresh."""
    server = logging.getLogger("uvicorn.error")
    server.addHandler(caplog.handler)
    try:
        yield
    finally:
        server.removeHandler(caplog.handler)


COMMAND = ["git", "owlbear-test-read"]  # the failed command an uncaught read raises


def uncaught(whole_error: str) -> tuple[Callable[..., Any], str, str]:
    """A read no route catches: it raises *COMMAND*'s failure, long stderr and stdout with it, and a note added on
    the way up. Also the error's whole text as a page says it, and as the host log's traceback ends."""
    out = "\n".join(f"out {line}" for line in whole_error.splitlines())
    note = "NOTE added on the way up"

    def read(*_args: object) -> Any:
        exc = subprocess.CalledProcessError(1, COMMAND, output=out, stderr=whole_error)
        exc.add_note(note)
        raise exc

    head = f"CalledProcessError: Command '{COMMAND}' returned non-zero exit status 1."
    said = f"stderr:\n{whole_error}\nstdout:\n{out}"
    return read, f"{head}\n{said}\n{note}", f"subprocess.{head}\n{note}\n{said}\n"  # a traceback names its module


def traced(caplog, page: Page) -> set[tuple[str, str]]:
    """What uvicorn logged into the host log about *COMMAND*'s failure, once it did: each record's message and the
    exception its traceback ends with. A page's other reads may fail too, with other errors."""

    def ours() -> list[logging.LogRecord]:
        return [
            r
            for r in caplog.records
            if r.name == "uvicorn.error" and r.exc_info and getattr(r.exc_info[1], "cmd", None) == COMMAND
        ]

    until(page, ours)
    return {(r.getMessage(), "".join(traceback.format_exception_only(r.exc_info[1]))) for r in ours()}


def until(page: Page, done: Callable[[], object], seconds: float = 8) -> None:
    """Let *page* run, its routes included, until *done* holds; within *seconds*."""
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "never happened"
        page.wait_for_timeout(100)


def replaced(path: Path) -> registry.Project:
    """A project whose clone at *path* was deleted and cloned again: the registered one, now replaced."""
    old = registry.register(clone(path))
    shutil.rmtree(path)
    clone(path)
    return old


def listed(path: Path, pid: str, **more: object) -> dict[str, Any]:
    """The loaded consumer clone at *path*, not set up for chats yet, as ``GET /projects`` lists it (Project.info)."""
    setup = f"owlbear setup --repo {shlex.quote(str(path))}"
    return {"id": pid, "name": path.name, "path": str(path), "state": "loaded", "kind": "consumer",
            "blocked": "", "setup": setup} | more  # fmt: skip


def serving(records: list[dict[str, Any]]) -> Callable[[Any], None]:
    """A route that answers ``GET /projects`` with the machine's own answer listing *records* as they are then."""

    def answer(route: Any) -> None:
        if route.request.method != "GET":
            route.fallback()
            return
        route.fulfill(json=route.fetch().json() | {"projects": records})

    return answer


@pytest.mark.browser
def test_changes_of_all_projects_or_one_the_top_row_switches_and_resumes_and_projects_adds_and_removes(  # noqa: PLR0915 - a journey
    tmp_path: Path, monkeypatch, pds
) -> None:
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)  # the scheduler runs; no runner starts
    a, b = (registry.register(clone(tmp_path / n)) for n in ("alpha", "beta"))
    third = clone(tmp_path / "gamma")
    with serve() as (machine, _server, base), page_at(base, pds) as page:
        page.goto(f"{base}/#token=t")
        expect(page.locator("#changes")).to_contain_text("alpha-1")  # All: every project's Changes
        expect(page.locator("#changes")).to_contain_text("beta-1")
        expect(page).to_have_url(f"{base}/")
        expect(page.locator("#changes .project")).to_have_text(["alpha", "beta"])
        head = page.locator("#changes .card .top").first  # a card's header is not styled as the top row
        assert head.evaluate("e => getComputedStyle(e).borderBottomStyle") == "none"
        expect(page.locator("#machine .paused")).to_contain_text("2 Changes would continue")
        expect(page.locator("#changes")).to_contain_text("Delivery is paused: continues after Resume")
        top = page.locator("#top")  # the project and Pause; the pause banner sits under it
        pds.pick(top, "Project", b.id)
        expect(page.locator("#changes")).to_contain_text("beta-1")
        expect(page.locator("#changes")).not_to_contain_text("alpha-1")
        expect(page.get_by_role("link", name="Backlog")).to_have_attribute("href", f"/backlog?project={b.id}")
        page.locator("#changes a.open").first.click()
        expect(page).to_have_url(f"{base}/?project={b.id}&change={b.id}%2Fbeta-1")
        page.reload()
        expect(pds.select(top, "Project")).to_have_js_property("value", b.id)
        page.get_by_role("button", name="Resume").click()
        expect(page.locator("#machine .paused")).to_have_count(0)
        assert (machine.paused, registry.load().resumed_at is not None) == (False, True)
        pause = page.get_by_role("button", name="Pause Delivery")
        tip = top.locator("p-button", has=pause)  # the tooltip is on the PDS button, around its inner button
        expect(tip).to_have_attribute("title", re.compile("may still update"))  # TD-288
        pause.click()
        expect(page.locator("#machine .paused")).to_contain_text("Delivery is paused: 2 Changes would continue")
        stop = page.get_by_role("button", name="Pause and stop when idle")
        expect(page.locator("#machine p-button", has=stop)).to_have_attribute("title", re.compile("stops"))
        stop.click()
        pds.answer(page, "Pause and stop")
        expect(page.locator("#machine .paused")).to_contain_text("OwlBear stops once nothing runs")
        assert (machine.paused, machine.ending) == (True, True)
        page.get_by_role("button", name="Resume").click()
        expect(page.locator("#machine .paused")).to_have_count(0)
        assert (machine.paused, machine.ending) == (False, False)
        page.get_by_role("button", name="Menu").click()  # Projects adds and removes (D-01M63C8DA1D95Z7M9ZYWVYYNF7)
        page.locator("p-drilldown").get_by_role("link", name="Projects").click()
        expect(page).to_have_url(f"{base}/projects?project={b.id}")
        page.request.post(
            f"{base}/api/next/projects", data={"path": str(third)}, headers={"Authorization": "Bearer t"}
        )  # Add a project's dialog has its own tests
        page.reload()
        added = next(p for p in registry.load().projects if p.path == str(third))
        expect(pds.select(top, "Project").locator(f'p-select-option[value="{added.id}"]')).to_have_text("gamma")
        pds.pick(top, "Project", added.id)
        expect(page).to_have_url(f"{base}/projects?project={added.id}")
        gamma = page.get_by_role("listitem", name="gamma")
        expect(gamma.locator("p-tag")).to_have_text("shown now")
        gamma.get_by_role("button", name="Remove project").click()
        expect(pds.modal(page)).to_contain_text("nothing is deleted")
        pds.answer(page, "Remove project")
        expect(page).to_have_url(f"{base}/projects")  # back to All
        assert [p.id for p in registry.load().projects] == [a.id, b.id]
        expect(page.locator("#projects > li")).to_have_count(2)
        page.locator("#top").get_by_role("link", name="Backlog").click()
        expect(page).to_have_url(f"{base}/backlog")  # the backlog too shows all projects (TD-241)
        page.get_by_role("button", name="Menu").click()
        page.locator("p-drilldown").get_by_role("button", name="Settings").click()
        page.locator("p-drilldown").get_by_role("link", name="Overview").click()
        expect(page).to_have_url(f"{base}/config?project={a.id}#overview")  # a project page opens the first project
        page.goto(f"{base}/memory")  # under All, the link to the Memory settings keeps the Global layer it names
        page.get_by_role("link", name="Memory settings").click()
        expect(page).to_have_url(f"{base}/config?project={a.id}&layer=global#memory")


OWLBEAR_ORIGIN = "https://github.com/maba-pag/owlbear.git"


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1280])
def test_owlbears_own_project_shows_as_owlbear_apart_and_first_wherever_projects_are_listed(
    tmp_path: Path, monkeypatch, pds, shared_repo, width: int
) -> None:
    """D-01M5ZGGSMKBZ830H8FQSPHH5BN, D-01M6JZQEEAXBNNH9P05HT7JNH2: the project whose data folder is owlbear/, added
    after a consumer, shows as OwlBear with its tag in its own section above the consumer projects, first in the
    picker, and as OwlBear on Changes, where it is still reached by its id."""
    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    registry.register(clone(tmp_path / "alpha"))
    own = registry.register(clone(tmp_path / "mine", origin=OWLBEAR_ORIGIN))
    with browsing(monkeypatch, pds, width) as (page, base):
        said = errors(page)
        page.goto(f"{base}/projects#token=t")
        expect(page.locator("#page h2")).to_have_text(["OwlBear", "Consumer projects", "Add a project"])
        expect(page.locator("#own > li h3")).to_have_text(["OwlBear"])
        expect(page.locator("#own > li p-tag")).to_have_text(["OwlBear's own"])
        expect(page.locator("#projects > li h3")).to_have_text(["alpha"])
        expect(page.locator("#projects p-tag")).to_have_count(0)
        picker = pds.select(page.locator("#top"), "Project").locator("p-select-option")
        expect(picker).to_have_text(["All projects", "OwlBear", "alpha"])
        assert targets(page.locator("#page p-button, #page p-input-text input")) == []
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        page.goto(f"{base}/#token=t")
        card = page.locator("#changes li.card", has_text="mine-1")
        expect(card.locator(".project")).to_have_text("OwlBear")
        expect(card.locator("p-tag", has_text="OwlBear's own")).to_have_count(1)
        other = page.locator("#changes li.card", has_text="alpha-1")
        expect(other.locator("p-tag", has_text="OwlBear's own")).to_have_count(0)
        card.locator("a.open").click()
        expect(page).to_have_url(f"{base}/?change={own.id}%2Fmine-1")
        expect(page.locator("#detail")).to_contain_text("in OwlBear")
        page.go_back()
        page.get_by_role("button", name="New Change").click()
        chooser = pds.select(page.locator("#choose"), "Shape the new Change in").locator("p-select-option")
        expect(chooser).to_have_text(["alpha", "OwlBear"])
        page.goto(f"{base}/projects#token=t")
        page.get_by_role("listitem", name="OwlBear").get_by_role("button", name="Remove project").click()
        expect(pds.modal(page)).to_contain_text("Remove OwlBear?")
        pds.answer(page, "Remove project")
        expect(page.locator("#page > [role=status]")).to_contain_text("Removed OwlBear; nothing in")
        expect(page.get_by_role("listitem", name="alpha").get_by_role("button", name="Remove project")).to_be_focused()
        expect(page.locator("#own")).to_have_count(0)
        assert said == []


@pytest.mark.browser
@pytest.mark.timeout(90)  # its end waits three times the 5 s the page gives a project that does not answer
def test_two_projects_with_one_slug_stay_apart_in_list_detail_actions_and_links(
    tmp_path: Path, monkeypatch, pds
) -> None:
    a, b = (registry.register(clone(tmp_path / n, "same")) for n in ("alpha", "beta"))
    with browsing(monkeypatch, pds) as (page, base):
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base}/#token=t")
        cards = page.locator("#changes li.card")
        expect(cards).to_have_count(2)
        cards.filter(has_text="beta").locator("a.open").click()
        expect(page).to_have_url(f"{base}/?change={b.id}%2Fsame")
        expect(page.locator("#detail")).to_contain_text("in beta")
        page.reload()
        expect(page.locator("#detail")).to_contain_text("in beta")
        page.locator("#detail").get_by_role("button", name="Pause").click()
        expect(page.locator("#started")).to_contain_text("Pause requested")
        paused = {Path(p.path).name: Store.open(Path(p.path)).read("same").intent.paused_at for p in (a, b)}
        assert (paused["alpha"], paused["beta"] is not None) == (None, True)  # only beta's Change
        page.go_back()
        expect(page).to_have_url(f"{base}/")
        page.get_by_role("button", name="New Change").click()
        chooser = pds.select(page.locator("#choose"), "Shape the new Change in")
        expect(chooser).to_have_js_property("value", a.id)
        page.get_by_role("button", name="Cancel").click()
        expect(page.locator("#choose")).to_have_count(0)
        page.get_by_role("button", name="New Change").click()
        pds.pick(page.locator("#choose"), "Shape the new Change in", b.id)
        page.get_by_role("button", name="Continue").click()
        pds.answer(page, "Not now")
        expect(page.locator("#choose")).to_have_count(0)  # declined: nothing is left to click
        _alpha_does_not_answer(page, base, a.id, b.id)


def _alpha_does_not_answer(page, base: str, alpha: str, beta: str) -> None:
    changes = f"**/p/{alpha}/api/next/changes"
    page.route(changes, lambda r: r.fulfill(status=503, json={"detail": "stopping"}))
    expect(page.locator("#notes")).to_contain_text("alpha: not read just now (stopping)")
    expect(page.locator("#changes li.card")).to_have_count(2)  # its Changes stay as last read; beta's go on
    page.goto(f"{base}/?change={alpha}%2Fsame")  # a link into the project that does not answer just now
    expect(page.locator("#notes")).to_contain_text("alpha: not read just now")
    page.unroute(changes)
    expect(page.locator("#detail")).to_contain_text("in alpha")  # kept, and opened once it answers
    assert page.evaluate("location.search") == f"?change={alpha}%2Fsame"
    theirs = page.locator("#changes li.card", has_text="beta")
    expect(theirs.locator(".top p-tag")).to_have_text("Paused")
    page.route(changes, lambda _r: None)  # up, yet never answers: beta's Changes go on all the same
    resume = f"{base}/p/{beta}/api/next/changes/same/intent"
    assert page.request.post(resume, data={"intent": "resume"}, headers={"Authorization": "Bearer t"}).ok
    expect(page.locator("#notes")).to_contain_text("alpha: not read just now (Delivery is slow", timeout=30000)
    expect(theirs.locator(".top p-tag")).not_to_have_text("Paused", timeout=30000)
    expect(page.locator("#error")).to_be_hidden()
    expect(page.locator("#detail")).to_have_class("stale")  # alpha's: not shown as freshly read
    theirs.locator("a.open").click()
    expect(page.locator("#detail:not(.stale)")).to_contain_text("in beta", timeout=30000)


class Chats:
    """The shaping chat's launcher in every project: each call's folder and prompt, held until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[Path, str]] = []
        self.release, self.ending = threading.Event(), {"state": "open"}

    def __call__(self, repo: Path, _role: object, prompt: str) -> dict[str, str]:
        self.calls.append((repo, prompt))
        assert self.release.wait(30)
        return self.ending


def chats(monkeypatch) -> Chats:
    """Every project host the machine host starts opens its chats on one recorder, with no gap between launches."""
    chats = Chats()
    monkeypatch.setattr(api, "LAUNCH_GAP", 0)
    monkeypatch.setattr(api, "create_app", partial(api.create_app, launch=chats, which=lambda _n: "/bin/code"))
    return chats


def shaping(path: Path, title: str, slug: str = "same", **update: object) -> None:
    """Write *slug*, handle c1, shaping brief v1 called *title*; *update* changes the Change."""
    store = Store.open(path)
    brief = Brief(version=1, title=title, outcome=f"{title}: what the Change gives.")
    with store.lock(slug) as lock:
        c = Change(slug=slug, handle="c1", brief=brief, step=Step(kind=StepKind.SHAPE))
        store.write(lock, c.model_copy(update=update))


def opened(page: Page, base: str, of: str, slug: str = "same") -> None:
    page.goto(f"{base}/#token=t")
    page.goto(f"{base}/?change={of}%2F{slug}")


REVISE = "Revise the brief in a new chat"


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser's journey through three launches; a loaded runner needs more than 30 s
def test_the_brief_offers_a_new_shaping_chat_and_says_how_it_went(tmp_path: Path, monkeypatch, pds) -> None:
    launched = chats(monkeypatch)
    alpha = registry.register(clone(tmp_path / "alpha", "same"))
    shaping(Path(alpha.path), "Alpha brief")
    with browsing(monkeypatch, pds) as (page, base):
        opened(page, base, alpha.id)
        revise = page.locator("#detail").get_by_role("button", name=REVISE)
        expect(revise).to_be_visible()
        pds.settled(page)
        box = revise.bounding_box()
        assert box and box["width"] >= 24 and box["height"] >= 24  # noqa: PT018 - one target size
        revise.click()
        expect(pds.modal(page)).to_contain_text("Revise brief v1 in a new chat?")
        pds.settled(page)
        for key in ["Shift+Tab"] * 3 + ["Tab"] * 3:  # the dialog keeps focus at both ends
            page.keyboard.press(key)
            assert page.evaluate(pds.INSIDE), key
        pds.answer(page, "Not now")
        assert REVISE in page.evaluate("document.activeElement?.textContent ?? ''")  # focus back on the button
        assert launched.calls == []
        revise.click()
        pds.answer(page, "Open the chat")
        expect(page.locator("#started")).to_have_text("Opening the shaping chat…")
        expect(page.locator("#detail p-button", has_text=REVISE)).to_have_js_property("loading", value=True)
        until(page, lambda: launched.calls)
        launched.release.set()
        expect(page.locator("#started")).to_have_text("A chat opened in VS Code to revise c1.")

        approved = Brief(version=1, approved_version=1, title="Alpha brief", outcome="Alpha brief: back to shaping.")
        shaping(Path(alpha.path), "Alpha brief", brief=approved)  # approved, then sent back to its brief
        launched.ending = {"state": "failed", "reason": "the Copilot chat did not start (unbound: x)"}
        again = page.locator("#detail section.info").get_by_role("button", name=REVISE)
        expect(again).to_be_visible(timeout=15000)
        again.click()
        pds.answer(page, "Open the chat")
        expect(page.locator("#started")).to_contain_text(
            "Could not open the chat to revise c1: the Copilot chat did not"
        )
        expect(page.locator("#started code")).to_contain_text("code chat -m")

        layer = Store.open(Path(alpha.path)).config_path
        layer.write_text("{")
        # the project's work now waits for its settings (#808): the button is held and says why
        expect(again).to_be_disabled(timeout=15000)
        expect(page.locator("#detail section.info p-button", has_text=REVISE)).to_have_attribute(
            "title",
            re.compile(
                rf"settings can't be read: state of {re.escape(str(layer))} is unreadable: .*JSONDecodeError",
                re.DOTALL,
            ),
        )
        assert len(launched.calls) == 2


@pytest.mark.browser
def test_a_shaping_chat_that_could_not_open_says_the_host_s_whole_error(
    tmp_path: Path, monkeypatch, pds, whole_error
) -> None:
    """#971: a refused upgrade of the published agent host reaches the shaping launch's line whole, its note too."""
    refused = InvalidHandshake(whole_error)
    refused.add_note("NOTE-MARK")

    def upgrade(*_a: object, **_k: object) -> None:
        raise refused

    monkeypatch.setattr(api, "LAUNCH_GAP", 0)
    monkeypatch.setattr(api, "create_app", partial(api.create_app, which=lambda _n: "/bin/code"))
    monkeypatch.setattr(
        ahp, "endpoint", lambda: {"endpoint": {"path": str(tmp_path / "h.sock")}, "connectionToken": "t"}
    )
    monkeypatch.setattr(ahp, "unix_connect", upgrade)
    monkeypatch.setattr(readiness, "shaper_path", lambda _home: None)
    monkeypatch.setattr(vscode_adapter, "launch_code_chat", lambda _args, _cwd: None)
    monkeypatch.setattr(vscode_adapter, "START", 0.0)
    alpha = registry.register(clone(tmp_path / "alpha", "same"))
    shaping(Path(alpha.path), "Alpha brief")
    detail = (
        "HostError: VS Code published no agent host within 0 s; before that, the published agent host failed: "
        f"HostError: upgrade refused: InvalidHandshake: {whole_error}\nNOTE-MARK"
    )
    with browsing(monkeypatch, pds) as (page, base):
        broke = errors(page)
        opened(page, base, alpha.id)
        page.locator("#detail").get_by_role("button", name=REVISE).click()
        pds.answer(page, "Open the chat")
        command = page.locator("#started code")
        expect(command).to_be_visible(timeout=15000)
        said = f"the Copilot chat did not start (error: {detail}); run this in {alpha.path}"
        expected = f"Could not open the chat to revise c1: {said}. Copy this command: {command.text_content()}"
        assert page.locator("#started").text_content() == expected
        assert broke == []


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser and the machine host; a loaded runner needs more than 30 s
def test_a_failed_shaping_launch_shows_its_warning_whole(tmp_path: Path, monkeypatch, pds, whole_error) -> None:
    """P19 (#971): what Delivery could not undo is said beside a failed launch too, whole."""
    launched = chats(monkeypatch)
    reason = "the Copilot chat did not start (unbound: x)"
    launched.ending = {"state": "failed", "reason": reason, "warning": whole_error}
    launched.release.set()
    alpha = registry.register(clone(tmp_path / "alpha", "same"))
    shaping(Path(alpha.path), "Alpha brief")
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        opened(page, base, alpha.id)
        page.locator("#detail").get_by_role("button", name=REVISE).click()
        pds.answer(page, "Open the chat")
        started = page.locator("#started")
        expect(started.locator("code")).to_have_count(1, timeout=15000)
        command = started.locator("code").text_content()
        assert started.text_content() == (
            f"Could not open the chat to revise c1: {reason}. Note: {whole_error}. Copy this command: {command}"
        )
        assert said == []


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser and the machine host; a loaded runner needs more than 30 s
def test_a_failed_host_pass_is_noted_whole_on_the_changes_page(tmp_path: Path, monkeypatch, pds, whole_error) -> None:
    """P18 (#971): the project's scheduler pass that failed is noted above its Changes with its whole error."""
    error = RuntimeError(whole_error)
    error.add_note("a note added on the way up")

    def failing(_self: Host, _slug: str, _now: object) -> bool:  # observing the project's Change
        raise error

    monkeypatch.setattr(Host, "_one", failing)
    registry.register(clone(tmp_path / "alpha", "same"))
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        page.goto(f"{base}/#token=t")
        notes = page.locator("#notes p-text")
        expect(notes).to_have_count(1, timeout=15000)
        whole = f"RuntimeError: {whole_error}\na note added on the way up"
        assert notes.all_text_contents() == [f"The host's last pass failed: {whole}"]
        assert said == []


PARTS = ("happened", "do", "why", "choices", "evidence")  # a card's reading order


def unclipped(said: Any) -> bool:
    return said.evaluate("e => e.scrollHeight <= e.clientHeight && getComputedStyle(e).overflow === 'visible'")


def unfolded(card: Any, whole: str) -> None:
    """*card*'s evidence, folded closed until opened, then *whole*, every path and line unclipped."""
    fold = card.locator("[data-part=evidence]")
    expect(fold).not_to_have_attribute("open", "")
    fold.locator("summary").click()  # its own click, above the card's stretched link
    expect(fold).to_have_attribute("open", "")
    said = fold.locator("p")
    assert said.text_content() == whole
    assert unclipped(said)


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser and the machine host; a loaded runner needs more than 30 s
def test_a_blocked_or_unreadable_changes_card_shows_its_whole_error(
    tmp_path: Path, monkeypatch, pds, whole_error
) -> None:
    """R1 (#971): a card that says why its Change stopped keeps every path and line of the error, unclipped: a blocker's
    folded as its evidence, an unloadable Change's whole and unfolded. That card names its Change by the handle its
    record still holds, else by its slug, labelled as one."""
    alpha = registry.register(clone(tmp_path / "alpha", "stuck"))
    folder = f"{alpha.path}/.owlbear/changes"
    now = datetime.now(UTC)
    shaping(Path(alpha.path), "Stuck brief", "stuck", step=Step(kind=StepKind.SHAPE, started_at=now),
            blocked=runner_end.block({9: ""}, now))  # fmt: skip
    shaping(Path(alpha.path), "Broken brief", "broken")
    with Store.open(Path(alpha.path)).lock("nameless") as lock:  # a record that names no handle
        Store.open(Path(alpha.path)).write(lock, Change(slug="nameless", step=Step(kind=StepKind.SHAPE)))
    pids = OSError(13, whole_error, f"{folder}/stuck/step-pids.json")
    pids.add_note(f"a note naming {folder}/stuck")
    broken = {
        slug: StoreError(f"{whole_error}\nunreadable: {folder}/{slug}/change.json") for slug in ("broken", "nameless")
    }
    for error in broken.values():
        error.add_note("a note added on the way up")

    def recorded(*_args: object) -> None:
        raise pids

    def read(self: Store, slug: str, *args: object, **kwargs: object) -> Change:
        if slug in broken:
            raise broken[slug]
        return reading(self, slug, *args, **kwargs)

    reading = Store.read
    monkeypatch.setattr(host_leftovers.step_pids, "recorded", recorded)
    monkeypatch.setattr(Store, "read", read)
    with browsing(monkeypatch, pds, required=True) as (page, base):
        said = errors(page)
        page.goto(f"{base}/#token=t")
        cards = {k: page.locator("li.card", has=page.locator(f'a[data-key$="/{k}"]')) for k in ("stuck", *broken)}
        stuck = cards["stuck"]
        expect(stuck.locator("[data-part=why]")).to_have_text(runner_end.block("", now).explanation, timeout=15000)
        unfolded(stuck, f"the step's recorded processes could not be read: {failure(pids)}")
        for slug, name in (("broken", "c1"), ("nameless", "slug: nameless")):
            card = cards[slug]
            expect(card.locator("a.open")).to_have_text(name)  # the handle its record holds, else the slug, labelled
            why = card.locator("[data-part=why]")
            expect(why).to_contain_text("StoreError")
            assert why.text_content() == failure(broken[slug])
            expect(card.locator("[data-part=happened]")).to_have_count(0)  # its tag alone says it stopped
            expect(card.locator("[data-part=evidence]")).to_have_count(0)  # its diagnostic whole, never folded
            expect(why).to_be_visible()
            assert unclipped(why)
            expect(card).not_to_contain_text("waiting")  # its stop is made as it is read: no wait start
        assert said == []


ERRING = [
    "retrying",
    "waited-out",
    "pulled-back",
    "pulled-back-look",
    "exhausted",
    "asked",
    "stopped",
    "blocker",
    "start-failure",
    "host-down",
    "usage-gate",
    "paused-gate",
    "consent",
    "report-result",
    "act-in-github",
    "approve-brief",
    "shaping-chat",
    "reviewer",
    "ci",
    "last-try-failed",
    "slot-failed",
    "starting-failed",
    "denied",
    "paused",
    "paused-stopped",
    "delivery-paused",
]
EXPLAINED, ACTION = "GitHub refused the push.", "Grant the token push rights"
EARLIER = "local main is behind: main was checked out elsewhere"  # an earlier pull-back's reason
CLEAN = BriefRead(policy=RoundPolicy(), snapshot=Snapshot(version=1, items={}), verdicts=[Verdict(round=1, version=1)])
AGO = r"\d+ \S+ ago"
# the kinds whose card shows how long the owner has waited, from the wait start its Change records; two exactly
WAITS = {"asked", "exhausted", "consent", "stopped", "blocker", "usage-gate", "approve-brief", "shaping-chat",
         "report-result", "act-in-github"}  # fmt: skip
WAITED = {"stopped": "1 day 22 h", "usage-gate": "2 h"}


def rest(said: str) -> re.Pattern[str]:
    """What happened, as a card says it: its stage left out where the card's step line or tag says it."""
    return re.compile(rf"^(?:[^\u00b7]+ \u00b7 )?{said}$")


def _stop(reason: str, now: datetime) -> Stop:
    """A stop recorded with its explanation apart from its evidence: the whole error."""
    whole = f"{EXPLAINED}\n\nDetails: {reason}"
    return Stop(
        kind=ErrorKind.STATE,
        reason=whole,
        explanation=EXPLAINED,
        evidence=reason,
        action=ACTION,
        resume="GitHub takes the push",
        at=now,
    )


def _waits(waiting: Waiting, who: str, reason: str, now: datetime) -> dict[str, Any]:
    return {"outcome": Outcome(exit=Exit.PENDING, waiting=waiting, who=who, reason=reason, at=now)}


def _erring(kind: str, reason: str, now: datetime) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """The Change of *kind*: its fields, the parts its card reads (a pattern or text each; absent parts are not
    named), and what the host's activity read says of it beyond what it observes (runner-only states)."""
    # stopped long before its outcome's moment: the card's wait counts from the stop
    stop = _stop(reason, now).model_copy(update={"at": now - timedelta(hours=46, minutes=30)})
    stopped = {"outcome": Outcome(exit=Exit.STOP, who="you", at=now - timedelta(minutes=20)), "stop": stop}
    # its tag says it stopped, and its step line which step: nothing else happened, so that part is absent
    told = {"do": f"Next: {ACTION}", "why": EXPLAINED, "evidence": reason}
    wake = now + timedelta(hours=1)
    question = Question(
        id="q1",
        step=StepKind.SHAPE,
        text=f"The step's model is unknown: {reason}",
        headline="The shape step's model is unknown, so its result was not accepted: run it again?",
        details=f"Usage: {reason}",
        options=[Option(id="retry", label="Run this step again", next="retry")],
        cause=cause_key(ErrorKind.LIVENESS, StepKind.SHAPE, USAGE_UNREAD),
    )
    gated = Outcome(
        exit=Exit.ASK,
        cause=question.cause,
        question="q1",
        reason=question.text,
        evidence_apart=True,
        at=now - timedelta(hours=2, minutes=30),
    )
    alive = {"runner_alive": True}
    capacity = cause_key(ErrorKind.CAPACITY, StepKind.BUILD, "rate-limit")
    waited = Outcome(exit=Exit.PENDING, cause=capacity, reason=reason, waiting=Waiting.NETWORK, wake_at=wake, at=now)
    episode = Budgets(causes={capacity: Budget(since=now - timedelta(minutes=5), attempts=3)})
    consent = Question(
        id="q1", step=StepKind.MERGE, text=f"Merge PR #13? {reason}", headline="Merge PR #13?", cause=loop.CONSENT
    )
    pulled = {
        "finished_at": now,
        "names": Names(target="main", pr=13),
        "pullback": Pullback(state="behind", reason=f"local main is behind: {reason}", at=now),
    }
    behind = {
        "happened": rest("merged PR #13"),
        "do": "Next: Pull on the Changes page",
        "why": f"local main is behind: {reason}",
    }
    choice = BriefDecision(id=new_id(), question=owner_look.QUESTION, answer=owner_look.ANSWER, origin="decided")
    looked = Brief(version=1, approved_version=1, ui=True, decisions=[choice], title="pulled-back-look brief")
    failed = {"outcome": Outcome(exit=Exit.RETRY, reason=reason, at=now)}
    cases: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {
        "retrying": (
            {"outcome": Outcome(exit=Exit.RETRY, cause="environment:network", reason=reason, wake_at=wake, at=now)},
            {
                "happened": rest(re.escape(f"retrying: environment:network (1 of {RETRY_LIMIT}) at {wake:%H:%M}")),
                "why": reason,
            },
            {},
        ),
        "waited-out": (
            {"step": Step(kind=StepKind.BUILD), "outcome": waited, "budgets": episode, "spend": Spend(credits=12.34)},
            {
                "happened": rest(rf"retrying \u00b7 capacity failing for 5 min, attempt 3, next try at {wake:%H:%M}"),
                "why": reason,
            },
            {},
        ),
        "pulled-back": (pulled, behind, {}),
        "pulled-back-look": (  # a real choice: its release look is ready
            {
                **pulled,
                "brief": looked.model_copy(update={"approved": [looked]}),
                "release_look": ReleaseLook(version=1, commit="a" * 40),
            },
            {
                **behind,
                "choices": "v9.9 is installed. Take your look at this Change. Pressing \u201cMark done\u201d "
                "acknowledges the release look and starts no work; the pull-back stays due.",
            },
            {},
        ),
        "stopped": (stopped, told, {}),
        "blocker": (
            {"step": Step(kind=StepKind.SHAPE, started_at=now), "blocked": runner_end.block({9: "python"}, now)},
            {
                **told,
                "do": "Next: End processes 9",
                "why": runner_end.block({9: ""}, now).explanation,
                "evidence": "9 (python)",
            },
            {},
        ),
        "start-failure": ({}, told, {"host_up": False, "start_failure": _stop(reason, now)}),
        "host-down": (
            {},
            {"happened": rest("Delivery is not running"), "do": "Next: Start Delivery"},
            {"host_up": False},
        ),
        "usage-gate": (
            {"questions": [question], "outcome": gated},
            {**told, "do": "Next: Run this step again", "why": question.headline, "evidence": question.details},
            {},
        ),
        "paused-gate": (
            {"questions": [question], "outcome": gated, "intent": Intent(paused_at=now)},
            {
                "happened": rest(f"stopped \u00b7 paused by you {AGO}"),
                "do": "Next: Run this step again \u00b7 Resume lifts only your pause",
                "why": question.headline,
                "evidence": question.details,
            },
            {},
        ),
        "consent": (
            {
                "questions": [consent],
                "outcome": Outcome(exit=Exit.ASK, cause=loop.CONSENT, question="q1", reason=consent.text, at=now),
            },
            {"do": "Next: Approve merge", "why": consent.headline},
            {},
        ),
        "report-result": (
            _waits(Waiting.PERSON_CHECK, "you", "open the page and report what you see", now),
            {
                "do": "Next: Report result",
                "why": "open the page and report what you see",
            },
            {},
        ),
        "act-in-github": (
            _waits(Waiting.OWNER_ACTION, "you", "merge the release branch by hand", now),
            {
                "do": "Next: Act in GitHub",
                "why": "merge the release branch by hand",
            },
            {},
        ),
        "approve-brief": (
            {
                **_waits(Waiting.CHAT, "you", "approve brief v1", now),
                "brief_read": CLEAN,
                "brief": Brief(version=1, challenged=1, title="approve-brief brief", outcome="What it gives."),
            },
            {"do": "Next: Approve brief", "why": "approve brief v1"},
            {},
        ),
        "shaping-chat": (
            _waits(Waiting.CHAT, "you", "the shaper revises brief v1 for F1", now),
            {
                "do": "Next: Continue in the shaping chat",
                "why": "the shaper revises brief v1 for F1",
            },
            {},
        ),
        "reviewer": (
            _waits(Waiting.REVIEWER, "github", "Copilot reviews PR #13", now),
            {"happened": rest(rf"waiting \(checked {AGO}\)"), "why": "Copilot reviews PR #13"},
            {},
        ),
        "ci": (  # beside an overlap recorded by the other Change's slug, which no record names by a handle
            {
                **_waits(Waiting.CI, "github", "2 of 5 running", now),
                "overlaps": [Overlap(other="gone-change", paths=["src/app.ts"])],
            },
            {"happened": rest(rf"waiting for CI \(checked {AGO}\)"), "why": "2 of 5 running"},
            {},
        ),
        "last-try-failed": (
            {"outcome": Outcome(exit=Exit.RETRY, reason=reason, at=now)},
            {"happened": re.compile(rf"reviewer active {AGO}$"), "why": f"last try failed: {reason}"},
            alive,
        ),
        "slot-failed": (
            failed,
            {"happened": rest(re.escape("waiting for a session slot (2 of 2)")), "why": f"last try failed: {reason}"},
            {"waiting_slot": "2 of 2"},
        ),
        "starting-failed": (
            failed,
            {"happened": rest("not running: starting reviewer"), "why": f"last try failed: {reason}"},
            {},
        ),
        "denied": (
            {"outcome": Outcome(exit=Exit.RETRY, denial="docker compose up", at=now)},
            # the step's verb alone: the card's heading names the Change, its status does not again
            {"happened": re.compile(r"^\S+$"), "why": "last denied: docker compose up"},
            alive,
        ),
        "paused": (
            {"intent": Intent(paused_at=now)},
            {"happened": rest(f"paused by you {AGO}"), "do": "Next: Resume"},
            {},
        ),
        "paused-stopped": (
            {**stopped, "intent": Intent(paused_at=now)},
            {
                **told,
                "happened": rest(f"stopped \u00b7 paused by you {AGO}"),
                "do": f"Next: {ACTION} \u00b7 Resume lifts only your pause",
            },
            {},
        ),
        "delivery-paused": (
            {"step": Step(kind=StepKind.BUILD)},
            {"happened": rest("Delivery is paused: continues after Resume"), "do": "Next: Resume Delivery"},
            {},
        ),
    }
    if kind in cases:
        return cases[kind]
    c = Change(slug=kind, handle="c1", step=Step(kind=StepKind.SHAPE))
    if kind == "exhausted":  # the same Delivery defect DEFECT_LIMIT times in a row asks with the error
        for _ in range(DEFECT_LIMIT):
            budgets.retry(c, loop.StepResult(exit=Exit.RETRY, cause="tooling:shape:adapter", reason=reason), now)
    else:  # a question with a failure-kind cause key that no budget spent: compact
        dispute = cause_key(ErrorKind.REVIEW, StepKind.SHAPE, "dispute-t1")
        asked = Question(step=StepKind.SHAPE, text=f"Keep the finding? {reason}", headline="Keep the finding?",
                         parts=[Part(label="Finding", text=reason)], cause=dispute)  # fmt: skip
        moves.ask(c, asked, now)
    fields = {"outcome": c.outcome, "questions": c.questions, "budgets": c.budgets}
    return fields, {"do": "Next: Answer", "why": c.questions[-1].headline}, {}


def _beyond(card: Any, parts: dict[str, Any], told: dict[str, Any], kind: str, reason: str) -> None:
    """What *card* of *kind* says beyond its parts' text: its choice's control, an overlap, its evidence opened, and
    what its detail says once."""
    page = card.page
    if "choices" in told:  # its own button, after why
        expect(parts["choices"]).to_contain_text(told["choices"])
        expect(parts["choices"].get_by_role("button", name="Mark done")).to_be_visible()
    if kind == "ci":
        expect(card).to_contain_text("overlaps with slug: gone-change: src/app.ts")
    if "evidence" in told:
        unfolded(card, told["evidence"])
    if kind == "waited-out":  # the failure's age and attempt and the spend once on the card, then once in the detail
        _once(card.text_content())
        card.locator("a.open").click()
        expect(page.locator("#detail .row.status")).to_contain_text("attempt 3")
        _once(page.locator("#detail").inner_text())
    if kind.startswith("pulled-back"):  # the detail's status line leaves the pull-back's reason to its notice
        card.locator("a.open").click()
        detail = page.locator("#detail")
        expect(detail.get_by_role("button", name="Pull")).to_be_visible()
        logged = detail.locator(".log li > span")
        expect(logged.filter(has_text=re.compile("^Local target branch left behind$"))).to_have_count(1)
        expect(logged.filter(has_text=EARLIER)).to_have_count(1)  # an earlier, distinct reason stays whole
        assert " ".join(detail.inner_text().split()).count(" ".join(reason.split())) == 1
        if "choices" in told:  # why, then the release look's choice
            note = detail.locator("p-inline-notification", has_text=reason.split("\n", maxsplit=1)[0])
            assert in_dom_order(note, detail.locator("[data-part=choices]"))


def _arranged(monkeypatch, kind: str, path: Path, seen: dict[str, Any]) -> None:
    """What the host observes of the Change *kind* in the project at *path* beyond its record."""
    if seen:
        _seen_as(monkeypatch, kind, seen)
    if kind == "blocker":  # the host still finds the last step's process
        monkeypatch.setattr(host_leftovers, "survivors", lambda *_a: {9: "python"})
    if kind == "pulled-back-look":
        _installed(path, monkeypatch)
    if kind.startswith("pulled-back"):  # an earlier pull-back's own reason, then the one its notice says, as logged
        store, said = Store.open(path), Store.open(path).read(kind).pullback.model_dump(mode="json")
        with store.lock(kind) as lock:
            for reason in (EARLIER, said["reason"]):
                store.log(lock, kind, {"event": "pullback"} | said | {"reason": reason})
    if kind == "consent":  # the host keeps the merge consent it asks for
        prefs = config.BASE.prefs.model_copy(update={"ask_before_merge": True})
        monkeypatch.setattr(config, "BASE", config.BASE.model_copy(update={"prefs": prefs}))


def _once(said: str) -> None:
    """*said* names the failure waited out, its age and its attempt, and the credits spent, once."""
    counts = (len(re.findall(r"failing for \d+ \S+", said)), said.count("attempt 3"), said.count("12.34 credits"))
    assert counts == (1, 1, 1), said


def _installed(path: Path, monkeypatch) -> None:
    """The project is OwlBear's own and its installed release v9.9 holds the Change: only that installation is
    read in place of this one's."""
    entry = ProfileEntry(state="known", value=owner_look.REPOSITORY)
    Store.open(path).write_profile(Profile(entries={profile.REPO: entry}))
    version = local_home.root() / local_home.VERSIONS / "v9.9"
    monkeypatch.setattr(release_look, "codebase", SimpleNamespace(ROOT=version / "serve/delivery-next/src/package"))
    monkeypatch.setattr(release_look, "_contains", lambda *_a: True)


def _seen_as(monkeypatch, slug: str, seen: dict[str, Any]) -> None:
    """The host's activity read of *slug* says *seen* beyond what it observes: a live runner active just now, or a
    host that is down."""
    observed = Host.activity

    def activity(self: Host, of: str) -> Any:
        found = observed(self, of)
        return replace(found, last_event_at=datetime.now(UTC), **seen) if of == slug else found

    monkeypatch.setattr(Host, "activity", activity)


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser and the machine host
@pytest.mark.parametrize("kind", ERRING)
def test_an_erring_changes_card_shows_its_whole_error(tmp_path: Path, monkeypatch, pds, whole_error, kind) -> None:
    """#971 and the card's one reading order: what happened and what the owner must do, why, what the card offers, then
    the shown stop's evidence, folded closed; a part with nothing to say is absent. An error shows whole, every path
    and line unclipped. A question, asked once retries ran out or not, shows only its headline: its details hold the
    error."""
    alpha = registry.register(clone(tmp_path / "alpha", kind))
    now, path = datetime.now(UTC), f"{alpha.path}/.owlbear/changes/{kind}/step-pids.json"
    reason = f"OSError: [Errno 13] {whole_error}: '{path}'\na note naming {path}"
    fields, told, seen = _erring(kind, reason, now)
    shaping(Path(alpha.path), f"{kind} brief", kind, **fields)
    _arranged(monkeypatch, kind, Path(alpha.path), seen)
    pulled = kind.startswith("pulled-back")  # its detail's Recent activity shows with the details
    with browsing(monkeypatch, pds, required=True, details=pulled) as (page, base):
        said = errors(page)
        page.goto(f"{base}/#token=t")
        if kind != "delivery-paused":
            page.locator("#machine").get_by_role("button", name="Resume").click()  # a paused Delivery says only that
        card = page.locator("li.card", has=page.locator(f'a[data-key$="/{kind}"]'))
        parts = {p: card.locator(f"[data-part={p}]") for p in PARTS}
        expect(parts[next(p for p in PARTS if p in told)]).to_have_count(1, timeout=15000)
        if "happened" in told:  # a part only restating the card's tag is absent
            expect(parts["happened"]).to_have_text(told["happened"])
        for p in PARTS:
            expect(parts[p]).to_have_count(1 if p in told else 0)  # an empty part is absent, never a placeholder
        assert in_dom_order(*(parts[p] for p in PARTS if p in told))
        if "do" in told:
            expect(parts["do"]).to_have_text(told["do"])
        why = parts["why"]
        if kind in {"exhausted", "asked"}:  # its headline whole, never clamped; the error stays in its details
            expect(why).to_have_text(told["why"])
            assert path not in card.text_content()
            expect(why).to_have_class(re.compile(r"\bwhole\b"))
        elif "why" in told:
            assert why.text_content() == told["why"]
            expect(why).to_be_visible()
            assert unclipped(why) or not (path in told["why"] or "evidence" in told)  # an error or a stop, whole
        waiting = card.locator("p.meta", has_text=re.compile(r"\bwaiting \d"))
        expect(waiting).to_have_count(1 if kind in WAITS else 0)
        if kind in WAITED:
            expect(waiting).to_contain_text(re.compile(rf"\bwaiting {WAITED[kind]}(?: \u00b7|$)"))
        _beyond(card, parts, told, kind, reason)
        assert said == []


@pytest.mark.browser
@pytest.mark.timeout(90)  # a real browser and the machine host
def test_a_changes_card_shows_only_overlaps_that_can_still_collide(tmp_path: Path, monkeypatch, pds) -> None:
    """#1436: an open Change's card shows its overlap with an open Change and none with a finished one; a finished
    Change's card, in Done, shows none. The records keep every overlap they recorded."""
    alpha = registry.register(clone(tmp_path / "alpha", "live"))
    path, now = Path(alpha.path), datetime.now(UTC)
    recorded = [Overlap(other=o, paths=[f"src/{o}.ts"]) for o in ("c2", "c3")]
    shaping(path, "Live brief", "live", overlaps=recorded)
    finished = {"handle": "c2", "step": Step(kind=StepKind.CLEANUP), "finished_at": now, "overlaps": recorded[1:]}
    shaping(path, "Merged brief", "merged", **finished)
    shaping(path, "Open brief", "open", handle="c3")
    with browsing(monkeypatch, pds, required=True) as (page, base):
        said = errors(page)
        page.goto(f"{base}/#token=t")
        live, merged = (page.locator("li.card", has=page.locator(f'a[data-key$="/{s}"]')) for s in ("live", "merged"))
        expect(live).to_contain_text("overlaps with c3: src/c3.ts", timeout=15000)
        expect(live).not_to_contain_text("overlaps with c2")
        page.locator("details.group > summary", has_text="Done").click()
        expect(merged).to_be_visible()
        expect(merged).not_to_contain_text("overlaps with")
        assert said == []
    assert Store.open(path).read("live").overlaps == recorded


@pytest.mark.browser
def test_a_brief_that_cannot_take_a_revision_shows_no_button(tmp_path: Path, monkeypatch, pds) -> None:
    alpha = registry.register(clone(tmp_path / "alpha", "planned"))
    approved = Brief(version=1, approved_version=1, title="Planned brief", outcome="Planned: approved and planned.")
    shaping(Path(alpha.path), "Planned brief", "planned", brief=approved, step=Step(kind=StepKind.PLAN))
    shaping(
        Path(alpha.path),
        "Challenged brief",
        "challenged",
        step=Step(kind=StepKind.SHAPE, mode="challenge"),
        brief_read=BriefRead(policy=RoundPolicy(), request=Request(version=1, round=1)),
    )
    with browsing(monkeypatch, pds) as (page, base):
        for slug, title in [("planned", "Planned brief"), ("challenged", "Challenged brief")]:
            opened(page, base, alpha.id, slug)
            expect(page.locator("#detail")).to_contain_text(title)
            pds.settled(page)
            expect(page.locator("#detail").get_by_role("button", name=REVISE)).to_have_count(0)


@pytest.mark.browser
def test_two_projects_whose_changes_share_a_handle_revise_the_one_clicked(tmp_path: Path, monkeypatch, pds) -> None:
    launched = chats(monkeypatch)
    a, b = (registry.register(clone(tmp_path / n, "same")) for n in ("alpha", "beta"))
    for p, title in [(a, "Alpha brief"), (b, "Beta brief")]:
        shaping(Path(p.path), title)
    with browsing(monkeypatch, pds) as (page, base):
        opened(page, base, b.id)
        expect(page.locator("#detail")).to_contain_text("in beta")
        page.get_by_role("button", name="New Change").click()  # its project chooser is left open
        expect(page.locator("#choose")).to_have_count(1)
        page.locator("#detail").get_by_role("button", name=REVISE).click()
        pds.answer(page, "Open the chat")
        expect(page.locator("#choose")).to_have_count(0)
        until(page, lambda: launched.calls)
        page.locator(f'#changes a[data-key="{a.id}/same"]').click()  # another c1 chosen while beta's chat opens
        expect(page.locator("#detail")).to_contain_text("in alpha")
        launched.release.set()
        expect(page.locator("#started")).to_have_text("A chat opened in VS Code to revise c1 in beta.")
        [(repo, prompt)] = launched.calls
        said = prompt.split(" in this project")[0]
        assert (Path(repo), said) == (Path(b.path), 'Continue Delivery Change c1 ("Beta brief")')
        page.goto(f"{base}/")
        page.get_by_role("button", name="New Change").click()
        expect(pds.select(page.locator("#choose"), "Shape the new Change in")).to_have_js_property("value", a.id)
        page.get_by_role("button", name="Continue").click()
        pds.answer(page, "Open the chat")
        expect(page.locator("#started")).to_have_text("A chat opened in VS Code to shape the new Change.")
        assert [(Path(r), p.startswith(api.START_PROMPT)) for r, p in launched.calls[1:]] == [(Path(a.path), True)]


@pytest.mark.browser
def test_show_details_holds_for_every_change_of_every_project(tmp_path: Path, monkeypatch, pds) -> None:
    a, b = (registry.register(clone(tmp_path / n)) for n in ("alpha", "beta"))
    with browsing(monkeypatch, pds) as (page, base):
        broke = errors(page)
        opened(page, base, a.id, "alpha-1")
        switch = page.locator("#details-switch")
        expect(switch).to_be_visible()
        expect(page.get_by_role("heading", name="Recent activity")).to_have_count(0)
        pds.settled(page)
        switch.click()
        expect(page.get_by_role("heading", name="Recent activity")).to_be_visible()
        page.goto(f"{base}/?change={b.id}%2Fbeta-1")
        expect(page.locator("#detail")).to_contain_text("beta-1")
        expect(page.get_by_role("heading", name="Recent activity")).to_be_visible()
        page.reload()
        expect(page.get_by_role("heading", name="Recent activity")).to_be_visible()
        pds.settled(page)
        page.locator("#details-switch").click()
        expect(page.get_by_role("heading", name="Recent activity")).to_have_count(0)
        assert broke == []


@pytest.mark.browser
@pytest.mark.timeout(60)  # a poll 5 s after the page loaded
def test_a_paused_page_runs_updates_now_and_shows_the_update_but_no_note_of_the_version_it_runs_on(pds) -> None:
    """TD-288, TD-352: Run updates now on the paused bar; a page polled with the version that served it says nothing
    of that version and stays."""
    with serve() as (machine, _server, base):
        machine.updated = "v0.2"
        asked: list[bool] = []

        def run_now() -> dict:
            asked.append(True)
            machine.updater.state |= {
                "phase": "waiting",
                "detail": "waits for p: c1: a running step",
                "version": "v0.3",
            }
            return machine.updater.read()

        machine.updater.run_now = run_now
        with page_at(base, pds) as page:
            answers = Answers("ok")
            page.route(f"{base}/api/next/projects", answers)
            page.goto(f"{base}/#token=t")
            expect(page.locator("#machine").get_by_role("button", name="Resume")).to_be_visible()
            page.evaluate("window.unreloaded = true")
            polled = answers.asked
            until(page, lambda: answers.asked > polled)
            page.wait_for_timeout(1000)
            expect(page.locator("#update-done")).to_have_count(0)
            assert page.evaluate("window.unreloaded") is True
            page.get_by_role("button", name="Run updates now").click()
            pds.answer(page, "Run updates now")
            expect(page.locator("#update-state")).to_contain_text(
                "Update to v0.3: waiting · waits for p: c1: a running step"
            )
            assert asked == [True]
            page.reload()
            expect(page.locator("#update-state")).to_be_visible()
            expect(page.locator("#update-done")).to_have_count(0)


@pytest.mark.browser
@pytest.mark.timeout(60)  # polls 5 s apart
def test_a_page_without_an_edit_loads_itself_again_on_the_version_a_poll_says_and_then_says_nothing(pds) -> None:
    """A poll says OwlBear runs another version than the one that served the page: with no unsaved edit the page loads
    itself again, starting from that answer as from a first read's, and is then on that version."""
    with serve() as (machine, _server, base):
        machine.updated = "v0.2"
        with page_at(base, pds) as page:
            answers = Answers("ok")
            page.route(f"{base}/api/next/projects", answers)
            page.goto(f"{base}/#token=t")
            resume = page.locator("#machine").get_by_role("button", name="Resume")
            expect(resume).to_be_visible()
            page.evaluate("window.unreloaded = true")
            with page.expect_event("load", timeout=8000):  # the poll that says v0.3; every read after it waits
                answers.said, answers.then = ["ok"], "hold"
                machine.updated = "v0.3"
            assert page.evaluate("window.unreloaded") is None
            expect(resume).to_be_visible()  # no read of this document was answered: the handed answer shows it
            until(page, lambda: answers.held)
            page.evaluate("window.unreloaded = true")
            answers.then, polled = "ok", answers.asked
            answers.held.pop().fallback()
            until(page, lambda: answers.asked > polled)  # a further poll, answered with v0.3
            page.wait_for_timeout(1000)
            expect(page.locator("#update-done")).to_have_count(0)
            assert page.evaluate("window.unreloaded") is True


@pytest.mark.browser
@pytest.mark.timeout(90)  # polls 5 s apart
@pytest.mark.parametrize("where", ["settings", "projects"])
def test_a_page_with_an_unsaved_edit_offers_reload_on_the_version_a_poll_says(
    tmp_path: Path, monkeypatch, pds, where: str
) -> None:
    """With an unsaved edit the page stays on the old version and says so in the machine bar, also when the owner is
    in the top row; Reload loads it again from the newest answer, dropping the edit, as does the next poll once the
    edit is gone."""
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)
    a = registry.register(clone(tmp_path / "alpha"))
    with serve() as (machine, _server, base), page_at(base, pds) as page:
        machine.updated = "v0.2"
        answers = Answers("ok")
        page.route(f"{base}/api/next/projects", answers)
        page.goto(f"{base}{f'/config?project={a.id}' if where == 'settings' else '/projects?add=1'}#token=t")
        kept, restore = typed(page, pds, where)
        if where == "settings":  # the owner is in the top row, where routine polls never render
            pds.select(page.locator("#top"), "Project").get_by_role("combobox").focus()
        page.evaluate("window.unreloaded = true")
        machine.updated = "v0.3"
        note = page.locator("#machine #update-done")
        expect(note).to_contain_text("OwlBear now runs v0.3", timeout=8000)
        expect(note).to_contain_text("This page still runs the old version")
        expect(note).to_contain_text("Reload loads the new one and discards unsaved edits")
        expect(note.get_by_role("button", name="OK")).to_have_count(0)
        kept()
        assert page.evaluate("window.unreloaded") is True
        if where == "settings":
            with page.expect_event("load", timeout=8000):  # on the next poll once the edit is gone
                restore()
        else:
            page.keyboard.press("Escape")
            expect(page.get_by_role("dialog")).to_have_count(0)
            answers.then = "hold"  # every read of the new document waits
            with page.expect_event("load", timeout=8000):
                note.get_by_role("button", name="Reload").click()
            expect(page.locator("#machine").get_by_role("button", name="Resume")).to_be_visible()  # the handed answer
            expect(pds.modal(page).get_by_role("textbox", name="Name")).to_have_value("")
            until(page, lambda: answers.held)
            answers.then = "ok"
            answers.held.pop().fallback()
        assert page.evaluate("window.unreloaded") is None
        page.evaluate("window.unreloaded = true")
        polled = answers.asked
        until(page, lambda: answers.asked > polled)
        page.wait_for_timeout(1000)
        expect(note).to_have_count(0)
        assert page.evaluate("window.unreloaded") is True


@pytest.mark.browser
def test_an_announced_update_counts_down_on_every_page_and_postpone_cancels_it(pds) -> None:
    """TD-301: open pages announce it 2 minutes ahead with Postpone; Postpone is use."""
    with serve() as (machine, _server, base):
        machine.auto.target, machine.auto.deadline = "v0.3", machine.auto.mono() + 105
        with page_at(base, pds) as page:
            page.goto(f"{base}/#token=t")
            expect(page.locator("#update-announce")).to_contain_text("OwlBear updates to v0.3 in 1:4")
            page.locator("#update-announce").get_by_role("button", name="Postpone").click()
            expect(page.locator("#update-announce")).to_have_count(0)
            assert machine.auto.deadline is None


PACK = {
    "install": {"state": "missing", "version": "v0.2", "pack": "impeccable-4.8.0.1", "detail": "", "at": None},
    "release": {"state": "newer", "version": "v0.3", "pack": "impeccable-4.9.0.1", "running_pack": "impeccable-4.8.0.1",
                "checked_at": "2026-10-17T04:00:00+00:00", "detail": ""},
}  # fmt: skip


@pytest.mark.browser
def test_every_page_shows_the_impeccable_banners_and_install_says_refused_running_and_done(pds) -> None:
    """D-01M61GW2EAHFFRFHF014A14K98: Install while this version's pack is missing; Update now for a newer one."""
    with serve() as (machine, _server, base):
        state = {"install": dict(PACK["install"]), "release": dict(PACK["release"])}
        answers = iter([{"refused": "an update runs; it installs the pack of the version it takes"}, {}])

        def install() -> dict:
            said = next(answers)
            if not said:
                state["install"] = state["install"] | {"state": "installing"}
            return dict(state) | said

        machine.impeccable.read, machine.impeccable.install = (lambda: dict(state)), install
        with page_at(base, pds) as page:
            page.goto(f"{base}/#token=t")
            missing, newer = page.locator("#pack-install-banner"), page.locator("#pack-release-banner")
            expect(missing).to_contain_text("Impeccable (impeccable-4.8.0.1) that this OwlBear version, v0.2, pins "
                                            "is not installed on this machine")  # fmt: skip
            expect(newer).to_contain_text("OwlBear v0.3 carries a newer Impeccable (impeccable-4.9.0.1); this version "
                                          "pins Impeccable (impeccable-4.8.0.1). Checked ")  # fmt: skip
            page.set_viewport_size({"width": 375, "height": 800})
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
            missing.get_by_role("button", name="Install").click()
            expect(page.locator("#pack-install-said")).to_have_text(
                "Not installed now: an update runs; it installs the pack of the version it takes."
            )
            missing.get_by_role("button", name="Install").click()
            expect(missing).to_contain_text("Installing Impeccable (impeccable-4.8.0.1) for OwlBear v0.2…")
            state["install"] = None
            expect(page.locator("#pack-install-said")).to_have_text(
                "Impeccable is installed on this machine.", timeout=12000
            )  # the poll saw it end
            expect(missing).to_have_count(0)
            state["release"] = state["release"] | {"checked_at": None}
            page.goto(f"{base}/memory#token=t")  # every page
            expect(newer).to_contain_text("When it was checked is unknown.")
            expect(newer.get_by_role("link")).to_have_text("Updates → OwlBear")  # the pages' one separator
            newer.get_by_role("button", name="Update now").click()
            expect(pds.modal(page)).to_contain_text("Run updates now?")


@pytest.mark.browser
@pytest.mark.parametrize("fails", ["write", "removal"])
def test_the_shared_banner_says_an_install_failure_it_could_not_keep_whole(
    monkeypatch, capsys, pds, whole_error, fails
) -> None:
    """#951: a failed install's record that could not be written, or an ended one that could not be removed, says why
    whole on Updates and in the host's log."""
    path = local_home.root() / pack_files.PACKS / machine_impeccable.FAILED
    broken, write, unlink = [], Path.write_text, Path.unlink

    def writing(self, *args, **kwargs):
        if fails == "write" and self.name == f".{machine_impeccable.FAILED}.tmp":
            broken.append(self)
            raise OSError(whole_error)
        return write(self, *args, **kwargs)

    def unlinking(self, *args, **kwargs):
        if fails == "removal" and self == path:
            broken.append(self)
            raise OSError(whole_error)
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    with serve() as (machine, _server, base):
        running = versions.running()  # its pack is not installed here, so its failure applies
        machine.impeccable.failed(running, "cannot download")
        monkeypatch.setattr(Path, "write_text", writing)
        monkeypatch.setattr(Path, "unlink", unlinking)
        if fails == "write":
            machine.impeccable.failed(running, "cannot download again")
        else:
            machine.impeccable.ready(running)
        monkeypatch.setattr(Path, "write_text", write)
        monkeypatch.setattr(Path, "unlink", unlink)
        assert broken == [path.with_name(f".{machine_impeccable.FAILED}.tmp") if fails == "write" else path]
        unkept = f"the failure could not be {'kept in' if fails == 'write' else 'removed from'} {path}: OSError: "
        unkept += whole_error
        logged = capsys.readouterr().out
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/updates/owlbear#token=t")
            shown = page.locator("#pack-install-unkept")
            expect(shown).to_be_visible()
            assert shown.text_content().strip() == f"Impeccable: {unkept}"
            assert said == []
    line = r"^\d\d:\d\d:\d\dZ Impeccable: (.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"  # up to the host log's next line
    assert re.findall(line, logged, re.MULTILINE | re.DOTALL) == [unkept]


@pytest.mark.browser
@pytest.mark.parametrize("unread", ["versions", "pins"])
def test_updates_say_a_release_look_that_could_not_read_the_versions_whole(
    monkeypatch, capsys, pds, whole_error, unread
) -> None:
    """#971: the OwlBear check's look whose versions or newer pack could not be read says why whole on Updates ▸
    OwlBear and in the host's log."""
    error = versions.VersionError(whole_error)
    error.add_note("a note on the failure")

    def failing(*_args, **_kwargs):
        raise error

    if unread == "versions":
        monkeypatch.setattr(versions, "target", failing)
        detail = f"the versions could not be read: VersionError: {whole_error}\na note on the failure"
    else:
        monkeypatch.setattr(versions, "target", lambda _channel=None: versions.Choice("v9.9", "c" * 40))
        monkeypatch.setattr(versions, "pins", failing)
        detail = f"v9.9's Impeccable is unreadable: VersionError: {whole_error}\na note on the failure"
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    with serve() as (machine, _server, base):
        for _ in range(2):  # a failure shows after two in a row
            assert machine.checks.start("owlbear")
            assert machine.checks.drain(10)
        logged = capsys.readouterr().out
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/updates/owlbear#token=t")
            if unread == "versions":
                shown = page.locator("#check-failure")
                expect(shown).to_be_visible()
                told = r"The last\s+2 checks failed; the latest at [^\n]*?: "
                assert re.fullmatch(told + re.escape(f"{detail}."), shown.text_content())
            else:
                shown = page.locator("#check-latest")
                expect(shown).to_be_visible()
                assert shown.text_content() == f"v9.9 ({detail})"
            assert said == []
    line = r"^\d\d:\d\d:\d\dZ update check of OwlBear failed: (.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"
    assert re.findall(line, logged, re.MULTILINE | re.DOTALL) == ([detail] * 2 if unread == "versions" else [])


@pytest.mark.browser
def test_updates_owlbear_says_an_update_whose_versions_could_not_be_read_whole(
    monkeypatch, capsys, pds, whole_error
) -> None:
    """#971: an update whose look failed says why whole, its type and notes included, on Updates ▸ OwlBear and in the
    host's log."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    error = versions.VersionError(whole_error)
    error.add_note("a note on the failure")

    def failing(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(versions, "target", failing)
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    detail = f"the versions could not be read: VersionError: {whole_error}\na note on the failure"
    with serve() as (machine, _server, base):
        machine.updater._update()  # noqa: SLF001 - the update thread's work, run here
        logged = capsys.readouterr().out
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/updates/owlbear#token=t")
            shown = page.locator("#owlbear-state")
            expect(shown).to_be_visible()
            assert re.fullmatch(r"The update failed \([^)]*\): " + re.escape(detail), shown.text_content())
            assert said == []
    line = r"^\d\d:\d\d:\d\dZ update: failed: (.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"
    assert re.findall(line, logged, re.MULTILINE | re.DOTALL) == [detail]


@pytest.mark.browser
def test_updates_say_update_checks_that_started_afresh_whole(monkeypatch, capsys, pds, whole_error) -> None:
    """#951: update checks whose earlier results could not be read at the start say why whole on Updates and in the
    host's log."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    path = local_home.root() / update_checks.STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    broken, read = [], Path.read_text

    def reading(self, *args, **kwargs):
        if self == path:
            broken.append(self)
            raise OSError(whole_error)
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reading)
    unrestored = f"{path} is unreadable, so they start afresh: OSError: {whole_error}"
    with browsing(monkeypatch, pds) as (page, base):
        monkeypatch.setattr(Path, "read_text", read)
        assert broken == [path]
        logged = capsys.readouterr().out
        said = errors(page)
        page.goto(f"{base}/updates/owlbear#token=t")
        shown = page.locator("#check-settings")
        expect(shown).to_be_visible()
        told = (
            r"It looks [^\n]*\.\s+How often is set on Global in Settings: Machine\. Earlier check results were lost: "
        )
        assert re.fullmatch(told + re.escape(f"{unrestored}."), shown.text_content())
        assert said == []
    line = r"^\d\d:\d\d:\d\dZ update checks: (.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"  # up to the host log's next line
    assert re.findall(line, logged, re.MULTILINE | re.DOTALL) == [unrestored]


def _tick_fails_once(monkeypatch, machine: Machine, error: Exception, released: threading.Event) -> None:
    """Run *machine*'s update-check loop until its first look whether a check is due failed with *error*; its next
    look waits for *released*, so nothing clears it."""
    looks = []

    def ticking() -> None:
        looks.append(1)
        if len(looks) == 1:
            raise error
        released.wait()

    monkeypatch.setattr(update_checks, "TICK", 0.05)
    monkeypatch.setattr(machine.checks, "start", lambda _name: False)
    monkeypatch.setattr(machine.checks, "tick", ticking)
    threading.Thread(target=machine.checks.loop, daemon=True).start()
    for _ in range(200):
        if len(looks) > 1:
            return
        time.sleep(0.05)


@pytest.mark.browser
@pytest.mark.parametrize("failing", ["unkept", "unsettled", "unticked"])
def test_updates_say_update_checks_that_could_not_be_kept_set_or_looked_at_whole(
    monkeypatch, capsys, pds, whole_error, failing
) -> None:
    """#971: update checks whose results could not be written, whose machine settings could not be read, or whose
    look whether one is due failed say why whole on Updates and in the host's log."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    error = OSError(whole_error)
    error.add_note("a note on the failure")

    def raising(*_args, **_kwargs):
        raise error

    newer = {"newer": True, "current": "v3.0", "latest": "v999.0", "detail": "", "channel": "minor"}
    monkeypatch.setitem(update_checks.CHECKS, "owlbear", lambda: newer)
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    released = threading.Event()
    with serve() as (machine, _server, base):
        try:
            whole = f"OSError: {whole_error}\na note on the failure"
            if failing == "unkept":
                monkeypatch.setattr(update_checks, "atomic_write", raising)
                assert machine.checks.start("owlbear")
                assert machine.checks.drain(10)
                told = f"The check results are not kept: {machine.checks.path} could not be written: {whole}."
                logged = f"update checks: {machine.checks.path} could not be written: {whole}"
            elif failing == "unsettled":
                monkeypatch.setattr(
                    update_checks,
                    "machine_settings",
                    SimpleNamespace(
                        current=raising,
                        update_check_inputs=lambda *_sources: (),
                        update_check_sources=lambda: ((), ""),
                    ),
                )
                told = f"The machine settings could not be fully read: {whole}."
                logged = f"update checks: the machine settings could not be read: {whole}"
            else:
                _tick_fails_once(monkeypatch, machine, error, released)
                told = f"The last look whether a check is due failed: {whole}."
                logged = f"update checks failed: {whole}"
            with page_at(base, pds) as page:
                said = errors(page)
                page.goto(f"{base}/updates/owlbear#token=t")
                shown = page.locator("#check-settings")
                expect(shown).to_be_visible()
                text = shown.text_content()
        finally:
            released.set()
    frequency = r"The check interval could not be read\." if failing == "unsettled" else r"It looks [^\n]*\."
    lead = frequency + r"\s+How often is set on Global in Settings: Machine\. "
    assert re.fullmatch(lead + re.escape(told), text)
    assert said == []
    line = r"^\d\d:\d\d:\d\dZ (update checks.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"
    lines = re.findall(line, capsys.readouterr().out, re.MULTILINE | re.DOTALL)
    assert set(lines) == {logged}


@pytest.mark.browser
def test_updates_owlbear_logs_update_steps_that_could_not_be_kept_whole(monkeypatch, capsys, pds, whole_error) -> None:
    """#971: an update whose steps could not be written logs why whole, once, under its step on Updates ▸ OwlBear and in
    the host's log."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    error = OSError(whole_error)
    error.add_note("a note on the failure")

    def raising(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(update_steps, "atomic_write", raising)
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    with serve() as (machine, _server, base):
        path = local_home.root() / update_steps.RECORD
        line = f"its steps could not be kept in {path}: OSError: {whole_error}\na note on the failure"
        machine.updater.steps.begin()
        machine.updater.steps.mark("looking", "running", "fetching the versions")
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/updates/owlbear#token=t")
            page.locator("#owlbear-log-box summary").click()
            shown = page.locator("#owlbear-log")
            expect(shown).to_be_visible()
            text = shown.text_content()
    looking = r"[^\n]*? · Looking for a newer version: "
    assert re.fullmatch(f"{looking}{re.escape(line)}\n{looking}fetching the versions", text)
    assert said == []
    logged = r"^\d\d:\d\d:\d\dZ update: (.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)"
    assert re.findall(logged, capsys.readouterr().out, re.MULTILINE | re.DOTALL) == [line]


@pytest.mark.browser
@pytest.mark.parametrize("failing", ["prune", "both"])
def test_updates_owlbear_says_old_versions_it_could_not_remove_at_the_start_whole(
    monkeypatch, pds, whole_error, failing
) -> None:
    """#971: Updates shows the full reason old versions could not be removed at startup."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    error = OSError(whole_error)
    error.add_note("a note on the failure")

    def raising(*_args):
        raise error

    monkeypatch.setattr(versions, "prune", raising)
    unpruned = f"OSError: {whole_error}\na note on the failure"
    assert host_start._pruned() == ([], unpruned)  # noqa: SLF001 - the start's own step
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    with serve() as (machine, _server, base):
        machine.updater.unpruned = unpruned  # as the host's start sets it
        if failing == "both":  # an update that failed after the start: its error ends before the start's notes
            machine.updater.state |= {"phase": "failed", "detail": f"OSError: {whole_error}", "version": "v0.3"}
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/updates/owlbear#token=t")
            shown = page.locator("#owlbear-state")
            expect(shown).to_be_visible()
            text = shown.text_content()
    told = "No update has run since OwlBear started."
    if failing == "both":
        told = f"The update to v0.3 failed: OSError: {whole_error}."
    told += f" Old versions could not be removed at this start: {unpruned}."
    assert (text, said) == (told, [])


def targets(scope) -> list[str]:
    """WCAG 2.5.8: each shown control in *scope* still smaller than 24 by 24 pixels once the design system has laid it
    out (under load that takes a moment), by its text."""
    small = []
    for _ in range(20):
        small = scope.evaluate_all(
            "els => els.filter(e => e.checkVisibility()).filter(e => { const r = e.getBoundingClientRect();"
            " return r.width < 24 || r.height < 24 })"
            ".map(e => e.textContent.trim() || e.outerHTML.slice(0, 60))"
        )
        if not small:
            break
        scope.page.wait_for_timeout(250)
    return list(small)


@pytest.mark.browser
def test_projects_says_why_the_shared_data_and_a_pass_loading_projects_again_failed_whole(
    monkeypatch, pds, whole_error
) -> None:
    """#971: the shared data the start could not set up, said as that start's finding, and the last failed pass loading
    the failed projects again, say why whole above the Projects list."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    unprovided = data_repo.DataRepoError(whole_error)
    unprovided.add_note("a note on the place")

    def provision(**_kwargs):
        raise unprovided

    monkeypatch.setattr(data_place, "provision", provision)
    with serve() as (machine, _server, base):
        host_start._provisioned(machine)  # noqa: SLF001 - the start's own step
        machine.unretried = unretried = f"RuntimeError: {whole_error}\na note on the pass"  # as the retry loop sets it
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/projects#token=t")
            unshared_line, unretried_line = page.locator("#unshared"), page.locator("#unretried")
            expect(unshared_line).to_be_visible()
            expect(unretried_line).to_be_visible()
            shared, retried = unshared_line.text_content(), unretried_line.text_content()
    unshared = f"at this start, DataRepoError: {whole_error}\na note on the place; `owlbear restart` looks again"
    assert (machine.unshared, shared, retried) == (
        unshared, f"Shared data: {unshared}", f"Loading the failed projects again failed: {unretried}"
    )  # fmt: skip
    assert said == []


@pytest.mark.browser
def test_projects_refresh_after_the_data_command_clones_the_checkout_without_restarting(
    tmp_path: Path, monkeypatch, pds
) -> None:
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    monkeypatch.setattr(project.readiness, "ready", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda *_args: False)
    entry = registry.register(clone(tmp_path / "shop"))
    source, dest = clone(tmp_path / "old-data"), data_place.default()
    dest.write_text("not a checkout")
    with serve() as (machine, _server, base):
        host_start._provisioned(machine)  # noqa: SLF001 - the real startup failure, not a supplied UI notice
        original = machine.unshared
        why = f"DataRepoError: {dest} is not a git repository's top folder; move it away, then try again"
        assert original == f"at this start, {why}; `owlbear restart` looks again"
        with page_at(base, pds, (1280, 800), required=True) as page:
            said = errors(page)
            page.goto(f"{base}/projects#token=t")
            expect(page.locator("#unshared")).to_have_text(f"Shared data: {original}")
            page.screenshot(path=str(tmp_path / "projects-before-data-repair.png"), full_page=True)
            assert cli.main(["data"]) == 1
            page.reload()
            expect(page.locator("#unshared")).to_have_text(f"Shared data: {original}")
            dest.unlink()
            assert cli.main(["data", source.as_uri()]) == 0
            machine.retry()
            loaded = machine.projects[entry.id].store
            assert loaded is not None
            assert loaded.shared.root == dest
            page.reload()  # the same server and Machine find the checkout
            row = page.locator("#projects > li", has_text="shop")
            expect(row.get_by_role("heading", name="shop", exact=True)).to_be_visible()
            expect(row.locator("p-tag", has_text="failed")).to_have_count(0)
            page.screenshot(path=str(tmp_path / "projects-after-data-repair.png"), full_page=True)
            expect(page.locator("#unshared")).to_be_hidden()
            assert machine.unshared == ""
            assert machine.projects[entry.id].store is loaded
            assert targets(page.locator("#projects a, #projects button")) == []
            assert said == []


@pytest.mark.browser
def test_decisions_says_what_the_start_could_not_do_about_decisions_whole(monkeypatch, pds, whole_error) -> None:
    """#971: a retired decision index file the start could not remove, and decisions it could not pre-load, say why
    whole in the Decisions page's error notice; a decision id or file in the text stays as written."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    named = f"owlbear/decisions/D-01M5ZE13N37HZAGJ69VWW69X23.md: {whole_error}"
    unremoved = OSError(named)
    unremoved.add_note("a note on the removal")
    unlocated = data_repo.DataRepoError(f"D-01M5ZE13N37HZAGJ69VWW69X23 {whole_error}")
    unlocated.add_note("a note on the place")

    def refusing(path: Path) -> None:
        if path.name == "decisions.sqlite":
            raise unremoved
        raise FileNotFoundError(path)

    def unplaced() -> Path:
        raise unlocated

    with serve() as (machine, _server, base):
        with monkeypatch.context() as removing:  # only the removal refuses; the fixtures' overrides stay
            removing.setattr(Path, "unlink", refusing)
            host_start._retired_index(machine, local_home.root())  # noqa: SLF001 - the start's own step
        monkeypatch.setattr(data_repo, "locate", unplaced)
        host_start.warm(machine)
        with page_at(base, pds) as page:
            said = errors(page)
            page.goto(f"{base}/decisions#token=t")
            shown = page.locator("#error")
            expect(shown).to_be_visible()
            text = shown.text_content()
    lines = [
        (
            f"the retired decision index file decisions.sqlite could not be removed: OSError: {named}"
            "\na note on the removal"
        ),
        (
            f"decisions of owlbear not pre-loaded: DataRepoError: D-01M5ZE13N37HZAGJ69VWW69X23 {whole_error}"
            "\na note on the place"
        ),
    ]
    assert machine.undecided == lines
    assert text == "".join(f"At this start, {line}." for line in lines) + "\n    "
    assert said == []


def a_group_of_the_shown_page_opens_on_it(page, here: str) -> None:
    """A Settings group's link, followed from Settings, shows it with the menu closed; the menu then opens on that
    group."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    burger, menu = page.get_by_role("button", name="Menu"), page.locator("p-drilldown")
    menu.get_by_role("link", name="Agents and runs").click()
    expect(menu.get_by_role("link")).to_have_count(0)
    expect(page).to_have_url(f"{here}#agents")
    expect(page.locator("#agents-title")).to_be_focused()
    burger.click()
    expect(menu.get_by_role("link", name="Agents and runs")).to_be_focused()
    expect(menu.get_by_role("link", name="Agents and runs")).to_have_attribute("aria-current", "page")


@pytest.mark.browser
def test_the_menu_reaches_every_page_moves_focus_into_each_level_and_back_to_the_burger(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """D-01M63C8375KV9WA6NH8K2MB8PN: the burger's drilldown holds every page; the top row holds the work pages but on
    a phone; focus moves into each level, and Escape returns it to the burger. Old links keep working."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    a, b = (registry.register(clone(tmp_path / n)) for n in ("alpha", "beta"))
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/config?project={a.id}#token=t")
        burger, menu = page.get_by_role("button", name="Menu"), page.locator("p-drilldown")
        work = ["Changes", "Backlog", "Memory", "Decisions"]
        expect(page.locator("#top nav a")).to_have_text(work)
        expect(burger).to_have_attribute("aria-haspopup", "dialog")
        assert targets(page.locator("#top nav a, #top .brand, #menu > p-button-pure, #controls > *")) == []
        burger.click()
        overview = menu.get_by_role("link", name="Overview")  # Settings' group shown, in Settings' level
        expect(overview).to_be_focused()
        expect(overview).to_have_attribute("aria-current", "page")
        served = ["/", "/backlog", "/memory", "/decisions", "/projects", "/maintenance"]
        served += ["/updates/owlbear"]
        groups = ["overview", "agents", "guardrails", "memory", "checks", "project", "this-machine"]
        hrefs = menu.locator("a").evaluate_all("as => as.map(a => a.getAttribute('href'))")
        assert sorted(hrefs) == sorted([f"{path}?project={a.id}" for path in served]
                                       + [f"/config?project={a.id}#{group}" for group in groups])  # fmt: skip
        a_group_of_the_shown_page_opens_on_it(page, f"{base}/config?project={a.id}")
        menu.get_by_role("button", name="Work").click()
        expect(menu.get_by_role("link", name="Changes")).to_be_focused()  # into the level it opened
        assert targets(menu.get_by_role("link")) == []
        page.keyboard.press("Escape")
        expect(menu.get_by_role("link")).to_have_count(0)
        expect(burger).to_be_focused()
        burger.click()
        menu.get_by_role("link", name="Maintenance").click()
        expect(page).to_have_url(f"{base}/maintenance?project={a.id}")

        page.set_viewport_size({"width": 390, "height": 800})  # a phone: the work pages are in the menu only
        page.goto(f"{base}/?project={b.id}&change={b.id}%2Fbeta-1")  # an old link into one Change
        expect(page.locator("#detail")).to_contain_text("beta-1")
        expect(page.locator("#top nav")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        burger.click()
        expect(menu.get_by_role("link", name="Changes")).to_be_focused()  # opened at the work level
        expect(menu.get_by_role("link", name="Projects")).to_be_hidden()
        menu.get_by_role("button", name="Back").click()
        expect(menu.locator("p-drilldown-item").get_by_role("button", name="Work")).to_be_focused()
        expect(menu.get_by_role("link", name="Projects")).to_be_visible()
        page.keyboard.press("Escape")
        expect(burger).to_be_focused()
        burger.click()  # it opens at the work level again
        menu.get_by_role("link", name="Backlog").click()
        expect(page).to_have_url(f"{base}/backlog?project={b.id}")
        page.goto(f"{base}/config")  # an old link without a project opens the first one, as before
        expect(page).to_have_url(f"{base}/config?project={a.id}")


@pytest.mark.browser
def test_projects_shows_each_clone_s_state_and_setup_and_adopting_the_shown_one_shows_the_adopted_one(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """D-01M63C8DA1D95Z7M9ZYWVYYNF7: Projects holds the setup notes; a replaced clone shows beside a loaded one, and
    another page says where to fix it."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    a = registry.register(clone(tmp_path / "alpha"))
    old = replaced(tmp_path / "delta")
    with browsing(monkeypatch, pds, width=390) as (page, base):
        page.goto(f"{base}/?project={old.id}#token=t")  # another page says what is wrong and where to fix it
        trouble = page.locator("#machine > [role=status]").first
        expect(trouble).to_contain_text("delta is replaced: the clone at")
        trouble.get_by_role("link", name="Open Projects").click()
        expect(page).to_have_url(f"{base}/projects?project={old.id}")
        alpha, delta = page.get_by_role("listitem", name="alpha"), page.get_by_role("listitem", name="delta")
        expect(alpha.locator("p-tag")).to_have_count(0)  # loaded
        expect(alpha.locator("p-inline-notification")).to_contain_text(f"owlbear setup --repo {a.path}")
        expect(delta.locator("p-tag")).to_have_text(["replaced", "shown now"])
        expect(delta).to_contain_text("is not the one registered; Remove or Adopt it")
        expect(alpha.get_by_role("button", name="Adopt the new clone")).to_have_count(0)
        assert targets(page.locator("#page p-button, #page p-input-text input")) == []
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        delta.get_by_role("button", name="Adopt the new clone").click()
        expect(page).not_to_have_url(f"{base}/projects?project={old.id}")
        adopted = next(p for p in registry.load().projects if p.path == old.path and p.id != old.id)
        expect(page).to_have_url(f"{base}/projects?project={adopted.id}")
        expect(page.get_by_role("listitem", name="delta").locator("p-tag")).to_have_text("shown now")


@pytest.mark.browser
def test_projects_lists_a_host_s_failed_readiness_checks_whole_under_its_reason(
    tmp_path: Path, monkeypatch, pds, whole_error
) -> None:
    """#921: a project whose host failed readiness checks lists each whole, its lines kept, as running text; no list
    shows with no host, while the host checks, or when every check passed."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    out = "OUT begins\nwhat gh printed on stdout, in the middle\nOUT ends"
    failed = [
        f"github sign-in: {whole_error} · fix: Run `gh auth login --hostname github.com`",
        f"copilot cli: copilot: {out} · fix: {copilot_cli.FIX}",
    ]
    ready = {"checking": None, "passed": [], "failing": failed}  # "unhosted" has no host, so no ready
    records = [
        listed(tmp_path / name, f"{name}-id", **({"ready": ready[name]} if name in ready else {}))
        for name in ["unhosted", *ready]
    ]

    with browsing(monkeypatch, pds) as (page, base):
        broke = errors(page)
        page.route(f"{base}/api/next/projects", serving(records))
        page.goto(f"{base}/projects#token=t")
        expect(page.get_by_role("listitem", name="failing")).to_be_visible()
        for name in ["unhosted", *ready]:
            expect(page.get_by_role("listitem", name=name).get_by_role("list")).to_have_count(int(name == "failing"))
        items = page.get_by_role("list", name="Failed readiness checks").get_by_role("listitem")
        assert items.all_text_contents() == failed
        assert items.evaluate_all("l => l.map(e => getComputedStyle(e).maxInlineSize)").count("none") == 0
        page.set_viewport_size({"width": 375, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth") <= 375
        assert broke == []


@pytest.mark.browser
def test_projects_lists_a_detection_read_failure_from_the_real_readiness_pass(
    tmp_path: Path, monkeypatch, pds, shared_repo, whole_error
) -> None:
    """#1007: a failed detector read reaches Project._ready and its real Projects readiness line."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    entry = registry.register(clone(tmp_path / "shop"))
    store = Store.open(Path(entry.path))
    store.write_profile(
        Profile(
            entries={
                profile.HOST: ProfileEntry(
                    state="known", value="git.enterprise.invalid", evidence=f"{profile.CONFIRMED}; owner"
                ),
            }
        )
    )
    error = DetectorError(whole_error)
    error.add_note("the detector's source could not be read")

    def detect(*_args):
        raise error

    monkeypatch.setattr(profile, "detect", detect)
    monkeypatch.setattr(readiness, "reach", lambda *_args: "fixture network unavailable")
    monkeypatch.setattr(readiness, "probe_in", lambda _repo: lambda _cmd: (1, "fixture probe not checked"))
    monkeypatch.setattr(Host, "_launch", lambda *_args: False)
    with serve() as (_machine, _server, base), page_at(base, pds, (1280, 800), required=True) as page:
        said = errors(page)
        page.goto(f"{base}/projects#token=t")
        row = page.get_by_role("listitem", name="shop")
        checks = row.get_by_role("list", name="Failed readiness checks")
        expect(checks).to_be_visible()
        page.screenshot(path=str(tmp_path / "projects-detection.png"), full_page=True)
        detected = checks.get_by_role("listitem").filter(has_text="profile detection:")
        assert detected.count() == 1  # the visible list is the completed readiness pass
        assert detected.text_content() == (
            f"profile detection: StoreError: the project profile could not be detected: {failure(error)} · fix: "
            "Resolve the profile detection or publication error reported above, then restart Delivery"
        )
        assert detected.evaluate("e => getComputedStyle(e).whiteSpace") == "pre-wrap"
        assert store.read_profile().entries[profile.HOST].value == "git.enterprise.invalid"
        page.set_viewport_size({"width": 375, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth") <= 375
        assert said == []


@pytest.mark.browser
def test_a_long_unverified_session_end_shows_whole_on_changes(tmp_path: Path, monkeypatch, pds, whole_error) -> None:
    """#951: a step whose session's end is unproven says why whole in Recent activity, the forced stop and the step's
    own line; the step's line keeps it once the host found the processes gone and cleared the stop."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    alpha = registry.register(clone(tmp_path / "alpha", "flip"))
    path = Path(alpha.path)
    store = Store.open(path)
    names = Names(branch="owlbear/flip", target="main", worktree=str(path))
    plan = Plan(tasks=[Task(id="t1", title="one", scope=["b.txt"])])
    c = Change(slug="flip", brief=Brief(version=1), plan=plan, step=Step(kind=StepKind.BUILD, task="t1"), names=names)
    stopped = f"runtime stop failed: RuntimeError: {whole_error}"
    left = processes.Termination(
        confirmed=False, unknown=(9,), problems=(f"disconnect failed: RuntimeError: {whole_error}",)
    )

    async def ended(cfg):
        at = datetime.now(UTC).isoformat(timespec="seconds")
        cfg.journal.event({"at": at, "event": "force-stop", "reason": stopped, "runtime_pid": 9})
        return Run(cfg.session_id, "error", None, detail="the session failed", termination=left)

    monkeypatch.setattr(runner.sdk_adapter, "run", ended)
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: path)
    with store.lock("flip") as lock:
        store.write(lock, c)
        runner._step(store, lock, c, c.step, path)  # noqa: SLF001
    why = f"termination unverified: processes 9 still present; disconnect failed: RuntimeError: {whole_error}"
    said = [
        f"Building stopped: {why}; the session failed",  # #971: and the session's own error
        f"Tried to force the session to stop: {stopped}",
    ]
    present = [True]  # the host finds process 9 until the owner ends it
    monkeypatch.setattr(host_leftovers, "survivors", lambda *_a: {9: ""} if present[0] else {})
    monkeypatch.setattr(host_module, "TICK", 0.5)  # the host looks again soon after the owner ended them
    with browsing(monkeypatch, pds, details=True) as (page, base):
        broke = errors(page)
        opened(page, base, alpha.id, "flip")
        lines = page.locator("#detail .log li > span")
        expect(page.locator("#detail")).to_contain_text(runner_end.block({9: ""}, datetime.now(UTC)).explanation)
        expect(lines).to_have_count(2)
        assert lines.all_text_contents() == said
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        present[0] = False
        expect(page.locator("#detail").get_by_text("Stopped", exact=True)).to_have_count(0, timeout=15000)
        assert lines.all_text_contents() == said  # the step's line keeps why once the host cleared the stop
        page.set_viewport_size({"width": 390, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        assert broke == []


@pytest.mark.browser
def test_a_failed_sdk_step_s_whole_error_shows_in_recent_activity(
    tmp_path: Path, monkeypatch, pds, whole_error
) -> None:
    """#971 P22: a session that failed says its whole error, JSON-RPC data and notes included, on its step's line."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    alpha = registry.register(clone(tmp_path / "alpha", "flip"))
    path = Path(alpha.path)
    store = Store.open(path)
    names = Names(branch="owlbear/flip", target="main", worktree=str(path))
    plan = Plan(tasks=[Task(id="t1", title="one", scope=["b.txt"])])
    c = Change(slug="flip", brief=Brief(version=1), plan=plan, step=Step(kind=StepKind.BUILD, task="t1"), names=names)
    exc = JsonRpcError(-32603, whole_error, {"marker": "DATA-MARK"})
    exc.add_note("NOTE-MARK")
    detail = sdk_spend.failed(exc)

    async def failed(cfg):
        return Run(cfg.session_id, "error", None, detail=detail, termination=processes.Termination(confirmed=True))

    monkeypatch.setattr(runner.sdk_adapter, "run", failed)
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: path)
    with store.lock("flip") as lock:
        store.write(lock, c)
        runner._step(store, lock, c, c.step, path)  # noqa: SLF001
    with browsing(monkeypatch, pds, details=True) as (page, base):  # Recent activity is a detail
        broke = errors(page)
        opened(page, base, alpha.id, "flip")
        lines = page.locator("#detail .log li > span")
        expect(lines.first).to_contain_text("DATA-MARK")
        assert lines.all_text_contents() == [f"Building will try again: {detail}"]
        assert broke == []


@pytest.mark.browser
def test_a_crashed_runner_s_whole_error_shows_in_recent_activity(
    tmp_path: Path, monkeypatch, capsys, pds, whole_error
) -> None:
    """A step crash keeps its whole error in Recent activity and the runner log, and still raises."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    alpha = registry.register(clone(tmp_path / "alpha", "flip"))
    path = Path(alpha.path)
    store = Store.open(path)
    names = Names(branch="owlbear/flip", target="main", worktree=str(path))
    plan = Plan(tasks=[Task(id="t1", title="one", scope=["b.txt"])])
    c = Change(slug="flip", brief=Brief(version=1), plan=plan, step=Step(kind=StepKind.BUILD, task="t1"), names=names)
    note = f"the session's teardown also failed: OSError: {whole_error}"

    async def crashing(_cfg):
        broke = RuntimeError(whole_error)
        broke.add_note(note)  # as loop_owner.run adds it
        raise broke

    monkeypatch.setattr(runner.sdk_adapter, "run", crashing)
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: path)
    with store.lock("flip") as lock:
        store.write(lock, c)
    with pytest.raises(RuntimeError) as crashed:
        contextvars.copy_context().run(runner.main, ["flip", "--repo", str(path)])  # it sets the process's spend place
    assert (str(crashed.value), crashed.value.__notes__) == (whole_error, [note])
    reason = f"RuntimeError: {whole_error}\n{note}"
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"runner-failed"' in line]
    assert [e["reason"] for e in printed] == [reason]
    with browsing(monkeypatch, pds, details=True) as (page, base):
        broke = errors(page)
        opened(page, base, alpha.id, "flip")
        expect(page.locator("#detail")).to_contain_text("Recent activity")
        expect(page.locator("#detail .row.status")).to_contain_text("Build 1/1")
        expect(page.locator("#detail")).to_contain_text("the runner failed")  # the now line, its stage said above
        lines = page.locator("#detail .log li > span")
        assert lines.all_text_contents() == [f"Runner failed: {reason}"]
        expect(lines).to_have_css("white-space", "pre-wrap")
        assert broke == []
    assert [e["reason"] for e in store.events("flip") if e.get("event") == "runner-failed"] == [reason]


def test_an_observation_crash_records_one_activity_entry(tmp_path, monkeypatch):
    work = clone(tmp_path / "alpha", "flip")
    store = Store.open(work)
    with store.lock("flip") as lock:
        store.write(lock, Change(slug="flip", brief=Brief(version=1)))
    failure = RuntimeError("first line\n  second  line")

    def observe(*_args):
        raise failure

    monkeypatch.setattr(runner.engine, "observe", observe)
    with pytest.raises(RuntimeError) as crashed:
        runner.main(["flip", "--repo", str(work)])
    assert crashed.value is failure
    assert [e["reason"] for e in store.events("flip") if e.get("event") == "runner-failed"] == [
        "RuntimeError: first line\n  second  line"
    ]


@pytest.mark.browser
def test_projects_adopts_removes_and_adds_keeping_focus(tmp_path: Path, monkeypatch, pds) -> None:
    """D-01M63C8DA1D95Z7M9ZYWVYYNF7: with no project shown each action stays on Projects, and focus stays on it; one
    action runs at a time; with no project left, the top row offers Add project."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    a = registry.register(clone(tmp_path / "alpha"))
    replaced(tmp_path / "delta")
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/projects#token=t")  # all projects: none is shown
        page.get_by_role("listitem", name="delta").get_by_role("button", name="Adopt the new clone").click()
        expect(page.locator("#page > [role=status]")).to_contain_text("delta now serves the clone at")
        delta = page.get_by_role("listitem", name="delta")
        expect(delta.get_by_role("button", name="Remove project")).to_be_focused()  # its Adopt went with it
        assert "project=" not in page.url
        delta.get_by_role("button", name="Remove project").click()
        pds.answer(page, "Remove project")
        alpha = page.get_by_role("listitem", name="alpha")
        expect(alpha.get_by_role("button", name="Remove project")).to_be_focused()  # delta's went with it
        alpha.get_by_role("button", name="Remove project").click()
        pds.answer(page, "Remove project")
        expect(page.get_by_role("button", name="Add a project")).to_be_focused()
        expect(page.locator("#page")).to_contain_text("No project yet")
        assert registry.load().projects == []
        add = page.locator("#top").get_by_role("link", name="Add project")
        expect(add).to_have_attribute("href", "#add")  # Projects is where it leads, so it goes to Add a project
        page.request.post(f"{base}/api/next/projects", data={"path": a.path}, headers={"Authorization": "Bearer t"})
        page.reload()
        expect(add).to_have_count(0)
        expect(pds.select(page.locator("#top"), "Project")).to_be_visible()
        page.goto(f"{base}/backlog")
        expect(page.locator("#top").get_by_role("link", name="Add project")).to_have_count(0)


@pytest.mark.browser
def test_projects_says_when_the_machine_does_not_answer_and_that_the_list_may_be_out_of_date(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """A failed read of the machine's projects is said as such, never as a project's own host; after an action whose
    reread failed, the list shown says it may be out of date until a read succeeds again."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    a = registry.register(clone(tmp_path / "alpha"))
    registry.register(clone(tmp_path / "beta"))

    def refused(route) -> None:
        if route.request.method == "GET":
            route.fulfill(status=503, json={"detail": "busy"})
        else:
            route.fallback()

    with browsing(monkeypatch, pds) as (page, base):
        listing = f"{base}/api/next/projects"
        page.route(listing, refused)
        page.goto(f"{base}/projects#token=t")
        expect(page.locator("#page p-inline-notification")).to_contain_text("busy")
        expect(page.locator("#page")).not_to_contain_text("one project's own host")
        page.unroute(listing)
        page.get_by_role("button", name="Reload").click()
        expect(page.get_by_role("listitem")).to_have_count(2)
        page.route(  # Remove reaches the machine; reading its projects again finds no host at all
            listing, lambda r: r.abort() if r.request.method == "GET" else r.fallback()
        )
        page.get_by_role("listitem", name="beta").get_by_role("button", name="Remove project").click()
        pds.answer(page, "Remove project")
        expect(page.locator("#page > [role=status]")).to_contain_text("Removed beta")
        expect(page.locator("#page > [role=alert]")).to_have_text(
            "This list may be out of date: Delivery is not running. Start it, then reload this page."
        )
        expect(page.get_by_role("listitem")).to_have_count(2)  # the last list read, kept
        assert registry.load().projects == [a]
        page.unroute(listing)  # the next poll reads it again
        expect(page.locator("#page > [role=alert]")).to_have_count(0, timeout=8000)
        expect(page.get_by_role("listitem")).to_have_count(1)


@pytest.mark.browser
def test_an_older_read_of_the_machine_never_replaces_a_newer_one(tmp_path: Path, monkeypatch, pds) -> None:
    """A poll that started before Remove and is answered after Remove's reread leaves the list Remove left."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    registry.register(clone(tmp_path / "alpha"))
    registry.register(clone(tmp_path / "beta"))
    held = []

    def hold_one_read(route) -> None:  # the next poll's read, answered later with the list as it is now
        if route.request.method == "GET" and not held:
            held.append((route, route.fetch()))
        else:
            route.fallback()

    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/projects#token=t")
        expect(page.get_by_role("listitem")).to_have_count(2)
        page.route(f"{base}/api/next/projects", hold_one_read)
        page.get_by_role("listitem", name="beta").get_by_role("button", name="Remove project").click()
        until(page, lambda: held)  # a poll is under way while Remove is asked
        pds.answer(page, "Remove project")
        expect(page.locator("#page > [role=status]")).to_contain_text("Removed beta")
        expect(page.get_by_role("listitem")).to_have_count(1)
        page.evaluate("() => { window.polled = new Promise(r => document.addEventListener('owlbear-polled', r)); }")
        route, answer = held[0]
        route.fulfill(response=answer)  # within the read's 5 s: the list before Remove
        page.evaluate("window.polled")
        assert page.get_by_role("listitem").count() == 1, page.locator("#page").inner_text()
        assert page.locator("#page > [role=alert]").count() == 0


@pytest.mark.browser
@pytest.mark.parametrize("first", ["older read settles", "newer read fails"])
def test_a_newer_read_that_fails_keeps_what_an_older_one_read_in_the_meantime(
    tmp_path: Path, monkeypatch, pds, first: str
) -> None:
    """A read that starts while Remove's reread is under way and fails leaves the list Remove's reread found, marked as
    possibly out of date, whichever settles first: the failure says nothing about what the older read found."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    registry.register(clone(tmp_path / "alpha"))
    registry.register(clone(tmp_path / "beta"))
    held = []

    def hold(route) -> None:
        if route.request.method == "GET":
            held.append(route)
        else:
            route.fallback()

    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/projects#token=t")
        expect(page.get_by_role("listitem")).to_have_count(2)
        page.get_by_role("listitem", name="beta").get_by_role("button", name="Remove project").click()
        page.route(f"{base}/api/next/projects", hold)
        pds.answer(page, "Remove project")
        until(page, lambda: held)  # Remove's reread
        older = len(held)
        page.evaluate("() => { import('/assets/ui.mjs').then((ui) => ui.reread()); }")  # the page's own module
        until(page, lambda: len(held) > older)
        alert = page.locator("#page > [role=alert]")
        if first == "newer read fails":
            held[-1].abort()
            expect(alert).to_be_visible()
        for route in held[:-1]:
            route.fulfill(response=route.fetch())  # the list without beta
        expect(page.get_by_role("listitem")).to_have_count(1)
        if first == "older read settles":
            held[-1].abort()
        expect(alert).to_have_text(
            "This list may be out of date: Delivery is not running. Start it, then reload this page."
        )
        expect(page.get_by_role("listitem")).to_have_count(1)


SLOW = "Delivery is slow to answer: no reply within 5 s. Try again in a moment."
DOWN = "Delivery is not running. Start it, then reload this page."


class Answers:
    """``GET /api/next/projects`` as the test says, one request at a time: each takes the next of *said*, else *then*.
    "slow" never answers, so the page's 5 s run out; "abort" gets no response; "ok" reaches the host; "hold" waits in
    *held* for the test; "404" says the host has no such state; any other is a 503 with that detail."""

    def __init__(self, then: str) -> None:
        self.said: list[str] = []
        self.then, self.asked, self.held, self.dropped = then, 0, [], []

    def __call__(self, route: Any) -> None:
        if route.request.method != "GET":
            route.fallback()
            return
        self.asked += 1
        how = self.said.pop(0) if self.said else self.then
        if how == "ok":
            route.fallback()
        elif how == "abort":
            route.abort()
        elif how in {"slow", "hold"}:
            (self.dropped if how == "slow" else self.held).append(route)
        elif how == "404":
            route.fulfill(status=404, json={"detail": "Not Found"})
        else:
            route.fulfill(status=503, json={"detail": how})


def failing_first(page: Page, base: str, then: str) -> Answers:
    answers = Answers(then)
    page.route(f"{base}/api/next/projects", answers)
    return answers


def of_ui(page: Page, expression: str) -> Any:
    """*expression* on the page's own ui.mjs, as ``ui``."""
    return page.evaluate(f"() => import('/assets/ui.mjs').then((ui) => {expression})")


@pytest.mark.browser
@pytest.mark.timeout(90)  # reads that run out after the page's 5 s, then three polls 5 s apart
@pytest.mark.parametrize(("first", "said"), [("slow", SLOW), ("busy", "busy"), ("abort", DOWN), ("paused", "busy")])
def test_a_page_whose_first_read_of_the_machine_failed_shows_the_bar_once_a_poll_is_answered(
    tmp_path: Path, monkeypatch, pds, first: str, said: str
) -> None:
    """Until a read succeeds the page says why, as for a later failed read; the first answered poll shows the bar with
    Pause Delivery, or Resume when paused, and the projects, without the owner reloading; every later poll is told."""
    a = registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        if first != "paused":
            page.request.post(f"{base}/api/next/resume", headers={"Authorization": "Bearer t"})
        answers = failing_first(page, base, "busy" if first == "paused" else first)
        page.goto(f"{base}/projects#token=t")
        failed = page.locator("#page p-inline-notification")
        expect(failed).to_have_attribute("heading", "Projects could not be read")
        expect(failed).to_contain_text(said, timeout=10_000)
        assert of_ui(page, "[ui.unread(), ui.shown(), ui.loaded()]") == [said, None, None]
        if first == "busy":  # a retry that fails otherwise says so
            answers.then = "still starting"
            expect(failed).to_contain_text("still starting", timeout=8000)
            assert of_ui(page, "ui.unread()") == "still starting"
        answers.said, answers.then = ["ok"], "hold"
        control, other = ("Resume", "Pause Delivery") if first == "paused" else ("Pause Delivery", "Resume")
        expect(page.locator("#top, #machine").get_by_role("button", name=control)).to_be_visible(timeout=12_000)
        assert not answers.held  # on the answered poll: no read has begun since
        expect(page.get_by_role("button", name=other)).to_have_count(0)
        assert of_ui(page, "[ui.shown(), ui.loaded()].map((ps) => ps.map((p) => p.id))") == [[a.id], [a.id]]
        expect(page.get_by_role("listitem", name="alpha")).to_be_visible()
        until(page, lambda: answers.held)  # the next poll's read, the first since the answered one
        page.evaluate("""() => import('/assets/ui.mjs').then((ui) => {
          window.polls = [];
          document.addEventListener('owlbear-polled', () => window.polls.push(ui.unread()));
        })""")
        answers.said, answers.then = ["down"], "ok"
        answers.held.pop().fallback()

        def polls() -> list[str]:  # unread() as each owlbear-polled event found it
            return page.evaluate("window.polls")

        until(page, lambda: len(polls()) == 2, 12)
        assert polls() == ["", "down"]
        alert = page.locator("#page > [role=alert]")
        expect(alert).to_have_text("This list may be out of date: down")
        until(page, lambda: len(polls()) == 3, 8)
        assert polls() == ["", "down", ""]
        expect(alert).to_have_count(0)


@pytest.mark.browser
@pytest.mark.timeout(90)  # two polls 5 s apart
def test_changes_whose_first_read_failed_says_its_own_error_then_drops_an_unlisted_project_once_answered(
    tmp_path: Path, monkeypatch, pds
) -> None:
    registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        answers = failing_first(page, base, "busy")
        page.goto(f"{base}/?project=gone#token=t")
        expect(page.locator("#error")).to_have_text("Not Found")  # its own read of a project no host serves
        answers.said, answers.then = ["ok"], "hold"
        expect(page).to_have_url(f"{base}/", timeout=12_000)
        expect(page.locator("#machine").get_by_role("button", name="Resume")).to_be_visible()
        expect(page.locator("#changes")).to_contain_text("alpha-1")


@pytest.mark.browser
@pytest.mark.timeout(90)  # a poll 5 s after the failed read, and published decisions
@pytest.mark.parametrize(
    "view",
    [
        ("decisions", "#scopes .scope h3", ["Global", "OwlBear", "alpha"]),
        ("maintenance", "#projects h3", ["alpha"]),
    ],
)
def test_a_page_that_fixes_all_projects_at_start_shows_its_all_projects_view_once_a_poll_is_answered(
    tmp_path: Path, monkeypatch, pds, shared_repo, view: tuple[str, str, list[str]]
) -> None:
    path, rows, names = view
    shared = shared_repo[0]
    monkeypatch.setenv(data_place.VIEW, str(shared))
    decided(shared, "", "Pages are plain HTML.")
    decided(shared, "owlbear", "Lint once.")
    decided(shared, "alpha", "Notes live in SQLite.")
    publish_decisions(shared)
    registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        answers = failing_first(page, base, "busy")
        page.goto(f"{base}/{path}#token=t")
        until(page, lambda: answers.asked)
        page.wait_for_timeout(500)
        expect(page.locator(rows)).to_have_count(0)
        answers.said, answers.then = ["ok"], "hold"
        expect(page.locator(rows)).to_have_text(names, timeout=12_000)
        expect(page).to_have_url(f"{base}/{path}")


@pytest.mark.browser
@pytest.mark.timeout(90)  # a poll 5 s after the failed read
@pytest.mark.parametrize("where", ["settings", "decisions", "projects", "unchecked"])
def test_an_unsaved_edit_stays_when_a_poll_answers_after_a_failed_first_read(
    tmp_path: Path, monkeypatch, pds, shared_repo, where: str
) -> None:
    """The page does not load itself again under the owner's edit; it shows the bar where it is, and loads itself again
    on the first poll after he put back what the field held."""
    shared = shared_repo[0]
    monkeypatch.setenv(data_place.VIEW, str(shared))
    decided(shared, "alpha", "Notes live in SQLite.")
    publish_decisions(shared)
    a = registry.register(clone(tmp_path / "alpha"))
    if where == "settings":  # another project's setting, which Settings' Overview shows once it loaded itself again
        beta = registry.register(clone(tmp_path / "beta"))
        Store.open(Path(beta.path)).config_path.write_text(
            json.dumps({"format": config.CONFIG_FORMAT, "agents": {"builder": {"minutes": 20}}})
        )
    with browsing(monkeypatch, pds) as (page, base):
        answers = failing_first(page, base, "busy")
        address = {
            "settings": f"/config?project={a.id}",
            "decisions": f"/decisions?project={a.id}",
            "projects": "/projects?add=1",
            "unchecked": "/projects?add=1",  # the install link's draft starts on GitHub
        }[where]
        page.goto(f"{base}{address}#token=t")
        kept, restore = typed(page, pds, where)
        page.evaluate("window.unreloaded = true")
        answers.said, answers.then = ["ok"], "ok"
        bar = page.locator("#machine").get_by_role("button", name="Resume")
        expect(bar).to_be_visible(timeout=12_000)
        expect(pds.select(page.locator("#top"), "Project")).to_be_visible()
        assert page.evaluate("window.unreloaded") is True
        kept()
        answers.then, asked = "abort", answers.asked  # the host went away: a failed poll keeps the page where it is
        restore()
        until(page, lambda: answers.asked > asked)
        page.wait_for_timeout(1000)
        assert page.evaluate("window.unreloaded") is True
        with page.expect_event("load", timeout=8000):  # on the next poll the host answers
            answers.then = "ok"
        assert page.evaluate("window.unreloaded") is None
        expect(bar).to_be_visible()
        if where == "settings":
            pds.group(page, "overview")
            expect(page.locator("#across-table")).to_contain_text("beta: 20")


def typed(page: Page, pds, where: str) -> tuple[Callable[[], None], Callable[[], None]]:
    """The owner's change on *where*, once he made it: a check that it is still there, and how he puts back what the
    field held before."""
    if where == "decisions":  # only the effect, a choice the Replace form's draft holds
        card = page.locator(".entry", has_text="Notes live in SQLite")
        open_entry(pds, card)
        begin(pds, card, "Replace")
        effect = pds.select(page, "Effect on existing work")
        pds.pick(page, "Effect on existing work", "forbids")
        return (
            lambda: expect(effect).to_have_js_property("value", "forbids"),
            lambda: pds.pick(page, "Effect on existing work", ""),
        )
    if where == "unchecked":
        box = pds.modal(page).get_by_role("checkbox", name="Put it on GitHub")
        box.uncheck()
        return lambda: expect(box).not_to_be_checked(), box.check
    if where == "settings":
        pds.group(page, "agents")
        field, value = page.get_by_label("Minutes per session, builder"), "42"
    else:
        field, value = pds.modal(page).get_by_role("textbox", name="Name"), "shop"
    before = field.input_value()
    field.fill(value)
    return lambda: expect(field).to_have_value(value), lambda: field.fill(before)


@pytest.mark.browser
@pytest.mark.timeout(90)  # a poll 5 s after the failed read
def test_settings_whose_owner_only_filtered_show_every_project_once_a_poll_is_answered(
    tmp_path: Path, monkeypatch, pds
) -> None:
    a = registry.register(clone(tmp_path / "alpha"))
    beta = registry.register(clone(tmp_path / "beta"))
    Store.open(Path(beta.path)).config_path.write_text(
        json.dumps({"format": config.CONFIG_FORMAT, "agents": {"builder": {"minutes": 20}}})
    )
    with browsing(monkeypatch, pds) as (page, base):
        answers = failing_first(page, base, "busy")
        page.goto(f"{base}/config?project={a.id}#token=t")
        pds.group(page, "agents")
        pds.pick(page, "Show", "set")
        answers.said, answers.then = ["ok"], "hold"
        expect(page.locator("#machine").get_by_role("button", name="Resume")).to_be_visible(timeout=12_000)
        pds.group(page, "overview")
        expect(page.locator("#across-table")).to_contain_text("beta: 20")


@pytest.mark.browser
@pytest.mark.timeout(90)  # more than one poll interval
def test_a_host_that_has_no_machine_state_is_not_asked_again(tmp_path: Path, monkeypatch, pds) -> None:
    registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        answers = failing_first(page, base, "404")
        page.goto(f"{base}/projects#token=t")
        expect(page.locator("#page p-inline-notification")).to_have_attribute(
            "heading", "Projects are the machine host's"
        )
        page.wait_for_timeout(6500)
        assert answers.asked == 1
        assert of_ui(page, "[ui.shown(), ui.unread()]") == [None, ""]
        expect(page.locator("#controls")).to_be_empty()


@pytest.mark.browser
def test_focus_goes_to_the_same_place_after_remove_and_stays_where_the_owner_moved_it(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """Removing the last project focuses the Remove before it; Adopt leaves focus where the owner put it meanwhile."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    epsilon = tmp_path / "epsilon"
    records = [  # epsilon's clone was deleted and cloned again: the registered one is replaced
        {"id": "epsilon-old", "name": "epsilon", "path": str(epsilon), "state": "replaced", "kind": "consumer",
         "reason": f"the clone at {epsilon} is not the one registered; Remove or Adopt it"},
        *(listed(tmp_path / name, f"{name}-id", ready=[]) for name in ("alpha", "beta", "gamma")),
    ]  # fmt: skip
    held = []

    def remove(route) -> None:  # the machine forgets the project and answers as its DELETE does
        gone = route.request.url.rsplit("/", 1)[1]
        records[:] = [p for p in records if p["id"] != gone]
        route.fulfill(json={"removed": gone})

    def hold(route) -> None:  # Adopt, answered once the owner has moved on
        held.append(route)

    with browsing(monkeypatch, pds) as (page, base):
        page.route(f"{base}/api/next/projects", serving(records))
        page.route(f"{base}/api/next/projects/*", lambda r: remove(r) if r.request.method == "DELETE" else r.fallback())
        page.goto(f"{base}/projects#token=t")
        items = page.get_by_role("listitem")
        expect(items).to_have_count(4)
        assert items.last.get_attribute("aria-labelledby") == f"p-{records[-1]['id']}"
        last = page.get_by_role("listitem", name="gamma")
        last.get_by_role("button", name="Remove project").click()
        pds.answer(page, "Remove project")
        expect(page.get_by_role("listitem", name="beta").get_by_role("button", name="Remove project")).to_be_focused()
        page.route(f"{base}/api/next/projects/*/adopt", hold)
        page.get_by_role("listitem", name="epsilon").get_by_role("button", name="Adopt the new clone").click()
        until(page, lambda: held)
        page.get_by_role("button", name="Add a project").focus()  # the owner moves on while Delivery adopts it
        adopted = listed(epsilon, "epsilon-new", ready=[])  # the clone now at its path, under that clone's own id
        records[:] = [*(p for p in records if p["id"] != "epsilon-old"), adopted]  # the machine loads it last
        held[0].fulfill(json=adopted)
        expect(page.locator("#page > [role=status]")).to_contain_text("epsilon now serves the clone at")
        expect(page.get_by_role("button", name="Add a project")).to_be_focused()


@pytest.mark.browser
def test_a_focused_remove_stays_with_its_project_when_the_list_changes_under_it(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """When the focused Remove's project goes away elsewhere, the next project's Remove does not take its place."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    alpha = registry.register(clone(tmp_path / "alpha"))
    registry.register(clone(tmp_path / "beta"))
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/projects#token=t")
        page.get_by_role("listitem", name="alpha").get_by_role("button", name="Remove project").focus()
        gone = page.request.delete(f"{base}/api/next/projects/{alpha.id}", headers={"Authorization": "Bearer t"})
        assert gone.ok, gone.text()  # another tab removes it
        page.evaluate("() => { import('/assets/ui.mjs').then((ui) => ui.reread()); }")
        expect(page.get_by_role("listitem")).to_have_count(1)
        expect(
            page.get_by_role("listitem", name="beta").get_by_role("button", name="Remove project")
        ).not_to_be_focused()


def checked(name: str, state: str, current: str, latest: str = "", **more) -> dict:
    """One update as ``GET /updates`` shows it, last checked successfully on 17 October."""
    return {"name": name, "title": name, "actionable": True, "state": state, "available": state == "newer",
            "current": current, "latest": latest or current, "detail": "", "checked_at": "2026-10-17T04:00:00+00:00",
            "attempted_at": "2026-10-17T04:00:00+00:00", "failures": 0, "reason": "", "checking": False, "hours": 24,
            "next_at": "2026-10-18T04:00:00+00:00"} | more  # fmt: skip


@pytest.mark.browser
def test_updates_owlbear_marks_the_menu_refuses_start_while_work_runs_and_the_mark_clears_once_applied(  # noqa: PLR0915 - a journey
    monkeypatch, pds
) -> None:
    """D-01M63CDFXCN5SSCNNYWV2FVFVA, D-01M63CC7CYSMN156SJEBVFAXTQ, D-01M63CBWYPQZF3WBZ915YY3Q28: an available update
    marks the menu; Start update now refuses with its reason while work runs, also when work started after the page
    read; a check's failure shows once two came in a row; the mark clears once the update is applied."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    found = {"updates": [checked("owlbear", "newer", "v0.2", "v0.3")], "available": 1}
    work, searched, started = [""], [], []
    steps = [{"key": k, "label": label, "state": "done" if k == "looking" else "pending", "started_at": None,
              "ended_at": None, "line": ""} for k, label in update_steps.STEPS]  # fmt: skip
    log = [{"at": "2026-10-17T04:00:00+00:00", "step": "looking", "line": "v0.3 is the newest"}]
    real_read, real_start, host, live = update_checks.Checks.read, update_checks.Checks.start, [], [False]

    def read(self: update_checks.Checks) -> dict:
        host[:] = [self]  # the host's own checks, read for real while OwlBear's update runs
        return real_read(self) if live[0] else found

    monkeypatch.setattr(update_checks.Checks, "read", read)
    monkeypatch.setattr(update_checks.Checks, "start", lambda _self, name: searched.append(name) or True)
    monkeypatch.setattr(Updater, "unstartable", lambda _self: work[0])
    monkeypatch.setattr(Updater, "report", lambda _self: {"phase": "current", "detail": "", "version": "", "at": None,
                                                          "steps": steps, "log": log, "startable": not work[0],
                                                          "reason": work[0]})  # fmt: skip
    monkeypatch.setattr(Updater, "run_now", lambda _self: started.append(True) or {})
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/updates/owlbear#token=t")
        burger = page.get_by_role("button", name="Menu, updates available")
        expect(burger).to_be_visible()
        expect(page.locator("#menu-dot")).to_be_visible()
        expect(page.locator("#check-state")).to_have_text("newer version")
        expect(page.locator("#check-current")).to_have_text("v0.2")
        expect(page.locator("#check-latest")).to_have_text("v0.3")
        expect(page.locator("#check-failure")).to_have_count(0)
        expect(page.locator("#owlbear-steps > li")).to_have_count(10)
        expect(page.locator("#owlbear-log-box summary")).to_have_text("Log of the update (1 line)")
        expect(page.locator("#owlbear-log")).to_be_hidden()  # folded
        link = page.locator("#check-settings").get_by_role("link")
        expect(link).to_have_text("Settings: Machine")
        expect(link).to_have_attribute("href", re.compile(r"/config\?[^#]*layer=global[^#]*#machine-title$"))
        page.get_by_role("button", name="Search for updates").click()
        until(page, lambda: searched == ["owlbear"])
        assert targets(page.locator("#page p-button, #page a, #page summary")) == []

        posts = []
        page.on("request", lambda r: r.method == "POST" and "/update/start" in r.url and posts.append(r.url))
        page.locator("#owlbear-start").click()
        expect(pds.modal(page)).to_contain_text("Once switched there is no undo")  # D-01M5DW3X0084A25NSE99H3H6QM
        inside = "document.activeElement?.closest('p-modal') !== null"
        assert page.evaluate(inside)
        where = []
        for _ in range(6):  # the page behind is inert
            page.keyboard.press("Tab")
            where.append(page.evaluate(f"{inside} ? 'dialog' : document.activeElement === document.body ? '' : 'page'"))
        assert "page" not in where
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).to_have_count(0)
        page.wait_for_function("document.activeElement?.id === 'owlbear-start'", timeout=5000)
        assert (posts, started) == ([], [])  # Escape sent nothing

        page.get_by_role("button", name="Start update now").click()
        expect(pds.modal(page)).to_contain_text("Start the OwlBear update now?")
        work[0] = "Work runs now: alpha: alpha-1: a running step"  # started after the page read
        pds.answer(page, "Start update now")
        expect(page.locator("#owlbear-error")).to_have_text(
            "Not started: Work runs now: alpha: alpha-1: a running step."
        )
        expect(page.get_by_role("button", name="Start update now")).to_be_disabled()
        expect(page.locator("#owlbear-refused")).to_have_text("Not now: Work runs now: alpha: alpha-1: a running step.")
        assert started == []

        burger.click()
        menu = page.locator("p-drilldown")
        expect(menu.get_by_role("link", name="OwlBear")).to_be_focused()  # opened at the Updates level
        expect(page.locator('p-drilldown-item[identifier="updates"]')).to_have_attribute(
            "label", "Updates, 1 available"
        )
        expect(menu.get_by_role("link", name="OwlBear").locator("p-tag")).to_have_text(["Available"])
        page.keyboard.press("Escape")
        expect(burger).to_be_focused()  # back on the burger

        # OwlBear's own update runs, its entry still offered: its start is refused, so the host's total leaves it out
        checks, group = host[0], page.locator('p-drilldown-item[identifier="updates"]')
        monkeypatch.setitem(update_checks.INSTALLED, "owlbear", lambda: "v0.2")
        offer = {"newer": True, "current": "v0.2", "latest": "v0.3", "detail": ""}
        monkeypatch.setitem(update_checks.CHECKS, "owlbear", lambda: offer | {"channel": versions.update_channel()})
        real_start(checks, "owlbear")
        assert checks.drain(5)
        live[0] = True
        updater, ends = checks.machine.updater, threading.Event()
        updater.thread = threading.Thread(target=ends.wait, daemon=True)
        updater.thread.start()
        monkeypatch.setitem(updater.state, "phase", "preparing")
        expect(page.locator("#menu-dot")).to_have_count(0, timeout=12000)  # the next poll
        expect(group).to_have_attribute("label", "Updates")
        page.get_by_role("button", name="Menu", exact=True).click()
        expect(menu.get_by_role("link", name="OwlBear").locator("p-tag")).to_have_text(["Running"])
        page.keyboard.press("Escape")
        expect(page.locator("#check-state")).to_have_text("newer version")  # its entry and page as before
        expect(page.locator("#check-latest")).to_have_text("v0.3")
        ends.set()
        updater.thread.join()
        updater.state["phase"] = "refused"  # ended without installing it: OwlBear counts again
        expect(page.locator("#menu-dot")).to_be_visible(timeout=12000)
        expect(burger).to_be_visible()
        expect(group).to_have_attribute("label", "Updates, 1 available")
        live[0] = False

        found["updates"][0] = checked("owlbear", "current", "v0.3")  # applied
        found["available"] = 0
        expect(page.locator("#menu-dot")).to_have_count(0, timeout=12000)  # the next poll
        expect(page.get_by_role("button", name="Menu", exact=True)).to_be_visible()
        expect(page.locator("#check-state")).to_have_text("up to date")
        found["updates"][0] = checked("owlbear", "failed", "v0.3", "v0.4", failures=2, reason="source did not answer")
        page.goto(f"{base}/updates/owlbear")
        expect(page.locator("#check-failure")).to_contain_text("The last 2 checks failed")
        expect(page.locator("#check-failure")).to_contain_text("source did not answer.")
        expect(page.locator("#check-latest")).to_have_text("v0.4, last known available")
        found["updates"][0] = checked("owlbear", "current", "v0.3", failures=2, reason="source answered 503")
        page.reload()
        expect(page.locator("#check-failure")).to_contain_text("source answered 503")
        expect(page.locator("#check-state")).to_have_text("check failed")  # a shown failure is never up to date
        expect(page.locator("#check-latest")).to_have_text("not known yet")


@pytest.mark.browser
def test_updates_owlbear_and_the_shared_banner_show_failed_updates_and_installs_whole(
    monkeypatch, pds, whole_error
) -> None:
    """#921: the update note, its state, its failed step and log line, the check's warning and the Impeccable banner
    each show the whole error, as long as it is, with its type."""
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    line = f"CalledProcessError: Command '[python, selfcheck]' returned non-zero exit status 3.\n{whole_error}"
    detail, reason = (
        f"v0.3 failed its selfcheck: {line}",
        f"the versions could not be read: PermissionError: {whole_error}",
    )
    packed = f"v0.3's Impeccable could not be installed: RuntimeError: {whole_error}"
    state = {"phase": "failed", "detail": detail, "version": "v0.3", "at": None}
    steps = [{"key": "selfcheck", "label": "Self-check", "state": "failed", "started_at": None, "ended_at": None,
              "line": line}]  # fmt: skip
    log = [{"at": None, "step": "selfcheck", "line": line}]
    found = {"updates": [checked("owlbear", "failed", "v0.2", failures=2, reason=reason)], "available": 0}
    failed = {"state": "failed", "version": "v0.3", "pack": "", "detail": packed, "at": None}
    monkeypatch.setattr(update_checks.Checks, "read", lambda _self: found)
    monkeypatch.setattr(Updater, "read", lambda _self: state)
    monkeypatch.setattr(Updater, "report", lambda _self: state | {"steps": steps, "log": log, "startable": True,
                                                                  "reason": ""})  # fmt: skip
    monkeypatch.setattr(
        machine_impeccable.Impeccable, "read", lambda _self: {"install": failed, "release": {"state": "none"}}
    )
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        page.goto(f"{base}/updates/owlbear#token=t")
        expect(page.locator("#owlbear-state")).to_be_visible()
        assert page.locator("#owlbear-state").text_content() == f"The update to v0.3 failed: {detail}"
        assert f"Update to v0.3: failed · {detail} ·" in page.locator("#update-state").text_content()
        assert page.locator("#owlbear-steps > li p-text").text_content() == line
        page.locator("#owlbear-log-box summary").click()
        expect(page.locator("#owlbear-log")).to_be_visible()
        assert page.locator("#owlbear-log").text_content().endswith(f" · Self-check: {line}")
        assert page.locator("#check-failure").text_content().endswith(f": {reason}.")
        banner = f"Installing Impeccable for OwlBear v0.3 failed: {packed}"
        assert banner in page.locator("#pack-install-banner").text_content()
        assert said == []


@pytest.mark.browser
def test_old_update_addresses_open_the_updates_pages_and_back_and_reload_keep_them(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """The old OwlBear address keeps the project and replaces itself in history. A failed read shows its warning."""
    a = registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/memory?project={a.id}#token=t")
        page.goto(f"{base}/maintenance?project={a.id}#owlbear")
        expect(page).to_have_url(f"{base}/updates/owlbear?project={a.id}")
        expect(page.get_by_role("heading", level=1)).to_have_text("OwlBear update")
        page.reload()
        expect(page).to_have_url(f"{base}/updates/owlbear?project={a.id}")
        expect(page.locator("#check-title, #check-unread")).to_have_count(1)
        page.go_back()
        expect(page).to_have_url(f"{base}/memory?project={a.id}")  # the old address left no entry
        page.go_forward()
        expect(page).to_have_url(f"{base}/updates/owlbear?project={a.id}")
        page.goto(f"{base}/config#machine-title")
        expect(page).to_have_url(f"{base}/config?project={a.id}#this-machine")
        expect(page.locator("#machine-title")).to_be_focused()
        page.goto(f"{base}/maintenance?project={a.id}")
        expect(page.get_by_role("heading", level=1)).to_have_text("Maintenance")
        page.evaluate("location.hash = 'owlbear'")
        expect(page).to_have_url(f"{base}/updates/owlbear?project={a.id}")

        page.route("**/api/next/updates", lambda route: route.abort())
        page.goto(f"{base}/updates/owlbear?project={a.id}")
        expect(page.locator("#check-unread")).to_contain_text("Could not read the update checks")
        expect(page.locator("#owlbear-start")).to_be_visible()


def decided(shared: Path, folder: str, *statements: str, **more) -> None:
    """Write fixture decisions in *folder* of the shared repository (Global's when empty); *more* sets other fields."""
    scope = Scope.PROJECT if folder else Scope.GLOBAL
    for said in statements:
        write(Decision(id=new_id(), title=said, statement=said, scope=scope, project=folder, origin=Origin.AUTONOMOUS,
                       actor="shaper", created_at=datetime.now(UTC), **{"state": State.IN_FORCE} | more),
              shared / folder if folder else shared)  # fmt: skip


def publish_decisions(shared: Path) -> None:
    for args in (("add", "-A"), ("commit", "-qm", "seed"), ("push", "-q", "origin", "HEAD")):
        subprocess.run(  # noqa: S603 - Inline fixture Git add/commit/push loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=shared, check=True, capture_output=True
        )


@pytest.mark.browser
@pytest.mark.timeout(90)  # publishing decisions and opening five scope views: 12 s alone, over 30 s on a loaded machine
def test_decisions_under_all_projects_sum_up_each_scope_and_open_its_view_even_with_a_project_unread(
    tmp_path: Path, monkeypatch, pds, shared_repo
) -> None:
    """D-01M63C6PMT4FX370W6B2VS9HAM, D-01M5ZGHDMEG897N2SD1XNEXYNQ: All projects shows Global, OwlBear and one summary
    per project, each opening its view; a project that cannot be read says why, never left out, the rest still
    showing as each is read."""
    shared = shared_repo[0]
    monkeypatch.setenv(data_place.VIEW, str(shared))
    a, b, gone = (registry.register(clone(tmp_path / n)) for n in ("alpha", "beta", "gone"))
    shutil.rmtree(tmp_path / "gone")
    decided(shared, "", "Pages are plain HTML.")
    decided(shared, "", "Every page has one primary.")
    decided(shared, "owlbear", "Lint once.")
    decided(shared, "alpha", "Notes live in SQLite.")
    decided(shared, "alpha", "Notes sync nightly.", state=State.DRAFT)
    publish_decisions(shared)
    with browsing(monkeypatch, pds, 390) as (page, base):
        held: list = []

        def hold(route) -> None:  # a builtin's bound method cannot be a Playwright handler
            held.append(route)

        page.route(f"**/p/{b.id}/api/next/decisions?*", hold)
        page.goto(f"{base}/decisions#token=t")
        expect(page).to_have_url(f"{base}/decisions")  # no project is chosen for the owner
        rows = page.locator("#scopes .scope")
        expect(rows.locator("h3")).to_have_text(["Global", "OwlBear", "alpha", "beta", "gone"])
        row = {
            key: page.locator(f'#scopes .scope[data-key="{key}"]') for key in ("global", "owlbear", a.id, b.id, gone.id)
        }
        expect(row[a.id]).to_contain_text("1 in force · 1 draft")  # read while beta's read is held
        expect(row[b.id]).to_have_attribute("aria-busy", "true")
        expect(row[b.id].get_by_role("alert", name="Loading", exact=True)).to_have_count(1)
        expect(row[gone.id].locator("p-spinner")).to_have_count(0)
        expect(row["global"]).to_contain_text("2 in force · 0 drafts")
        expect(row["owlbear"]).to_contain_text("1 in force · 0 drafts")
        expect(row["owlbear"].locator("p-tag", has_text="OwlBear's own")).to_have_count(1)
        expect(row[gone.id]).to_contain_text("gone is replaced: ")
        expect(row[gone.id].get_by_role("link", name="Open Projects")).to_have_attribute("href", "/projects")
        until(page, lambda: held)
        held.pop().fulfill(status=503, json={"detail": "beta's host is busy"})
        expect(row[b.id]).to_contain_text("Could not read it: beta's host is busy")
        expect(row[b.id]).to_have_attribute("aria-busy", "false")
        expect(row[b.id].locator("p-spinner")).to_have_count(0)
        row[b.id].get_by_role("button", name="Read beta again").click()
        until(page, lambda: held)
        held.pop().fulfill(json={"available": False, "reason": "beta's data is behind", "decisions": []})
        expect(row[b.id]).to_contain_text("Could not read it: beta's data is behind")  # answered, yet unread: retried
        page.unroute(f"**/p/{b.id}/api/next/decisions?*")
        row[b.id].get_by_role("button", name="Read beta again").click()
        expect(row[b.id]).to_contain_text("0 in force · 0 drafts")
        assert targets(page.locator("#scopes a, #scopes button")) == []
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        each_scope_opens_its_view_and_leads_back(page, pds, base, row, a)


@pytest.mark.browser
def test_owlbears_fixed_scope_stays_its_one_row_once_its_own_project_is_registered(
    tmp_path: Path, monkeypatch, pds, shared_repo
) -> None:
    """D-01M5ZGHDMEG897N2SD1XNEXYNQ, D-01M6JZQEEAXBNNH9P05HT7JNH2: with OwlBear's own clone registered, All projects
    still shows OwlBear once, as the fixed scope tagged as OwlBear's own, never as a project row too."""
    shared = shared_repo[0]
    monkeypatch.setenv(data_place.VIEW, str(shared))
    decided(shared, "owlbear", "Lint once.")
    publish_decisions(shared)
    registry.register(clone(tmp_path / "alpha"))
    registry.register(clone(tmp_path / "mine", origin=OWLBEAR_ORIGIN))
    with browsing(monkeypatch, pds, 390) as (page, base):
        page.goto(f"{base}/decisions#token=t")
        for _ in ("loaded", "reloaded"):
            expect(page.locator("#scopes .scope h3")).to_have_text(["Global", "OwlBear", "alpha"])
            row = page.locator('#scopes .scope[data-key="owlbear"]')
            expect(row).to_contain_text("1 in force · 0 drafts")
            expect(row.locator("p-tag", has_text="OwlBear's own")).to_have_count(1)
            page.reload()


@pytest.mark.browser
def test_a_view_that_cannot_be_read_says_why_without_widening_a_phone(tmp_path: Path, monkeypatch, pds) -> None:
    """A long path in a notice's reason wraps: the page never scrolls sideways at 390 pixels."""
    registry.register(clone(tmp_path / "alpha"))
    reason = (
        "the project owlbear has no folder in /private/var/folders/8w/3kzhj2010nz0gn9k7hz3byp/T/tmp.x/.owlbear/data"
    )
    with browsing(monkeypatch, pds, 390) as (page, base):
        page.route("**/owlbear/decisions?*", lambda route: route.fulfill(json={
            "available": False, "reason": reason, "decisions": [], "topics": [], "total": 0}))  # fmt: skip
        page.goto(f"{base}/decisions?view=global#token=t")
        expect(page.locator("#unavailable")).to_contain_text(reason)
        expect(page.locator("#weeks")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth") <= 390


def each_scope_opens_its_view_and_leads_back(page, pds, base: str, row: dict, a: registry.Project) -> None:
    """Global's and OwlBear's views hold only theirs and lead back; a project's opens its page; an unlisted project
    opens the overview."""
    row["global"].get_by_role("link", name="Global").click()
    expect(page).to_have_url(f"{base}/decisions?view=global")
    expect(page.locator("#shown")).to_have_text("Global · 2 shown")
    expect(page.locator(".entry")).to_have_count(2)
    expect(pds.select(page, "Show")).to_have_count(0)
    page.locator(".entry", has_text="Pages are plain HTML.").locator("summary").click()
    expect(page.locator("#detail")).to_contain_text("Origin")
    expect(page.get_by_role("button", name="Record an exception")).to_have_count(0)  # no project to own one
    page.get_by_role("link", name="All projects").click()
    expect(page).to_have_url(f"{base}/decisions")
    row["owlbear"].get_by_role("link", name="OwlBear").click()
    expect(page.locator("#shown")).to_have_text("OwlBear · 1 shown")
    expect(page.locator(".entry")).to_have_text([re.compile("Lint once")])
    page.goto(f"{base}/decisions")
    row[a.id].get_by_role("link", name="alpha").click()
    expect(page).to_have_url(f"{base}/decisions?project={a.id}")
    expect(page.locator(".entry", has_text="Notes live in SQLite.")).to_have_count(1)
    page.goto(f"{base}/decisions?project=nobody")  # a project no longer listed opens the overview
    expect(page).to_have_url(f"{base}/decisions")


FAILED_500 = "Failed to load resource: the server responded with a status of 500 (Internal Server Error)"


@pytest.mark.browser
def test_an_error_no_machine_route_caught_shows_whole_on_its_page_and_in_the_host_log(
    monkeypatch, pds, caplog, whole_error
) -> None:
    """#971: the machine's held-sessions read failing with an error nothing catches, a command's with its output, says
    it whole on Maintenance, as the host log's traceback does."""
    read, whole, logged_whole = uncaught(whole_error)
    monkeypatch.setattr(maintenance.Maintenance, "read", read)
    with browsing(monkeypatch, pds) as (page, base), logged(caplog):
        broke = errors(page)
        with page.expect_response("**/api/next/maintenance/sessions") as answered:
            page.goto(f"{base}/maintenance#token=t")
        assert (answered.value.status, answered.value.json()) == (500, {"detail": whole})
        assert page.locator("#sessions-error").text_content().strip() == f"Could not read the held sessions: {whole}."
        assert traced(caplog, page) == {("Exception in ASGI application\n", logged_whole)}
        assert set(broke) == {FAILED_500}  # the browser's own line for the answer, no script error


@pytest.mark.browser
def test_a_recovery_no_route_caught_shows_its_whole_error_in_the_held_sessions_row(
    monkeypatch, pds, whole_error
) -> None:
    """#971: releasing a held session failing with an error nothing catches says it whole in that session's row."""
    held = {"id": "s-1", "project": "p", "kind": "pack", "started_at": "2026-10-25T00:00:00+00:00"}
    held |= {"workspace": "/w/s-1", "reason": "no Run returned", "state": "held", "recoverable": True}

    def recover(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(whole_error)

    monkeypatch.setattr(maintenance.Maintenance, "read", lambda _self: {"sessions": [held]})
    monkeypatch.setattr(maintenance.Maintenance, "recover", recover)
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/maintenance#token=t")
        page.get_by_label("The computer has rebooted since this session failed").check()
        page.get_by_role("button", name="Release this session").click()
        with page.expect_response("**/api/next/maintenance/sessions/s-1/recover") as answered:
            pds.answer(page, "Release")
        assert answered.value.status == 500
        refused = page.locator("#sessions > li p-inline-notification")
        refused.wait_for()
        assert refused.text_content().strip() == f"RuntimeError: {whole_error}"


@pytest.mark.browser
def test_an_error_no_project_route_caught_shows_whole_on_its_page_and_in_the_host_log(
    tmp_path: Path, monkeypatch, pds, caplog, whole_error
) -> None:
    """#971: a project's maintenance read, through the machine host's dispatcher, failing with an error nothing catches
    says it whole on that project's Maintenance page, as the host log's traceback does."""
    alpha = registry.register(clone(tmp_path / "alpha"))
    read, whole, logged_whole = uncaught(whole_error)
    monkeypatch.setattr(pack_routes, "overview", read)
    with browsing(monkeypatch, pds) as (page, base), logged(caplog):
        broke = errors(page)
        with page.expect_response(f"**/p/{alpha.id}/api/next/maintenance") as answered:
            page.goto(f"{base}/maintenance?project={alpha.id}#token=t")
        assert (answered.value.status, answered.value.json()) == (500, {"detail": whole})
        notice = page.locator("#error")
        expect(notice).to_be_visible()
        assert notice.text_content().strip() == whole
        assert traced(caplog, page) == {("Exception in ASGI application\n", logged_whole)}
        assert set(broke) == {FAILED_500}


@pytest.fixture
def owner_history_page(tmp_path: Path, pds, shared_repo, monkeypatch, whole_error):
    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    entry = registry.register(clone(tmp_path / "shop"))
    _git(Path(entry.path), "branch", "-M", "main")
    reason = "the curator's result stays intact\nwith its detail"
    run = curation_runs.FolderRun(state="failed", started_at=datetime.now(UTC), reason=reason)
    (local_home.root() / curation_runs.STATE).write_text(curation_runs.Runs(folders={"shop": run}).model_dump_json())
    error = subprocess.TimeoutExpired(["git", "log"], 10, output=whole_error.encode(), stderr=b"owner history stderr")
    error.add_note("owner history note")
    real = subprocess.run

    def history(args, **kwargs):
        if args[:2] == ["git", "log"]:
            raise error
        return real(args, **kwargs)

    monkeypatch.setattr(pack_routes.subprocess, "run", history)
    notice = f"the owner's memory history could not be read, so it is not counted: {failure(error)}"
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        yield page, base, entry.id, notice, reason
        assert said == []


@pytest.mark.browser
@pytest.mark.parametrize("scope", ["project", "all"])
def test_owner_history_qualifies_a_failed_curation_in_both_maintenance_views(
    owner_history_page, tmp_path: Path, scope
) -> None:
    page, base, pid, notice, reason = owner_history_page
    path = f"/maintenance?project={pid}" if scope == "project" else "/maintenance"
    page.goto(f"{base}{path}#token=t")
    surface = (
        page.locator("#actions > li", has_text="Memory curation")
        if scope == "project"
        else page.locator(f'#projects .scope[data-key="{pid}"] .runs > li', has_text="Memory curation")
    )
    expect(surface).to_contain_text("(memory curator): failed, ")
    page.screenshot(path=str(tmp_path / f"maintenance-{scope}-failed.png"), full_page=True)
    expect(surface).to_contain_text(notice)
    assert notice in surface.text_content()
    expect(surface).not_to_contain_text("never run")
    expect(surface).not_to_contain_text("Never run")
    if scope == "project":
        assert reason in surface.text_content()
    else:
        expect(surface).not_to_contain_text(reason)  # tagged runs' detail stays on the project page


@pytest.mark.browser
def test_maintenance_under_all_projects_sums_up_each_project_and_opens_it_even_with_a_project_unread(
    tmp_path: Path, monkeypatch, pds, shared_repo
) -> None:
    """D-01M63C6PMT4FX370W6B2VS9HAM: All projects shows one maintenance summary per project, each opening it; a
    project that cannot be read says why and the rest still shows. OwlBear's own, added last, comes first with its tag
    (D-01M6JZQEEAXBNNH9P05HT7JNH2)."""
    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    a, b = (registry.register(clone(tmp_path / n)) for n in ("alpha", "beta"))
    own = registry.register(clone(tmp_path / "mine", origin=OWLBEAR_ORIGIN))
    with browsing(monkeypatch, pds) as (page, base):
        held: list = []

        def hold(route) -> None:  # a builtin's bound method cannot be a Playwright handler
            held.append(route)

        page.route(f"**/p/{b.id}/api/next/maintenance", hold)
        page.goto(f"{base}/maintenance#token=t")
        row = {p.id: page.locator(f'#projects .scope[data-key="{p.id}"]') for p in (a, b, own)}
        expect(page.locator("#projects h3")).to_have_text(["OwlBear", "alpha", "beta"])
        expect(page.locator("#page > p-spinner")).to_have_count(0)  # the page's own went with the first rows
        expect(row[a.id]).to_contain_text("Memory curation: never run")  # read while beta's read is held
        expect(page.locator('#projects .scope[aria-busy="true"]')).to_have_count(1)
        expect(row[b.id]).to_have_attribute("aria-busy", "true")
        expect(row[b.id].get_by_role("alert", name="Loading", exact=True)).to_have_count(1)
        until(page, lambda: held)
        held.pop().abort()
        expect(row[b.id]).to_have_attribute("aria-busy", "false")
        expect(row[b.id].locator("p-spinner")).to_have_count(0)
        page.unroute(f"**/p/{b.id}/api/next/maintenance")
        page.route(f"**/p/{b.id}/api/next/maintenance", lambda route: route.abort())
        expect(row[own.id].locator("p-tag", has_text="OwlBear's own")).to_have_count(1)
        expect(page.locator("#projects p-tag", has_text="OwlBear's own")).to_have_count(1)
        expect(row[a.id]).to_contain_text("Memory curation: never run")
        expect(row[b.id]).to_contain_text("Could not read it: Delivery is not running")
        expect(row[b.id].get_by_role("button", name="Read beta again")).to_be_visible()
        expect(page.locator("#curation-title, #curation-error")).not_to_have_count(0)  # the machine's parts stay
        assert targets(page.locator("#projects a, #projects button")) == []
        alpha_answers_while_curation_runs(page, row[a.id], a)
        alpha_says_who_ran_memory_curation_last(page, row[a.id], a)
        row[a.id].get_by_role("link", name="alpha").click()
        expect(page).to_have_url(f"{base}/maintenance?project={a.id}")
        expect(page.locator("#actions")).to_contain_text("Memory curation")


def telling(last: dict):
    """A route handler answering with the real maintenance actions, Memory curation's last run replaced by *last*."""

    def told(route) -> None:  # one parameter: Playwright hands a two-parameter handler the request too
        body = route.fetch().json()
        route.fulfill(json=[x | {"last": last} if x["name"] == "Memory curation" else x for x in body])

    return told


def alpha_says_who_ran_memory_curation_last(page, row, a: registry.Project) -> None:
    """N1 (D-01M63CF1XKCCF6TP60734BTMWD): the summary says whether the curator or the owner ran Memory curation."""
    at = "2026-01-02T03:04:05+00:00"
    for last, said in [
        ({"by": "curation", "state": "done", "started_at": None, "ended_at": at, "reason": ""},
         "Memory curation (memory curator): done, "),
        ({"by": "owner", "state": "done", "action": "approve Run ruff first", "ended_at": at},
         "Memory curation (your memory action): approve Run ruff first, "),
        ({"by": "owner", "state": "done", "action": "approve Run ruff first", "ended_at": at,
          "reason": "memory curation's runs could not be read, so they are not counted: bad JSON"},
         " — memory curation's runs could not be read, so they are not counted: bad JSON"),  # a qualification stays
    ]:  # fmt: skip
        page.route(f"**/p/{a.id}/api/next/maintenance", telling(last))
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(row).to_contain_text(said)
        page.unroute(f"**/p/{a.id}/api/next/maintenance")


def alpha_answers_while_curation_runs(page, row, a: registry.Project) -> None:
    """While curation runs the page looks again every five seconds; a project read slower than that still shows."""
    running = {"available": True, "folders": [{"folder": "alpha", "state": "running", "entries": []}]}
    page.route("**/api/next/curation", lambda route: route.fulfill(json=running))
    held: list = []

    def hold(route) -> None:  # a builtin's bound method cannot be a Playwright handler
        held.append(route)

    page.route(f"**/p/{a.id}/api/next/maintenance", hold)
    with page.expect_request("**/api/next/curation"):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")  # reads all again, curation running
    until(page, lambda: held)
    with page.expect_request("**/api/next/curation", timeout=10000):
        pass  # the look again five seconds later
    held[0].continue_()
    expect(row).to_contain_text("Memory curation: never run")
    expect(row).to_have_attribute("aria-busy", "false")
    page.unroute(f"**/p/{a.id}/api/next/maintenance")
    page.unroute("**/api/next/curation")


def errors(page: Page) -> list[str]:
    """The console errors *page* logs from now on."""
    said: list[str] = []
    page.on("console", lambda m: said.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: said.append(str(e)))
    return said


def test_a_long_step_error_shows_whole_on_the_status_line(tmp_path: Path, monkeypatch, whole_error: str) -> None:
    """#895 K1: gh's whole multiline stderr reaches the engine step's event and outcome."""
    store = Store(tmp_path / "store")
    store.write_profile(Profile(entries={profile.REPO: ProfileEntry(state="known", value="o/r")}))
    ran = []

    def refused(argv, _body, _timeout, _cwd, _env):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", f"gh: {whole_error}\n".encode())

    monkeypatch.setattr(runner.profile, "provider", lambda _p, r, _w: GhProvider(r, writer=None, runner=refused))
    with store.lock("c1") as lock:
        c = Change(slug="c1", step=Step(kind=StepKind.FOLLOW), names=Names(pr=7))
        store.write(lock, c)
        runner._engine(store, lock, c, tmp_path)  # noqa: SLF001
    gh = f"CalledProcessError: Command '{ran[-1]}' returned non-zero exit status 1."
    reason = f"ProviderError: read_pull_request: {whole_error}\n{gh}"
    step = next(e for e in store.events("c1") if e.get("event") == "step")
    assert (step["exit"], step["reason"], store.read("c1").outcome.reason) == (Exit.RETRY, reason, reason)
    page = TestClient(api.create_app(store, "tok", Host(store, tmp_path)), base_url="http://127.0.0.1",
                      headers={"authorization": "Bearer tok"})  # fmt: skip
    o = store.read("c1").outcome
    episode = f"network failing for \\d+ s, attempt 1, next try at {o.wake_at:%H:%M}"
    line = f"Publish · retrying: {re.escape(reason)} · {episode}"
    assert re.fullmatch(line, page.get("/api/next/changes/c1").json()["line"])


@pytest.mark.browser
def test_a_long_undo_failure_is_asked_whole(tmp_path: Path, monkeypatch, pds, whole_error: str) -> None:
    """#895 K5: the undo's failure, git's whole output, is asked on the Changes page and logged whole."""
    alpha = registry.register(clone(tmp_path / "alpha", "c1"))
    work = clone(tmp_path / "work")
    base = runner.worktree.git(work, "rev-parse", "HEAD").strip()
    (work / "a.txt").write_text("b\n")
    for args in (["add", "a.txt"], ["commit", "-qm", "build b"]):
        subprocess.run(  # noqa: S603 - Inline fixture Git add/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(work), *args], check=True
        )
    head = runner.worktree.git(work, "rev-parse", "HEAD").strip()
    real = runner.worktree.git

    def refused(cwd, *args):
        if args[0] == "revert":
            raise subprocess.CalledProcessError(1, "git revert", stderr=whole_error.encode())
        return real(cwd, *args)

    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: work)
    monkeypatch.setattr(runner.worktree, "git", refused)
    store = Store.open(Path(alpha.path))
    with store.lock("c1") as lock:
        task = Task(id="t1", title="one", scope=["a.txt"], base=base, spans=[f"{base}..{head}"])
        c = Change(
            slug="c1",
            brief=Brief(version=1),
            plan=Plan(tasks=[task]),
            names=Names(branch="owlbear/c1", target="main"),
            step=Step(kind=StepKind.BUILD, task="t1", mode=round_flow.RETRY),
            loops={"t1": RoundLoop(subject="t1", policy=RoundPolicy())},
        )
        store.write(lock, c)
        assert retry.undone(store, lock, c, work)
    why = f"CalledProcessError: Command 'git revert' returned non-zero exit status 1.\n{whole_error}"
    asked = (
        "Delivery could not undo the work you rejected (attempt 1 of task t1), so it cannot build it afresh: have the "
        "kept work reviewed once more instead? The work waits on your answer."
    )
    assert [e.get("error") for e in store.events("c1") if e["event"] == "undo"] == [why]
    q = store.read("c1").questions[-1]
    with browsing(monkeypatch, pds) as (page, url):
        said = errors(page)
        opened(page, url, alpha.id, "c1")
        form = page.locator("section.act", has_text=f"Question {q.id}")
        expect(form).to_be_visible()
        assert form.locator("p-text").first.text_content() == asked
        form.locator("details > summary", has_text="Details").click()
        assert form.locator("details p-text").first.text_content() == why
        assert said == []


@pytest.mark.browser
def test_a_long_event_reason_shows_whole_in_recent_activity(tmp_path: Path, monkeypatch, pds, whole_error: str) -> None:
    """#895 K2: a labelling failure, gh's whole multiline stderr, reads whole in the Change's recent activity."""
    alpha = registry.register(clone(tmp_path / "alpha", "c1"))
    store = Store.open(Path(alpha.path))
    ran = []

    def refused(argv, _body, _timeout, _cwd, _env):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", f"gh: {whole_error}\n".encode())

    pr = PullRequest(
        repository="o/r", number=7, node_id="n", url="https://x/pull/7", head_branch="owlbear/c1", head_sha="a" * 40,
        base_branch="main", draft=True, state="open", merged=False, merge_commit_sha=None,
    )  # fmt: skip
    entries = {profile.REPO: ProfileEntry(state="known", value="o/r")}
    with store.lock("c1") as lock:
        ctx = Ctx(
            store,
            lock,
            tmp_path,
            Profile(entries=entries),
            GhProvider("o/r", writer=None, runner=refused),
            datetime.now(UTC),
        )
        publish.labelled(ctx, store.read("c1"), pr, ["owlbear"])
    (event,) = [e for e in store.events("c1") if e["event"] == "labels-failed"]
    gh = f"CalledProcessError: Command '{ran[-1]}' returned non-zero exit status 1."
    reason = f"ProviderError: add_labels: {whole_error}\n{gh}"
    assert event["reason"] == reason
    with browsing(monkeypatch, pds, details=True) as (page, url):
        said = errors(page)
        opened(page, url, alpha.id, "c1")
        line = page.locator("ol.log > li", has_text="Could not label PR #7").locator(":scope > span")
        assert line.text_content() == f"Could not label PR #7 with owlbear: {reason}"
        assert said == []


@pytest.mark.browser
def test_recent_activity_keeps_the_paths_in_what_was_recorded(tmp_path: Path, monkeypatch, pds, whole_error) -> None:
    """#921: a recorded reason, message, cleanup, error or notice shows whole with its paths; the log's own wording
    names a file."""
    alpha = registry.register(clone(tmp_path / "alpha", "c1"))
    store = Store.open(Path(alpha.path))
    kept = f"{whole_error}\nkept /Users/o/app/big/data.bin beside big/cache.db"
    message = f"{whole_error}\nsee /Users/o/app/.github/workflows/ci.yml and .github/workflows/ci.yml"
    cleanup = "git clean failed:\n/Users/o/app/web/node_modules/x.lock and web/dist/app.js are busy"
    notice = "read /Users/o/app/conf/a.toml\nthen conf/b.toml"
    draft = ["title: too long in /Users/o/app/briefs/fix.md", whole_error]
    refused = ["changed: /Users/o/app/src/main.py is outside the task", whole_error]
    lint = ["lint: ruff found problems in /Users/o/app/src/main.py", "lint: biome broke on web/app.json"]
    failed = f"RuntimeError: {whole_error}"
    install = f"`npm ci` did not start: PermissionError: [Errno 13] {whole_error}\nNOTE-MARK"
    events = [
        {"event": "tool", "tool": "view", "summary": "Read /Users/o/app/src/main.py"},
        {"event": "workspace-kept", "path": "/Users/o/.owlbear/worktrees/app-c1", "reason": kept},
        {"event": "merge-enqueue", "pr": 7, "status": "unknown", "message": message},
        {"event": "prepared-end", "check": "web", "cleanup": cleanup},
        {"event": "mystery-thing", "notice": notice},
        {"event": "fix-draft-failed", "key": "main:ci:abc", "errors": draft},
        {"event": "tool", "tool": "submit_result", "accepted": False, "errors": refused},
        {"event": "lint-unresolved", "errors": lint},
        {"event": "request-failed", "operation": "tasks.list", "error": failed},
        {"event": "ro-install", "package": "app", "command": "npm ci", "seconds": 0.1, "ok": False, "error": install},
    ]
    with store.lock("c1") as lock:
        for e in events:
            store.log(lock, "c1", {**e, "at": datetime.now(UTC).isoformat()})
    lines = {
        "Read main.py": "Read main.py",
        "Workspace app-c1 kept": f"Workspace app-c1 kept: {kept}",
        "Merge queue for PR #7": f"Merge queue for PR #7: {message}",
        "Check web ended": f"Check web ended; cleanup incomplete: {cleanup}",
        "Mystery thing": f"Mystery thing: {notice}",
        "Could not draft": f"Could not draft a fix Change: {'; '.join(draft)}",
        "Submitted its result": f"Submitted its result (refused): {'; '.join(refused)}",
        "Lint problems": f"Lint problems left unresolved: {'; '.join(lint)}",
        "Request tasks.list": f"Request tasks.list failed ({failed})",
        "npm ci in app": f"npm ci in app failed: {install}",
    }
    with browsing(monkeypatch, pds, details=True) as (page, url):
        said = errors(page)
        opened(page, url, alpha.id, "c1")
        for start, line in lines.items():
            shown = page.locator("ol.log > li", has_text=start).locator(":scope > span")
            assert shown.text_content() == line
        assert said == []


def _git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@t"]
    done = subprocess.run(  # noqa: S603 - _git callers build fixture Git add/branch/clone/commit argv and repository operands; no shell.
        [resolve_git_executable(), *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def ui_change(tmp_path: Path, install: str) -> tuple[Store, Change, str]:
    """A Change on owlbear/c1 whose page says "before" at main and "after" at its head, whose install fails."""
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "site").mkdir()
    for said in ("before", "after"):
        (work / "site" / "index.html").write_text(said)
        _git(work, "add", "site/index.html")
        _git(work, "commit", "-q", "-m", said)
        if said == "before":
            _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
            _git(work, "switch", "-q", "-c", "owlbear/c1")
    alpha = registry.register(clone(tmp_path / "alpha", "c1"))
    store = Store.open(Path(alpha.path))
    store.write_profile(Profile(entries={"install:.": ProfileEntry(state="known", value=install)}))
    home = VisualState(name="home", path="/", expect="The greeting is centred")
    c = Change(
        slug="c1", brief=Brief(version=1, ui=True, visual=[home]),
        plan=Plan(tasks=[Task(id="t1", title="g", scope=["site"])]),
        names=Names(branch="owlbear/c1", target="main", worktree=str(work)),
        env=Environment(check=VISUAL, command="true", directory="site", ready_url="http://127.0.0.1:9/"),
        step=Step(kind=StepKind.CHECK, task=VISUAL),
    )  # fmt: skip
    return store, c, alpha.id


def shown_texts(page: Page, base: str, of: str, section: str) -> list[str]:
    """The texts of the Changes page's *section*, once it shows."""
    opened(page, base, of, "c1")
    found = page.locator("section", has_text=section).last
    expect(found).to_be_visible()
    return found.locator("p-text").all_text_contents()


def refusing_pack(tmp_path: Path, text: str) -> tuple[Path, SimpleNamespace]:
    """A file holding *text*, and an Impeccable pack whose engine fails with it as its stderr; each run's arguments
    are a tab-separated line of ``calls.txt`` beside it."""
    said, engine, calls = tmp_path / "said.txt", tmp_path / "engine", shlex.quote(str(tmp_path / "calls.txt"))
    said.write_text(text)
    engine.write_text(
        f"#!/bin/sh\nprintf '%s\\t' \"$@\" >> {calls}\necho >> {calls}\ncat {shlex.quote(str(said))} >&2\nexit 1\n"
    )
    engine.chmod(0o755)
    return said, SimpleNamespace(bundle="", verified_engine=lambda: engine)


def engine_failures(tmp_path: Path, text: str) -> list[str]:
    """What the design detector said of each run of *refusing_pack*'s engine, in order."""
    engine, calls = str(tmp_path / "engine"), (tmp_path / "calls.txt").read_text().replace("\t\n", "\n")
    return [
        f"the design detector failed (1): CalledProcessError: Command '{[engine, *args.split(chr(9))]}' "
        f"returned non-zero exit status 1.\n{text}"
        for args in calls.splitlines()
    ]


def updated(store: Store, **update: object) -> None:
    """Change c1 by *update*."""
    with store.lock("c1") as lock:
        store.write(lock, store.read("c1").model_copy(update=update))


OVERLAP = JudgeFinding(
    id="design-1",
    state="home",
    width=1280,
    text="The greeting overlaps the header",
    rule="layout",
    severity="P1",
    introduced=True,
)
UNREAD = "the design judge's usage could not be read"  # its model diagnostic, waived by the owner, in the Details


def _decided(page: Page, base: str, of: str, store: Store, line: str) -> set[str]:
    """The texts of the round's question, which reads: headline, parts, the pictures' lines (*line* among them) and
    the ticked problem, the options with effects, the Details closed, then Comment and Pass or Fail."""
    texts = set(shown_texts(page, base, of, "Decide visual round 1"))
    form, c = page.locator("section", has_text="Decide visual round 1").last, store.read("c1")
    q, head = loop.open_question(c), c.visual_rounds[-1].head
    problem = form.locator(f"p-checkbox[label='{OVERLAP.text}']")
    folded = form.locator("details").filter(has=form.page.get_by_text("Details", exact=True))
    shown = [
        form.get_by_text(q.headline),
        *(
            form.locator("strong", has_text="Verdicts:")
            if p.label == "Verdicts"
            else form.get_by_text(f"{p.label}: {p.text}")
            for p in q.parts
        ),
        form.get_by_text(f"Visual check of {head[:7]}"),
        form.get_by_text(line),
        problem,
        *(form.get_by_text(f"{o.short} — {o.effect}") for o in q.options),
        folded,
        form.locator("p-textarea[label^='Comment']"),
        form.locator("p-button").filter(has_text=re.compile(r"^\s*Pass\s*$")),
        form.locator("p-button").filter(has_text=re.compile(r"^\s*Fail\s*$")),
    ]
    for s in shown:
        expect(s).to_be_visible()
    expect(folded).not_to_have_attribute("open", "")
    expect(folded).to_contain_text(f"design: {decision.MARK}{UNREAD}")
    assert problem.evaluate("e => e.checked") is True  # a failing judge's introduced problem is ticked for him
    assert in_dom_order(*shown)
    return texts


@pytest.mark.browser
@pytest.mark.timeout(90)  # git, the before capture and a real browser over three renders
def test_a_visual_round_shows_whole_errors(tmp_path: Path, monkeypatch, pds, capsys, whole_error: str) -> None:
    """#895 K4: a judge's whole error, the detector's whole refusals and the before capture's whole finding; #971: the
    detector's failure names its command."""
    said, pack = refusing_pack(tmp_path, whole_error)
    monkeypatch.setattr(design, "pack", lambda: pack)
    install = shlex.join(
        [sys.executable, "-c", f"import sys; sys.stdout.write(open({str(said)!r}).read()); sys.exit(3)"]
    )
    store, c, of = ui_change(tmp_path, install)
    with store.lock("c1") as lock:
        store.write(lock, c)
        runner._out(captures.at_merge_base(store, lock, c, Path(c.names.worktree)))  # noqa: SLF001 - as it prints
    note = f"`{shlex.join(shlex.split(install))}` failed: {whole_error}"
    b = store.read("c1").before

    def refused(**_k: object) -> None:
        raise RuntimeError(whole_error)

    page = SimpleNamespace(evaluate=lambda *_a: None, add_script_tag=refused)
    after = design.rendered(
        page, pack, c.brief.visual[0], width=1280, url="http://127.0.0.1:9/", browser="", cwd=tmp_path
    )
    sources, scanned = engine_failures(tmp_path, whole_error)  # the before capture's scan, then this one's
    why = (
        f"not scanned: DetectorError: the page refused the design detector: RuntimeError: {whole_error}; "
        f"the engine's own browser: DetectorError: {scanned}"
    )
    out = capsys.readouterr().out  # an earlier test's machine may still say it stopped, between these lines too
    assert all(
        message in out
        for message in (
            f"design detector: sources: {sources}\n",
            f"before: 0 screenshots at {b.head[:7]}; {note}\n",
            f"design detector: home at 1280: {why}\n",
        )
    ), out
    head, now = _git(Path(c.names.worktree), "rev-parse", "HEAD"), datetime.now(UTC)
    failing = Run("s", ending="error", detail=whole_error, termination=processes.Termination(confirmed=True))
    correct = judges.correctness([failing], carried.MODELS["reviewer"], now)
    looked = JudgeVerdict(lens="design", verdict="fail", reason=f"{decision.MARK}{UNREAD}", findings=[OVERLAP])
    unexplained = DetectorScan(state="home", width=1920, kind="page", scanned=False)
    finding = DetectorFinding(rule="side-tab", category="quality", advisory=False, where=".card")
    clean = DetectorScan(state="home", width=2400, kind="page", scanned=True, findings=[finding])
    kept = VisualRound(
        number=1,
        head=head,
        tree="t",
        widths=[1280, 1920, 2400],
        verdicts=[correct, looked],
        detector=[after, unexplained, clean],
        outcome="ask",
        model_waived=True,
        at=now,
    )
    items = [f"home at 1280px: {why}", "home at 1920px: no reason given", f"before, changed sources: {sources}"]
    line = f"The design detector could not scan: {'; '.join(items)}"
    with store.lock("c1") as lock:
        c = store.read("c1")
        c.visual = VisualResult(head=head, tree="t", at=now, design=[after, unexplained, clean])
        c.visual_rounds = [kept]
        store.write(lock, loop.apply(c, decision.ask(head, kept), now))
    with browsing(monkeypatch, pds) as (page, url):
        said = errors(page)
        assert {whole_error, line, f"Before: {note}"} <= _decided(page, url, of, store, line)
        assert page.get_by_text("What the design detector found (evidence for the judges)").count() == 1  # both
        updated(store, questions=[], visual_rounds=[kept.model_copy(update={"outcome": "merge"})])
        shown = shown_texts(page, url, of, "Before and after")
        assert [s for s in shown if "could not scan" in s] == [line]  # once: the judged capture shows the round's
        updated(store, visual_rounds=[])  # a failed shot is judged without a round: the capture keeps its scans
        assert line in shown_texts(page, url, of, "Before and after")
        updated(store, visual=None)
        before_only = {f"Not available: {note}", f"The design detector could not scan: changed sources: {sources}"}
        assert before_only <= set(shown_texts(page, url, of, "Before and after"))
        updated(store, visual_rounds=[kept.model_copy(update={"outcome": None})])  # a judge failed: no judged capture
        assert f"The design detector could not scan round 1 at {head[:7]}: {'; '.join(items[:2])}" in shown_texts(
            page, url, of, "Before and after"
        )  # beside the before capture's
        updated(store, visual=VisualResult(head=head, tree="t", at=now, design=[unexplained, clean]))  # a rerun
        assert {
            f"The design detector could not scan round 1 at {head[:7]}: {items[0]}",
            f"The design detector could not scan: {'; '.join(items[1:])}",
        } <= set(shown_texts(page, url, of, "Before and after"))  # the rerun lacks one
        assert said == []


@pytest.mark.browser
@pytest.mark.timeout(90)  # git, a real capture and a real browser
def test_a_failed_shot_shows_whole_on_the_changes_page(  # noqa: PLR0913, PLR0917 - its fixtures
    tmp_path: Path, monkeypatch, pds, failed_shots, capsys, whole_error: str
) -> None:
    """Playwright's whole error in the log, "Before and after", the repair task and the status line."""
    store, c, of = ui_change(tmp_path, "true")
    head, now = _git(Path(c.names.worktree), "rev-parse", "HEAD"), datetime.now(UTC)
    c, result = visual.judged(c, head, "t", failed_shots, verdict=None, now=now)
    found = [f"gone at 1280px: /gone did not answer: Error: {whole_error}",
             f"go at 1280px: state go step 1 (click 'Go'): Error: {whole_error}"]  # fmt: skip
    with store.lock("c1") as lock:
        store.write(lock, loop.apply(c, result, now))
    out = capsys.readouterr().out
    assert all(f"visual check: {f}\n" in out for f in found), out
    reason = f"Fix: the visual check of {head[:7]} failed: {found[0]} (see gone at 1280px)"
    with browsing(monkeypatch, pds, details=True) as (page, url):
        said = errors(page)
        opened(page, url, of, "c1")
        pictures = page.locator("section", has_text="Before and after").last
        expect(pictures).to_be_visible()
        assert pictures.locator("li").all_text_contents() == found
        assert page.locator("ol.plan > li").last.text_content() == f"to do{reason} from review"
        with store.lock("c1") as lock:  # a capture that fails before any shot is retried, its reason on the status line
            store.write(lock, loop.apply(c, visual.broken(f"Error: {whole_error}"), now))
        page.locator("#machine").get_by_role("button", name="Resume").click()
        expect(page.locator("#detail .row.status")).to_contain_text(f"capture failed: Error: {whole_error}")
        assert said == []


_UNREADABLE = "alpha's detail is unreadable just now"


def _unreadable(route) -> None:
    route.fulfill(status=503, json={"detail": _UNREADABLE})


def _gone(route) -> None:
    route.abort()


def _restarted(route) -> None:
    route.fulfill(status=401, json={"detail": "x"})


def _late_failure(route) -> None:
    route.fulfill(status=503, json={"detail": "late alpha failure"})


class _Held:
    """Every request of *page* to *url* from now on, held unanswered until released."""

    def __init__(self, page: Page, url: str) -> None:
        self.page, self.url, self.routes = page, url, []
        self.handler = self.hold  # one bound method, so that unroute finds it
        page.route(url, self.handler)

    def hold(self, route) -> None:
        self.routes.append(route)


def _release(*holds: _Held) -> None:
    for h in holds:
        h.page.unroute(h.url, h.handler)
        for route in h.routes:
            with suppress(Error):  # settled already, or given up by the page
                route.fallback()


class _TwoProjects:
    """The Changes page over projects alpha and beta, one Change "same" each; alpha's brief says what only its
    detail shows."""

    def __init__(self, page: Page, base: str, a: registry.Project, b: registry.Project) -> None:
        self.page, self.base, self.a, self.b = page, base, a, b
        self.lists = {p.id: f"**/p/{p.id}/api/next/changes" for p in (a, b)}
        self.detail = {p.id: f"{self.lists[p.id]}/same" for p in (a, b)}
        self.chosen, self.shown, self.error = page.locator("#chosen"), page.locator("#detail"), page.locator("#error")
        self.board, self.seen = page.locator("#list"), page.locator("#seen")
        self.read = page.locator("#detail:not(.stale)")

    def outcome(self, said: str) -> None:
        brief = Brief(version=1, approved_version=1, title="Alpha brief", outcome=said)
        shaping(Path(self.a.path), "Alpha brief", brief=brief, step=Step(kind=StepKind.BUILD))

    def card(self, p: registry.Project):
        return self.page.locator("#changes li.card", has_text=Path(p.path).name)

    def intent(self, p: registry.Project, said: str) -> None:
        url = f"{self.base}/p/{p.id}/api/next/changes/same/intent"
        assert self.page.request.post(url, data={"intent": said}, headers={"Authorization": "Bearer t"}).ok

    def live(self, timeout: float | None = None) -> None:
        expect(self.error).to_be_hidden(timeout=timeout)
        expect(self.board).not_to_have_class(re.compile(r"\bstale\b"), timeout=timeout)
        expect(self.seen).not_to_contain_text("last seen", timeout=timeout)

    def down(self, said: str) -> None:
        expect(self.error).to_contain_text(said)
        expect(self.board).to_have_class(re.compile(r"\bstale\b"))
        expect(self.seen).to_contain_text("last seen")

    def left(self, settle: Callable[..., None], *, reopen: bool = False) -> tuple[_Held, list[_Held]]:
        """Alpha's detail read pending, beta opened (and alpha reopened), then that read settled: the queued refresh's
        list reads held once they go out, so they cannot erase what the page made of it. Never both details pending."""
        a, b = self.a, self.b
        self.card(a).locator("a.open").click()
        expect(self.read).to_contain_text("Alpha as read again.", timeout=15000)
        old = _Held(self.page, self.detail[a.id])
        until(self.page, lambda: old.routes)
        held = [_Held(self.page, self.lists[p.id]) for p in (a, b)]
        self.card(b).locator("a.open").click()
        if reopen:
            self.card(a).locator("a.open").click()
        settle(old.routes[0])
        until(self.page, lambda: all(h.routes for h in held))
        return old, held


def _the_detail_read_fails_on_its_change(t: _TwoProjects) -> None:
    """AC-1, AC-2, AC-5: slow, then an HTTP error, then read again; reopened while failing; another card opens."""
    page, a, b = t.page, t.a, t.b
    page.goto(f"{t.base}/#token=t")
    t.card(a).locator("a.open").click()
    expect(t.read).to_contain_text("Alpha as first read.")
    slow = _Held(page, t.detail[a.id])  # no answer: beta's card goes on, alpha's detail stays as last read
    t.intent(b, "pause")
    expect(t.chosen).to_contain_text("Not read just now (Delivery is slow to answer", timeout=15000)
    expect(t.card(b).locator(".top p-tag")).to_have_text("Paused")
    t.live()
    expect(t.shown).to_have_class(re.compile(r"\bstale\b"))
    expect(t.shown).to_contain_text("Alpha as first read.")
    expect(t.chosen).to_contain_text("Shown as last read")
    page.route(t.detail[a.id], _unreadable)  # an HTTP error says the host's words
    _release(slow)
    expect(t.chosen).to_contain_text(f"Not read just now ({_UNREADABLE}).", timeout=15000)
    t.live()
    expect(t.shown).to_have_class(re.compile(r"\bstale\b"))
    t.outcome("Alpha as read again.")  # read again: the marker and the reason go
    page.unroute(t.detail[a.id], _unreadable)
    expect(t.read).to_contain_text("Alpha as read again.", timeout=15000)
    expect(t.chosen).not_to_contain_text("Shown as last read")
    expect(t.chosen).not_to_contain_text("Not read just now")
    page.route(t.detail[a.id], _unreadable)  # no detail held: reopened, alpha shows its title and the reason
    page.get_by_role("button", name="All Changes").click()
    t.card(a).locator("a.open").click()
    expect(t.shown).to_contain_text(f"Not read just now ({_UNREADABLE}).", timeout=15000)
    expect(t.shown.locator("h2")).to_have_text("Alpha brief")
    expect(t.shown.locator("h2")).to_be_focused()
    t.live()
    t.card(b).locator("a.open").click()  # and beta opens all the same
    expect(t.read).to_contain_text("in beta")
    page.unroute(t.detail[a.id], _unreadable)


def _late_reads_of_a_change_left(t: _TwoProjects) -> None:
    """AC-3: a late failure of a Change left shows nowhere, also when it is reopened; AC-4: unless the host is down or
    restarted, which the whole page says."""
    old, held = t.left(_late_failure)
    expect(t.chosen).not_to_contain_text("late alpha failure")
    t.live()
    _release(*held, old)
    expect(t.read).to_contain_text("in beta")
    old, held = t.left(_late_failure, reopen=True)
    expect(t.chosen).not_to_contain_text("late alpha failure")
    t.live()
    _release(*held)
    until(t.page, lambda: len(old.routes) > 1)  # the reopened Change's own read
    _release(old)
    expect(t.read).to_contain_text("Alpha as read again.")
    expect(t.chosen).not_to_contain_text("Not read just now")
    for settle, said in [(_gone, "Delivery is not running"), (_restarted, "Delivery restarted")]:
        old, held = t.left(settle)
        t.down(said)
        _release(*held, old)
        expect(t.read).to_contain_text("in beta")
        t.live()


def _the_lists_unread_are_the_whole_page_s(t: _TwoProjects) -> None:
    """AC-4, the lists: down, restarted, every one slow, and a fresh load that never read them."""
    page, lists = t.page, t.lists
    for answer, said in [(_gone, "Delivery is not running"), (_restarted, "Delivery restarted")]:
        page.route(lists[t.a.id], answer, times=1)
        t.down(said)
        expect(t.error).to_be_hidden(timeout=15000)
    page.route(lists[t.a.id], _gone, times=1)  # the lists read again show at once, beta's detail still unanswered
    t.intent(t.b, "resume")
    t.down("Delivery is not running")
    detail = _Held(page, t.detail[t.b.id])
    until(page, lambda: detail.routes, seconds=15)
    expect(t.card(t.b).locator(".top p-tag")).not_to_have_text("Paused", timeout=3000)
    t.live(timeout=3000)
    _release(detail)
    held = [_Held(page, url) for url in lists.values()]
    expect(t.error).to_contain_text("Delivery is slow to answer", timeout=15000)
    expect(t.board).to_have_class(re.compile(r"\bstale\b"))
    _release(*held)
    expect(t.error).to_be_hidden(timeout=15000)
    page.route(lists[t.a.id], _gone, times=1)
    page.goto(f"{t.base}/#token=t")
    expect(t.error).to_contain_text("Delivery is not running")
    expect(t.seen).not_to_contain_text("last seen")
    expect(t.error).to_be_hidden(timeout=15000)


def _narrow(t: _TwoProjects) -> None:
    """AC-1 below 64rem: the list hides beside a Change as ever, and is fresh behind "All Changes"."""
    t.page.set_viewport_size({"width": 390, "height": 800})
    t.page.route(t.detail[t.a.id], _unreadable)
    t.card(t.a).locator("a.open").click()
    expect(t.shown).to_contain_text(f"Not read just now ({_UNREADABLE}).", timeout=15000)
    expect(t.board).to_be_hidden()
    t.intent(t.b, "pause")
    t.page.get_by_role("button", name="All Changes").click()
    expect(t.board).to_be_visible()
    expect(t.card(t.b).locator(".top p-tag")).to_have_text("Paused", timeout=15000)
    t.live()


@pytest.mark.browser
@pytest.mark.timeout(240)  # its phases wait out the 5 s the page gives a read several times
def test_a_slow_or_failed_detail_read_stays_on_its_change_and_the_list_stays_live(
    tmp_path: Path, monkeypatch, pds
) -> None:
    """Issue #1436: a selected Change's own detail read that is slow or fails stays on that Change, as last read with
    the reason, while the lists stay fresh and clickable; a late failure of a Change left shows nowhere unless the host
    is down or restarted, which the whole page says, as a list read ending so does."""
    a, b = (registry.register(clone(tmp_path / n, "same")) for n in ("alpha", "beta"))
    with browsing(monkeypatch, pds, required=True) as (page, base):
        t = _TwoProjects(page, base, a, b)
        t.outcome("Alpha as first read.")
        _the_detail_read_fails_on_its_change(t)
        _late_reads_of_a_change_left(t)
        _the_lists_unread_are_the_whole_page_s(t)
        _narrow(t)
