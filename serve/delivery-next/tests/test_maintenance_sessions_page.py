"""The held maintenance session is released only after the owner confirms a reboot, by its captured identity."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect
from tests.maintenance_page import opened

from owlbear_delivery_next.local_system.maintenance import Maintenance
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.local_system.slots import Slots
from owlbear_delivery_next.runtimes.session_result import Run

if TYPE_CHECKING:
    from pathlib import Path

HELD = {
    "sessions": [
        {
            "id": "s-1",
            "project": "p",
            "kind": "pack",
            "started_at": "2026-10-25T00:00:00+00:00",
            "workspace": "/w/s-1",
            "reason": "no Run returned",
            "state": "held",
            "recoverable": True,
        },
    ],
}


EMPTY = {"sessions": []}


@pytest.mark.browser
@pytest.mark.parametrize("still_held", [True, False], ids=["row-kept", "row-dropped"])
def test_a_held_session_is_released_only_after_a_confirmed_reboot_by_its_captured_id(
    tmp_path: Path, pds, *, still_held: bool
) -> None:
    with opened(tmp_path, pds) as (page, base):
        posted: list[tuple[str, str | None]] = []

        def sessions(route) -> None:
            if route.request.method == "POST":
                posted.append((route.request.url, route.request.post_data))
                route.fulfill(status=409, json={"detail": "this maintenance session is no longer held"})
                return
            route.fulfill(json=HELD if still_held or not posted else EMPTY)

        page.route("**/maintenance/sessions**", sessions)
        page.goto(f"{base}/maintenance#token=tok")
        expect(page.locator("#sessions > li")).to_have_count(1)
        release = page.get_by_role("button", name="Release this session")
        expect(release).to_be_disabled()
        page.get_by_label("The computer has rebooted since this session failed").check()
        expect(release).to_be_enabled()
        release.click()
        page.get_by_role("button", name="Release", exact=True).click()
        expect(page.get_by_text("no longer held")).to_be_visible()
        assert len(posted) == 1
        url, body = posted[0]
        assert url.endswith("/maintenance/sessions/s-1/recover")
        assert body is not None
        assert '"rebooted":true' in body.replace(" ", "")


@pytest.mark.browser
def test_a_held_session_shows_its_whole_reason(tmp_path: Path, pds, whole_error) -> None:
    slots = Slots(lambda: 1)
    slots.open()
    ledger = Maintenance(slots)
    lease = ledger.begin("p", "pack", "pack", str(tmp_path))
    reason = f"the end of the pack session was not confirmed: {whole_error}"
    ledger.finished(lease, Run("s", "error", termination=Termination(confirmed=False, problems=(reason,))))
    assert ledger.read()["sessions"][0]["state"] == "held"

    with opened(tmp_path, pds) as (page, base):
        page.route("**/maintenance/sessions**", lambda route: route.fulfill(json=ledger.read()))
        page.goto(f"{base}/maintenance#token=tok")
        shown = page.locator("#sessions > li p-text", has_text="The end of the pack session")
        shown.wait_for()
        assert shown.evaluate("e => e.textContent") == f"T{reason[1:]}."
