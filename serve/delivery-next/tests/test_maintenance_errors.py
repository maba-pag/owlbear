"""Maintenance refusals and failed reads in real Chromium with synthetic API responses."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect
from tests.maintenance_page import opened

pytestmark = pytest.mark.browser


@pytest.fixture
def maintenance(tmp_path, pds):
    state = {"curation": 200, "post": 409, "detail": "refused by host", "reads": 0}
    with opened(tmp_path, pds, startup=10) as (page, base):

        def curation(route):
            if route.request.method == "POST":
                code = state["post"]
                route.fulfill(status=code, json={"detail": state["detail"]} if code != 200 else {})
                return
            state["reads"] += 1
            if state.get("hold_next"):
                state["hold_next"], state["held"] = False, route
                page.evaluate("window.maintenanceReadHeld = true")
                return
            code = state["curation"]
            data = {
                "available": True,
                "folders": [
                    {
                        "folder": name,
                        "state": "never",
                        "entries": [],
                        "unset": [],
                        "summary": f"Read generation {state['reads']}",
                    }
                    for name in ("shop", "other")
                ],
            }
            route.fulfill(status=code, json=data if code == 200 else {"detail": "curation read failed"})

        page.route("**/api/next/curation", curation)
        yield page, base, state


def start(page, pds, folder="shop"):
    page.get_by_role("button", name=f"Curate {folder} now", exact=True).click()
    dialog = pds.modal(page)
    expect(dialog).to_contain_text("against the project's source")
    expect(dialog).to_contain_text("approved ones included")
    expect(dialog).to_contain_text("promotes, prunes or makes global alone")
    expect(dialog).to_contain_text("a project on this machine")
    expect(dialog).to_contain_text("up to 20 stored entries")
    with page.expect_response(
        lambda r: r.request.method == "GET" and r.url.endswith("/api/next/curation"),
    ) as refreshed:
        dialog.get_by_role("button", name="Curate now", exact=True).click()
    return refreshed.value.json()["folders"][0]["summary"]


def refresh(page):
    with page.expect_response(
        lambda r: r.request.method == "GET" and r.url.endswith("/api/next/curation"),
    ) as refreshed:
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    return refreshed.value


def test_post_refusals_survive_the_action_refresh_and_later_reads(maintenance, pds):
    page, base, state = maintenance
    state.update(post=409, detail="a curation is already running")
    page.goto(f"{base}/maintenance#token=tok")
    marker = start(page, pds)
    expect(page.locator("#curation")).to_contain_text(marker)
    notice = page.locator("#curation-refused")
    expect(notice).to_contain_text("A curation is already running")
    marker = refresh(page).json()["folders"][0]["summary"]
    expect(page.locator("#curation")).to_contain_text(marker)
    expect(notice).to_be_visible()
    notice.get_by_role("button", name="Dismiss", exact=True).click()
    expect(notice).to_have_count(0)


@pytest.mark.parametrize("status", [500, 404])
def test_failed_reads_retain_last_good_data_and_offer_a_working_retry(maintenance, status):
    page, base, state = maintenance
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.get_by_role("button", name="Curate shop now", exact=True)).to_be_visible()
    state["curation"] = status
    refresh(page)
    notice = page.locator("#curation-error")
    expect(notice).to_contain_text("read failed")
    expect(notice).to_contain_text("last")
    expect(page.get_by_role("button", name="Curate shop now", exact=True)).to_be_visible()
    state["curation"] = 200
    page.locator("#curation-retry").click()
    expect(notice).to_have_count(0)


def test_a_first_curation_server_failure_is_visible_not_capability_absence(maintenance):
    page, base, state = maintenance
    state["curation"] = 500
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.locator("#curation-title")).to_be_visible()
    expect(page.locator("#curation-error")).to_contain_text("read failed")


def test_a_clone_without_the_curation_route_does_not_offer_the_capability(maintenance):
    page, base, state = maintenance
    state["curation"] = 404
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.get_by_role("heading", name="Memory curation", exact=True)).to_be_visible()
    expect(page.locator("#curation-title")).to_have_count(0)
    expect(page.locator("#curation-error")).to_have_count(0)


def test_an_unrelated_success_does_not_acknowledge_another_folders_refusal(maintenance, pds):
    page, base, state = maintenance
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.locator("#curation")).to_contain_text(start(page, pds))
    expect(page.locator("#curation-refused")).to_be_visible()
    state["post"] = 200
    expect(page.locator("#curation")).to_contain_text(start(page, pds, folder="other"))
    expect(page.locator("#curation-refused")).to_contain_text("Refused by host")


def test_a_relevant_success_acknowledges_its_own_refusal(maintenance, pds):
    page, base, state = maintenance
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.locator("#curation")).to_contain_text(start(page, pds))
    expect(page.locator("#curation-refused")).to_be_visible()
    state["post"] = 200
    expect(page.locator("#curation")).to_contain_text(start(page, pds))
    expect(page.locator("#curation-refused")).to_have_count(0)


def test_an_older_failed_refresh_cannot_replace_a_newer_success(maintenance):
    page, base, state = maintenance
    page.goto(f"{base}/maintenance#token=tok")
    expect(page.get_by_role("button", name="Curate shop now", exact=True)).to_be_visible()
    before = state["reads"]
    state["hold_next"] = True
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("window.maintenanceReadHeld === true")
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    marker = f"Read generation {before + 2}"
    expect(page.locator("#curation")).to_contain_text(marker)
    state["held"].fulfill(status=500, json={"detail": "superseded read failed"})
    page.wait_for_load_state("networkidle")
    expect(page.locator("#curation")).to_contain_text(marker)
    expect(page.locator("#curation-error")).to_have_count(0)
