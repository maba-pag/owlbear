"""The Change page's default view in a real browser, on c1's history: what always shows, and what the details add."""

from __future__ import annotations

import contextlib
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_contracts.brief_review import Answer
from owlbear_delivery_next.change_contracts.models import BriefRecipe, PersonCheck, Step, StepKind
from owlbear_delivery_next.change_contracts.round_records import Verdict
from owlbear_delivery_next.change_contracts.visual_records import ShapingCapture, VisualResult
from owlbear_delivery_next.change_flow import brief_snapshot, loop, shaping_capture, worktree
from owlbear_delivery_next.project_host import brief_timer
from owlbear_delivery_next.state_store.store import Lock
from owlbear_delivery_next.workflow_steps import handover

from .test_approval_view import big, served
from .test_machine_pages import page_at

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Store

SLUG = "c1-fixture"
UNREVIEWED = "Brief v4 changed since the last read. Route must read the changes before you can approve it."


def capture_ended(c: Change) -> None:
    c.shaped = ShapingCapture(
        key=shaping_capture.key(c.brief),
        result=VisualResult(head="", tree="", findings=["the fixture has no preview"], at=datetime.now(UTC)),
    )


@contextlib.contextmanager
def opened(c1: tuple[Store, Any], pds: Any, edit: Callable[[Change], None] | None = None) -> Iterator[Any]:
    """The Changes page on c1, changed by *edit* first, in a real browser: only the test host and the PDS CDN answer."""
    store, app = c1
    c = store.read(SLUG)
    if edit:
        edit(c)
    capture_ended(c)
    store.write(Lock(SLUG), c)
    with served(app) as base, page_at(base, pds, (1280, 900)) as page:
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("sessionStorage.setItem('token', 'tok');")
        page.goto(f"{base}/?change={SLUG}")
        yield page
        assert errors == []


def revising(c: Change) -> None:
    """c1 back at brief v3, which the shaper revises for F5, which the owner kept, and F6, round 2's new finding."""
    lp = c.brief_read
    c.brief.version, c.brief.challenged, c.brief.requested = 3, None, None
    for f in lp.findings:
        f.state = {"F5": "open", "F6": "open"}.get(f.id, f.state)


@pytest.mark.browser
def test_details_off_then_on(c1, pds) -> None:
    def handed_on(c: Change) -> None:
        finding = c.brief_read.findings[-1]
        finding.kind, finding.state = "commitment", "handed_on"
        finding.problem = "The brief uses two names for the same timing chart."
        checked = c.brief_read.findings[3]
        checked.earlier_answer = Answer(finding=checked.id, disposition="no_change", reason="The chart is usable.")
        checked.answer = Answer(
            finding=checked.id, disposition="revised", reason="The revised check uses the keyboard."
        )
        checked.judgement = "The revised check covers the missing step."

    with opened(c1, pds, handed_on) as page:
        detail = page.locator("#detail")
        expect(detail.locator(".status")).to_contain_text("brief v4")
        expect(detail).to_contain_text(UNREVIEWED)
        expect(detail.locator(".brief").first).to_contain_text("The owner rarely opens Metrics")
        versions = detail.locator(".version-list > li")
        expect(versions).to_have_count(4)
        expect(versions.nth(0)).to_contain_text("v1 not challenged")
        for n, challenge in (
            (1, "Brief challenge, round 1: read brief v2"),
            (2, "Brief challenge, round 2: read brief v3"),
        ):
            state = "findings" if n == 1 else "clean"
            expect(versions.nth(n)).to_contain_text(f"v{n + 1} {state}")
            expect(versions.nth(n).locator(f".dot.{state}")).to_have_count(1)
            expect(versions.nth(n).locator("ul")).to_have_text(challenge)
        expect(versions.nth(3)).to_contain_text("v4 not challenged, current")
        expect(versions.nth(3).locator(".dot.unreviewed")).to_have_count(1)
        expect(detail.locator(".legend li")).to_have_text(
            ["challenge running", "waits for you", "findings", "clean", "not challenged"]
        )
        approve = versions.nth(3).get_by_role("button", name="Approve v4")
        expect(approve).to_be_disabled()
        expect(detail.get_by_role("button", name=re.compile(r"^Approve v[1-3]$"))).to_have_count(0)  # past versions
        for hidden in ("Brief challenge findings", "Decisions this work follows", "Recent activity"):
            expect(detail.get_by_role("heading", name=hidden)).to_have_count(0)
        expect(detail.get_by_text("route, F6:", exact=False)).to_have_count(0)
        expect(detail.get_by_text("Goes to planning", exact=True)).to_have_count(0)
        expect(detail.locator(".actions")).to_have_count(0)  # v4 is named once, in its brief panel

        pds.settled(page)
        switch = detail.locator("#details-switch")
        big(switch)
        big(approve)
        switch.click()
        expect(detail.locator("summary", has_text="Decisions this work follows")).to_have_count(0)
        expect(detail.get_by_role("heading", name="Recent activity")).to_be_visible()
        expect(detail.get_by_text("Brief challenge findings", exact=True)).to_be_visible()
        expect(detail).to_contain_text("route, F6:")
        expect(detail.get_by_text("Goes to planning", exact=True)).to_be_visible()
        expect(detail.get_by_role("button", name="Revise the brief in a new chat")).to_be_visible()
        expect(detail).to_contain_text("Shaper's answer: Both decisions govern how a brief is shaped")
        expect(detail).to_contain_text("Shaper's answer: The revised check uses the keyboard.")
        expect(detail).to_contain_text("Route's judgement: The revised check covers the missing step.")
        expect(versions).to_have_count(4)  # what shows without the details stays

        switch.focus()
        page.keyboard.press("Space")  # the switch works from the keyboard
        expect(detail.get_by_text("Brief challenge findings", exact=True)).to_have_count(0)
        expect(detail.get_by_text("route, F6:", exact=False)).to_have_count(0)
        expect(detail.get_by_text("Goes to planning", exact=True)).to_have_count(0)


@pytest.mark.browser
def test_the_shaper_revises_line_names_the_findings(c1, pds) -> None:
    with opened(c1, pds, revising) as page:
        items = page.locator("#detail .actions")
        expect(items).to_contain_text("Brief v3 has findings to settle. Continue in the shaping chat.")
        revise = page.get_by_role("button", name="Revise the brief in a new chat")
        expect(revise).to_have_count(1)  # offered once, on its line
        expect(items.get_by_role("button", name="Revise the brief in a new chat")).to_be_visible()
        expect(page.get_by_role("button", name="Approve v3")).to_be_disabled()
        pds.settled(page)
        big(revise)


@pytest.mark.browser
def test_a_version_that_waits_for_you_is_red_and_approve_is_off(c1, pds) -> None:
    def disputed(c: Change) -> None:
        revising(c)
        for f in c.brief_read.findings:
            f.state = {"F5": "settled", "F6": "escalated"}.get(f.id, f.state)

            f.owner = f.state == "escalated"

    with opened(c1, pds, disputed) as page:
        current = page.locator("#detail .version-list > li").nth(2)
        expect(current).to_contain_text("v3 waits for you, current")
        expect(current.locator(".dot.waits")).to_have_count(1)
        expect(current.get_by_role("button", name="Approve v3")).to_be_disabled()
        expect(page.locator(".actions")).to_contain_text(
            "Your choice is needed for F6. The shaper will ask you in the shaping chat."
        )


@pytest.mark.browser
def test_a_version_saved_after_its_loop_ended_says_when_its_challenge_starts_and_approve_starts_it(c1, pds) -> None:
    """#986: c1's loop ended on v4; the shaper saves v5 as a chat does, sending back what it read. The page says when
    Delivery starts v5's challenge, and Approve starts it now, approving v5 once the round raises nothing."""
    store, app = c1
    with store.lock(SLUG) as lock:
        c = store.read(SLUG)
        c.brief_read.snapshot = brief_snapshot.snapshot(c)
        c.brief_read.verdicts.append(Verdict(round=3, version=4))
        c.brief.challenged = 4
        c.brief.recipe = BriefRecipe(
            command="npm run dev -- --port {port}", directory=".", ready_url="http://127.0.0.1:{port}/"
        )
        store.write(lock, c)
    headers = {"authorization": "Bearer tok", chat_contract.HEADER: str(chat_contract.CHAT)}
    http = TestClient(app, base_url="http://127.0.0.1", headers=headers)
    said = http.get(f"/api/next/chat/brief/{SLUG}").json()
    fields = ("title", "outcome", "scope", "non_goals", "decisions", "criteria", "specified", "person_checks")
    body = {k: said[k] for k in fields} | {"change": "c1"}
    response = http.post("/api/next/briefs", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["version"] == 5
    with store.lock(SLUG) as lock:  # the host's next pass, which the save woke
        c = store.read(SLUG)
        capture_ended(c)
        store.write(lock, brief_timer.passed(store, lock, c, datetime.now(UTC), paused=False))
    at = f"{store.read(SLUG).outcome.wake_at.astimezone():%H:%M}"
    with opened(c1, pds) as page:
        row = page.locator(f"#changes .card:has(a[data-key='{SLUG}'])")
        expect(row).to_contain_text(f"brief v5's challenge starts by itself at {at}")
        expect(row.locator("p.next")).to_have_count(0)  # not "Continue in the shaping chat": Delivery acts next
        detail = page.locator("#detail")
        expect(detail).to_contain_text(
            f"Delivery will start the read of brief v5 at {at}, unless the shaper starts it first; "
            "Approve starts it now and approves the version if the read finds nothing."
        )
        approve = detail.get_by_role("button", name="Approve v5")
        expect(approve).to_be_enabled()
        pds.settled(page)
        big(approve)
        approve.click()
        expect(pds.modal(page)).to_contain_text("Approve brief v5 once its read is clean?")
        expect(pds.modal(page)).to_contain_text("Nothing is approved yet")
        expect(pds.modal(page)).to_contain_text(
            "If it finds something, v5 stays unapproved and this page says what is next."
        )
        pds.settled(page)
        for key in ["Shift+Tab"] * 3 + ["Tab"] * 3:  # the dialog keeps focus at both ends
            page.keyboard.press(key)
            assert page.evaluate(pds.INSIDE), key
        page.keyboard.press("Escape")
        page.wait_for_function("() => document.activeElement?.textContent?.trim() === 'Approve v5'")
        assert store.read(SLUG).brief.approve_if_clean is None  # declined: nothing asked
        approve.click()
        pds.answer(page, "Read and approve")
        current = detail.locator(".version-list > li").nth(4)
        expect(current).to_contain_text("v5 challenge running, current")
        expect(current.locator(".dot.running")).to_have_count(1)
        expect(page.get_by_text(
            "Delivery is reading brief v5."
        )).to_be_visible()  # fmt: skip
    c = store.read(SLUG)
    assert (c.brief.approve_if_clean, c.step.mode, c.brief.requested) == (5, "challenge", 5)


@pytest.mark.browser
@pytest.mark.parametrize("pause", [False, True])
def test_a_not_served_check_shows_its_steps_expectation_worktree_and_commit_and_no_preview(
    c1, pds, change_repo: Path, pause
) -> None:
    root, head = change_repo, worktree.head(change_repo)
    steps = ["Run `shop greet Ada` in a terminal", "Read what it prints"]
    terminal = PersonCheck(id="terminal", steps=steps, expect="It prints Hello, Ada!", served=False)

    def handed(c: Change) -> None:
        c.checks, c.step, c.names.worktree = [terminal], Step(kind=StepKind.CHECK, task="terminal"), str(root)
        c.outcome = loop.apply(c, handover.pending(c, terminal, root), datetime.now(UTC)).outcome
        c.intent.paused_at = datetime.now(UTC) if pause else None  # his result form stays open while paused

    with opened(c1, pds, handed) as page:
        detail = page.locator("#detail")
        expect(detail.locator(".status")).to_contain_text(f"worktree {root} · commit {head}")
        expect(detail.locator(".status")).to_contain_text("paused by you" if pause else "What to do: Report result.")
        if not pause:  # its tag says it waits for him
            expect(detail.locator(".status")).not_to_contain_text("waiting for you")
        for said in [*terminal.steps, f"Expected: {terminal.expect}"]:
            expect(detail.get_by_text(said, exact=True)).to_be_visible()
        expect(detail.get_by_role("link", name="Open the preview")).to_have_count(0)
