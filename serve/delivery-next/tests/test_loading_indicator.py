"""The pages' one loading indicator: in #page below the headline until the page first renders, and per scope under
All projects until that scope's read ends."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import expect

from owlbear_delivery_next.machine_host import project
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.project_host.pages import PAGES
from owlbear_delivery_next.state_store import registry, spend_ledger

from .test_machine_pages import clone, page_at, serve, until
from .test_metrics_page import run

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Locator, Page

LISTING = "**/api/next/projects"  # the shared project list every page reads first (web/ui.mjs)
SPINNER = "**/porsche-design-system.spinner.*.js"  # the spinner's own lazily loaded PDS chunk
SLOW = "Delivery is slow to answer: no reply within 5 s. Try again in a moment."
# Records each animation frame from the first one on in which the headline shows while #page's indicator is not drawn.
BARE = """(() => {
    window.bare = [];
    const shows = (e) => e && e.checkVisibility({ visibilityProperty: true });
    const tick = () => {
        const h1 = document.querySelector("main > header h1");
        const s = document.querySelector("#page > p-spinner");
        const drawn = s && s.classList.contains("hydrated") && shows(s);
        if (shows(h1) && !drawn) window.bare.push(performance.now());
        requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
})()"""


@contextmanager
def opened(monkeypatch, pds) -> Iterator[tuple[Page, str]]:
    """A real Chromium page, which must start, and the machine host's address; no runner or readiness check runs."""
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)
    with serve() as (_machine, _server, base), page_at(base, pds, (1280, 800), required=True) as page:
        yield page, base


class Held:
    """A route handler that holds the GET requests it gets until released; later requests pass on."""

    def __init__(self) -> None:
        self.routes: list[Any] = []
        self.open = False

    def __call__(self, route: Any) -> None:
        if self.open or route.request.method != "GET":
            route.fallback()
        else:
            self.routes.append(route)

    def release(self) -> None:
        self.open = True
        while self.routes:
            self.routes.pop().fallback()

    def release_one(self) -> None:
        """Lets the earliest held request on; later ones are still held."""
        self.routes.pop(0).fallback()


def indicator(scope: Locator) -> Locator:
    """The loading indicator in *scope*, found by its accessible name."""
    return scope.get_by_role("alert", name="Loading", exact=True)


def heading(page: Page) -> Locator:
    return page.locator("main > header h1")


def alone(page: Page) -> None:
    """#page shows the one indicator and nothing else."""
    expect(indicator(page.locator("#page"))).to_have_count(1)
    expect(page.locator("#page > *")).to_have_count(1)


@pytest.mark.browser
@pytest.mark.parametrize("path", [p for p, _, _ in PAGES])
def test_each_page_shows_one_indicator_below_its_headline_while_the_project_list_is_read(
    monkeypatch, pds, path: str
) -> None:
    """AC-1, AC-3: from the first frame while the shared project list is read, the headline never shows without #page's
    one indicator below it; it goes as the page renders."""
    with opened(monkeypatch, pds) as (page, base):
        page.add_init_script(BARE)
        held = Held()
        page.route(LISTING, held)
        page.goto(f"{base}{path}#token=t")
        shown = indicator(page.locator("#page"))
        expect(shown).to_have_count(1)
        expect(shown).to_be_visible()
        expect(heading(page)).to_be_visible()
        assert page.locator("#page p-spinner").count() == 1
        top, spinner = heading(page).bounding_box(), page.locator("#page p-spinner").bounding_box()
        assert spinner["y"] >= top["y"] + top["height"]
        until(page, lambda: held.routes)
        assert page.evaluate("window.bare") == []
        held.release()
        expect(page.locator("#page p-spinner")).to_have_count(0)


@pytest.mark.browser
def test_the_headline_never_shows_bare_while_the_spinner_s_chunk_is_on_its_way(monkeypatch, pds) -> None:
    """AC-1: on a cold start, the headline waits for the indicator and shows in the same frame as it."""
    with opened(monkeypatch, pds) as (page, base):
        page.add_init_script(BARE)
        listing, chunk = Held(), Held()
        page.route(LISTING, listing)
        page.route(SPINNER, chunk)
        page.goto(f"{base}/metrics#token=t", wait_until="commit")  # the held chunk holds the page's load event
        until(page, lambda: chunk.routes)
        page.wait_for_timeout(500)  # PDS has defined the heading meanwhile
        expect(page.locator("main > header p-heading")).to_have_class("hydrated")
        expect(heading(page)).to_be_hidden()
        chunk.release()
        expect(heading(page)).to_be_visible()
        expect(indicator(page.locator("#page"))).to_be_visible()
        assert page.evaluate("window.bare") == []


@pytest.mark.browser
@pytest.mark.parametrize("answer", ["503", "none"])
def test_projects_says_why_the_first_project_list_could_not_be_read_without_the_indicator(
    monkeypatch, pds, answer: str
) -> None:
    """AC-3: a failed or unanswered first read of the project list ends the indicator with today's notice."""
    with opened(monkeypatch, pds) as (page, base):
        held = Held()

        def first(route: Any) -> None:
            if answer == "503" and not held.open:
                held.open = True
                route.fulfill(status=503, json={"detail": "the machine is busy"})
            else:
                held(route)

        page.route(LISTING, first)
        page.goto(f"{base}/projects#token=t")
        notice = page.locator("#page p-inline-notification[heading='Projects could not be read']")
        expect(notice).to_contain_text("the machine is busy" if answer == "503" else SLOW, timeout=10_000)
        expect(page.get_by_role("button", name="Reload")).to_be_visible()
        expect(page.locator("#page p-spinner")).to_have_count(0)


@pytest.mark.browser
def test_with_no_project_decisions_reads_its_fixed_scopes_and_maintenance_says_none_is_registered(
    monkeypatch, pds
) -> None:
    """AC-4, AC-6: Decisions' Global and OwlBear rows each show the indicator while read; Maintenance has no row."""
    with opened(monkeypatch, pds) as (page, base):
        held = Held()
        page.route("**/api/next/owlbear/decisions?*", held)
        page.goto(f"{base}/decisions#token=t")
        rows = page.locator("#scopes .scope")
        expect(rows.locator("h3")).to_have_text(["Global", "OwlBear"])
        for key in ("global", "owlbear"):
            row = page.locator(f'#scopes .scope[data-key="{key}"]')
            expect(row).to_have_attribute("aria-busy", "true")
            expect(indicator(row)).to_have_count(1)
        expect(page.locator("#page p-spinner")).to_have_count(2)  # the page's own is gone
        page.goto(f"{base}/maintenance#token=t")
        expect(page.locator("#projects")).to_contain_text("No project is registered yet.")
        expect(page.locator("#page p-spinner")).to_have_count(0)


# Per page: where it opens for one registered project, the reads its first render waits for (each held, then let on
# one at a time in the order they go out), and what it renders once they ended. A Change's deep link waits for its
# detail too.
OWN_READS = {
    "changes": ("/", r"/api/next/(changes|project)$", 2, "#changes li.card"),
    "change": ("/?project={id}&change=shop-1", r"/api/next/(changes|project|changes/shop-1)$", 3, "#detail .status"),
    "backlog": ("/backlog", r"/api/next/backlog$", 1, "#page #status"),
    "memory": ("/memory", r"/api/next/memory(\?where=global)?$", 2, "#memory-settings"),
    "decisions": ("/decisions?project={id}", r"/api/next/decisions(/recovery|\?.*)$", 2, "#page #error"),
    "improvement": ("/improvement", r"/api/next/improvement(/looks)?$", 2, "#spotter"),
    "settings": ("/config?project={id}#folder-title", r"/api/next/config$", 1, "#groups"),
    "maintenance": ("/maintenance?project={id}", r"/api/next/maintenance(/subagents)?$", 2, "#actions"),
    "update": ("/updates/owlbear", r"/api/next/update$", 1, "#owlbear"),
}


@pytest.mark.browser
@pytest.mark.parametrize("name", OWN_READS)
def test_the_indicator_stays_alone_in_the_page_until_its_own_reads_end(
    tmp_path: Path, monkeypatch, pds, name: str
) -> None:
    """AC-1, AC-3: with the project list read, #page shows only the indicator while the page's own reads are held, a
    poll's or a history step's render included, until the last of them ends; then the content shows, without it.
    Changes' New Change stays off meanwhile, as #page cannot show its chooser yet."""
    shop = registry.register(clone(tmp_path / "shop"))
    path, reads, count, content = OWN_READS[name]
    with opened(monkeypatch, pds) as (page, base):
        held = Held()
        page.route(re.compile(reads), held)
        page.add_init_script("sessionStorage.setItem('token', 't')")  # the address's own #section stays
        page.goto(f"{base}{path.format(id=shop.id)}")
        for left in range(count, 0, -1):
            until(page, lambda: held.routes)
            page.evaluate("document.dispatchEvent(new Event('owlbear-polled'))")  # the machine's poll renders again
            page.evaluate("dispatchEvent(new PopStateEvent('popstate'))")  # so does Changes' history step
            alone(page)
            expect(page.locator(content)).to_have_count(0)
            if name in ("changes", "change"):
                expect(page.get_by_role("button", name="New Change")).to_be_disabled()
            if left > 1:
                held.release_one()
        held.release()
        expect(page.locator(content).first).to_be_attached()
        expect(page.locator("#page p-spinner")).to_have_count(0)
        if name in ("changes", "change"):
            expect(page.get_by_role("button", name="New Change")).to_be_enabled()
        if name == "settings":  # the row its address names takes the focus on that render
            expect(page.locator("#folder-title")).to_be_focused()
        if name == "changes":  # its poll, held, brings no indicator back
            held.open = False
            until(page, lambda: held.routes)
            expect(page.locator(content)).to_have_count(1)
            expect(page.locator("#page p-spinner")).to_have_count(0)
            held.release()


@pytest.mark.browser
def test_maintenance_shows_its_actions_without_waiting_for_the_held_sections(tmp_path: Path, monkeypatch, pds) -> None:
    """AC-3: a project's Maintenance renders its actions and ends the indicator once the overview read is applied,
    while the project's held test review and then the machine's held sessions are still on their way."""
    shop = registry.register(clone(tmp_path / "shop"))
    with opened(monkeypatch, pds) as (page, base):
        tests, sessions = Held(), Held()
        page.route("**/api/next/maintenance/test-review", tests)
        page.route("**/api/next/maintenance/sessions", sessions)
        # no poll of the machine redraws the page meanwhile: only the overview read's own render may end it
        page.add_init_script("addEventListener('owlbear-polled', (e) => e.stopImmediatePropagation(), true)")
        page.goto(f"{base}/maintenance?project={shop.id}#token=t")
        until(page, lambda: tests.routes)  # asked once the overview read is applied
        # well before the held read's own timeout would end the wait
        expect(page.locator("#actions li.action").first).to_be_attached(timeout=10_000)
        expect(page.locator("#page p-spinner")).to_have_count(0)
        expect(page.locator("#tests")).to_contain_text("Reading the project's tests…")
        assert tests.routes
        tests.release()
        until(page, lambda: sessions.routes)
        expect(page.locator("#tests")).not_to_contain_text("Reading the project's tests…", timeout=10_000)
        expect(page.locator("#actions li.action").first).to_be_attached()
        expect(page.locator("#page p-spinner")).to_have_count(0)
        assert sessions.routes
        sessions.release()


def spent_in_clone() -> None:
    spent = {"credits": 1.0, "models": {"m1": {"credits": 1.0, "input": 10, "output": 1}}}
    shop = {"project": "shop", "name": "shop", "clone": "c-shop", "change": "c1", "agent": "builder"}
    owlbear = {"project": "owlbear", "name": "owlbear", "clone": "c-owl", "change": "c2", "agent": "reviewer"}
    now = datetime.now(UTC) - timedelta(hours=1)
    spend_ledger.append([*run("a", now, spent, shop), *run("b", now, spent, owlbear)])


def listing_clone(route: Any) -> None:
    """The bar serves the clone c-shop, so Metrics keeps ?project= and takes the clone's project from its first read."""
    answer = route.fetch()
    shop = {"id": "c-shop", "name": "shop", "path": "/clones/shop", "state": "loaded"}
    route.fulfill(response=answer, json=answer.json() | {"projects": [shop]})


@pytest.mark.browser
def test_metrics_keeps_the_indicator_through_the_read_of_the_clones_project(monkeypatch, pds) -> None:
    """AC-1, AC-3, AC-2: the first answer only names the bar's clone's project; the indicator stays alone until the
    totals of that project's read render, with no 'Reading the spend…'."""
    spent_in_clone()
    with opened(monkeypatch, pds) as (page, base):
        page.route("**/api/next/projects", listing_clone)
        held = Held()
        page.route(re.compile(r"/api/next/metrics\?.*project=shop"), held)
        page.goto(f"{base}/metrics?project=c-shop#token=t")
        until(page, lambda: held.routes)
        alone(page)
        expect(page.get_by_text("Reading the spend")).to_have_count(0)
        held.release()
        expect(page.locator("#total-credits")).to_contain_text("1.00 credits")
        expect(page.locator("#page p-spinner")).to_have_count(0)


@pytest.mark.browser
def test_metrics_whose_first_read_fails_shows_its_error_and_filters_without_the_indicator(monkeypatch, pds) -> None:
    """AC-3: a failed first read renders today's error with the filters, and no indicator."""
    with opened(monkeypatch, pds) as (page, base):
        page.route("**/api/next/metrics?*", lambda route: route.fulfill(status=503, json={"detail": "ledger busy"}))
        page.goto(f"{base}/metrics#token=t")
        expect(page.locator("#error")).to_have_attribute("description", re.compile("ledger busy"))
        expect(page.locator("#filters")).to_be_visible()
        expect(page.locator("#page p-spinner")).to_have_count(0)
        expect(page.get_by_text("Reading the spend")).to_have_count(0)
