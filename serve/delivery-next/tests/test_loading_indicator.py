"""The pages' one loading indicator: in #page below the headline until the page first renders, and per scope under
All projects until that scope's read ends."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import expect

from owlbear_delivery_next.machine_host import project
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.project_host.pages import PAGES

from .test_machine_pages import page_at, serve, until

if TYPE_CHECKING:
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


def indicator(scope: Locator) -> Locator:
    """The loading indicator in *scope*, found by its accessible name."""
    return scope.get_by_role("alert", name="Loading", exact=True)


def heading(page: Page) -> Locator:
    return page.locator("main > header h1")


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
