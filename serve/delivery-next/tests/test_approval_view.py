"""The brief approval view in a real browser (TD-122, TD-179): the agreement open, technical details collapsed."""

from __future__ import annotations

import contextlib
import json
import re
import socket
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from owlbear_decisions import new_id
from owlbear_delivery_next.change_contracts import models as m
from owlbear_delivery_next.change_contracts.brief_review import Answer, BriefFinding, BriefRead, Snapshot
from owlbear_delivery_next.change_contracts.inbox import AnswerItem
from owlbear_delivery_next.change_contracts.round_records import RoundFinding, RoundLoop, RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.tool_use import ToolUse
from owlbear_delivery_next.change_contracts.visual_records import OwnerCriterion, ShapingCapture, VisualResult
from owlbear_delivery_next.change_flow import budgets, plan_rounds, shaping_capture
from owlbear_delivery_next.change_flow.loop import StepResult, apply
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.github.account import AccountMissing
from owlbear_delivery_next.github.provider import FailureCode, ProviderError
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.project_host import api, brief_view, runner_end
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.state_store import decision_store, machine_settings, spend_ledger, work_block
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import check, decision_publication, engine, unset_settings

from .test_delivery_target_page import in_dom_order
from .test_host import inventory_stopped
from .test_machine_pages import page_at

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

NOW = datetime(2026, 10, 16, 2, tzinfo=UTC)
MINE, LEFT_TO_SHAPER = "Turns the hero 180 degrees in under 300 ms", "A second press returns the hero"
OUTCOME, JUDGE = "Visitors flip the hero image with one button.", "Judge the screens when Delivery asks."


class Host:
    maintenance = None
    failed = ""
    wake = type("W", (), {"set": staticmethod(lambda: None)})()
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106

    def __init__(self, store: Store | None = None) -> None:
        self.store = store

    def activity(self, slug: str) -> Activity:  # as the real host: the activity holds the Change's events
        return Activity(host_up=True, events=tuple(self.store.events(slug)) if self.store else ())


def change() -> m.Change:
    decisions = [
        m.BriefDecision(
            id=new_id(), question="Where does the button sit?", answer="Top right of the hero", origin="decided"
        ),
        m.BriefDecision(id=new_id(), question="Animation length", answer="250 ms ease-out", origin="autonomous"),
        m.BriefDecision(
            id=new_id(), question="Hero motion", answer="Never autoplay", origin="decided", scope="project"
        ),
        m.BriefDecision(id=new_id(), question="Button label", answer="Flip", origin="approved"),
    ]
    brief = m.Brief(
        version=2, challenged=2, title="Flip the hero", outcome=OUTCOME, scope=["src/hero", "tests/hero"],
        criteria=[m.Criterion(id="AC-1", text=MINE), m.Criterion(id="AC-2", text=LEFT_TO_SHAPER)],
        visual=[m.VisualState(name="flipped", path="/", expect="The hero faces left")], ui=True,
        decisions=decisions, non_goals=["Saving the direction"], specified=["AC-1", "screen:flipped", "check:feel"],
    )  # fmt: skip
    checks = [m.PersonCheck(id="feel", steps=["Flip five times"], expect="No stutter")]
    shaped = ShapingCapture(
        key=shaping_capture.key(brief),
        result=VisualResult(head="", tree="", findings=["the fixture has no preview"], at=NOW),
    )
    settled = [  # his own pick, and a choice he left to the shaper
        BriefFinding(
            id=f"F{n}",
            reader="need",
            place=place,
            problem=f"{place} is open.",
            ordinary_case="A visitor flips it.",
            raised=1,
            state="settled",
            owner=True,
            owner_answer=d.answer,
            answer=Answer(finding=f"F{n}", disposition="revised", reason=f"Set {place}.", owner_choice=d.question),
        )
        for n, place, d in ((2, "AC-1", decisions[0]), (3, "AC-2", decisions[1]))
    ]
    read = BriefRead(
        policy=RoundPolicy(),
        snapshot=Snapshot(version=2, items={}),
        verdicts=[Verdict(round=1, version=2)],
        findings=settled,
    )
    return m.Change(
        slug="flip",
        handle="c1",
        brief=brief,
        checks=checks,
        shaped=shaped,
        step=m.Step(kind=m.StepKind.SHAPE),
        brief_read=read,
    )


@contextlib.contextmanager
def served(app: FastAPI, *, keep_alive: int = 60) -> Iterator[str]:
    """The caller's project app on a free local port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        # longer than the pages' polls: route.fetch() reuses a pooled socket, which uvicorn's 5 s default closes
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_keep_alive=keep_alive))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the owned page server stopped before startup"
                time.sleep(0.05)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "the owned page server did not stop"


@pytest.fixture
def page_url(tmp_path) -> Iterator[tuple[Store, str]]:
    store = Store(tmp_path)
    store.write(Lock("flip"), change())
    with served(api.create_app(store, "tok", Host(store))) as base:
        yield store, base


@contextlib.contextmanager
def opened(base: str, slug: str, pds: Any, *, details: bool = False) -> Iterator[Any]:
    """The Changes page on *slug* in a real browser, its details shown or not: only the test host and the PDS CDN
    answer."""
    with page_at(base, pds, details=details) as page:
        page.add_init_script("sessionStorage.setItem('token', 'tok');")
        page.goto(f"{base}/?change={slug}")
        yield page


def big(control: Any) -> None:
    """WCAG 2.5.8: *control*, laid out, takes at least 24 by 24 CSS pixels."""
    box = control.bounding_box()
    assert box is not None
    assert (box["width"] >= 24, box["height"] >= 24) == (True, True), box


STAGES = ["Shape", "Plan", "Build", "Final review", "Publish", "Visual check", "Your checks", "Merge"]


def agreed(brief: Any, accepts: str = "Approving accepts these choices.") -> None:
    """With no fold opened: the outcome first, then the owner's decisions, the shaper's choices that the approval
    accepts, what is out, his own checks and the screens he judges; nothing the shaper wrote is shown as his."""
    expect(brief.locator(":scope > *").first).to_have_text(OUTCOME)
    yours = brief.locator(":scope > section", has_text="Your decisions (3)")
    expect(yours.locator(".said li")).to_have_text([
        "Where does the button sit? Top right of the hero (you decided)",
        "Hero motion Never autoplay (you decided; lasting: applies to later Changes too)",  # C-14
        "Button label Flip (accepted as proposed)",
    ])  # fmt: skip
    shaper = brief.locator(":scope > section", has_text="Shaper's choices (1)")
    expect(shaper).to_contain_text(f"{accepts}Animation length")
    expect(shaper.locator(".said li")).to_have_text(["Animation length 250 ms ease-out"])  # not among his
    out = brief.locator(":scope > section", has_text="Out of scope (1)").locator("li")
    checks = brief.locator(":scope > section", has_text="Checks you do yourself (1)").locator("li")
    expect(out).to_have_text(["Saving the direction"])
    expect(checks).to_have_text(["Flip five times. Expected: No stutter"])
    for shown in (yours.locator(".said li").first, shaper.locator(".said li"), out, checks):
        expect(shown).to_be_visible()
    expect(brief.get_by_text(JUDGE, exact=True)).to_be_visible()
    expect(brief).not_to_contain_text("specified")  # neither the heading nor a mark, folded or not
    expect(brief.locator("section", has_text="Decisions this work follows")).to_have_count(0)


@pytest.mark.browser
def test_the_agreement_keeps_details_collapsed_and_the_approved_brief_lists_the_owners_additions(page_url, pds) -> None:
    store, base = page_url
    with opened(base, "flip", pds, details=True) as page:
        expect(page.locator("ol.stepper > li > span > span:first-child")).to_have_text(STAGES)
        current = page.locator("ol.stepper > li[aria-current]")
        expect(current).to_have_count(1)
        expect(current).to_have_attribute("aria-current", "step")
        expect(current).to_contain_text("Shape")
        expect(page.locator("ol.stepper .loops")).to_have_count(0)  # no stage looped yet
        brief = page.locator(".brief").first
        agreed(brief)
        found = page.locator("xpath=./p-heading", has_text="Brief challenge findings")
        read = page.locator("section").filter(has=found)
        expect(read.get_by_text("Settled", exact=True)).to_have_count(2)
        owners = read.get_by_text(re.compile(r"^Owner's choice: "))
        expect(owners).to_have_text(["Owner's choice: Top right of the hero"])  # F3's was left to the shaper
        details = brief.locator(":scope > details")
        technical = details.locator("summary")
        expect(technical).to_contain_text("Technical details")
        expect(technical).to_contain_text("2 criteria \u00b7 1 screen \u00b7 1 check for you")
        expect(page.get_by_text(LEFT_TO_SHAPER, exact=False)).to_be_hidden()  # collapsed until opened
        technical.click()
        expect(details.locator(":scope > :not(summary)")).to_have_text([
            "Acceptance criteria", f"AC-1: {MINE}AC-2: {LEFT_TO_SHAPER}",
            "Screens the visual check captures", "flipped (/): The hero faces left",
            "Checks you do yourself", "feel: Flip five times. Expected: No stutter",
            "This Change has a user interface: the visual check captures its screens.", "Scope: src/hero, tests/hero",
        ])  # fmt: skip
        page.get_by_role("button", name="Approve v2").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        said = pds.modal(page)
        expect(said).to_contain_text("including its technical details (2 criteria \u00b7 1 screen \u00b7 1 check")
        expect(said).to_contain_text("Do your check once the pull request's checks pass")
        page.get_by_role("button", name="Keep it waiting").click()
        expect(dialog).to_be_hidden()
        assert store.read("flip").brief.approved_version is None  # declining approves nothing

        store.write(Lock("flip"), change().model_copy(update={"checks": []}))  # screens, no checks of his own
        page.reload()
        expect(brief.get_by_text(JUDGE, exact=True)).to_be_visible()
        expect(brief.locator("p-heading", has_text="Checks you do yourself")).to_have_count(0)

        built = change().model_copy(update={"step": m.Step(kind=m.StepKind.BUILD)})
        built.brief = built.brief.model_copy(update={"approved_version": 2, "approved_at": NOW})
        added = OwnerCriterion(id="O-1", text="The caption stays readable", round=1, brief_version=2, at=NOW)
        built.owner_criteria = [added]
        built.budgets.loops["scope:src/a"] = 2  # two task reviews sent the build back: its third round
        store.write(Lock("flip"), built)
        page.reload()
        since = page.locator(".brief section", has_text="Changes since you approved")
        expect(since).to_contain_text("You added in visual round 1")
        expect(since).to_contain_text("The caption stays readable")
        agreed(page.locator(".brief").first, "Your approval accepted these choices.")
        expect(current).to_contain_text("Build")
        expect(current.locator(".loops [aria-hidden=true]")).to_have_text("\u00d73")
        expect(current.locator(".loops .sr")).to_have_text("3 rounds")
        expect(page.locator("ol.stepper .loops")).to_have_count(1)


@pytest.mark.parametrize("case", ["no-shared-data", "save-in-progress"])
def test_an_unavailable_read_back_list_is_said(c1, c1_shared, monkeypatch, case: str) -> None:
    """The detail does not load decisions; the read-backs read explains why it cannot load them."""
    _, app = c1 if case == "no-shared-data" else c1_shared
    reason = None
    if case == "save-in-progress":
        reason = "a decision save is in progress; try again in a moment"

        def saving(*_args: object) -> None:  # raises before reading its arguments: c1's store serves as it is
            raise decision_store.DecisionsUnavailable(reason)

        monkeypatch.setattr(brief_view.decision_store, "load", saving)
    client = TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer tok"})
    detail = client.get("/api/next/changes/c1-fixture")
    assert detail.status_code == 200, detail.text
    brief = detail.json()["brief"]
    assert brief["read_backs_due"] is (case == "save-in-progress")
    assert [v["n"] for v in brief["versions"]["versions"]] == [1, 2, 3, 4]
    decisions = client.get("/api/next/changes/c1-fixture/decisions").json()
    assert (decisions["read_backs"], decisions["unavailable"]) == (None, reason)
    assert decisions["version"] == brief["version"]


@pytest.mark.browser
def test_a_planned_change_folds_its_plan_with_the_current_task_outside(page_url, pds) -> None:
    store, base = page_url
    built = change().model_copy(update={"step": m.Step(kind=m.StepKind.BUILD)})
    built.brief = built.brief.model_copy(update={"approved_version": 2, "approved_at": NOW})
    titles = ["Add the flip button", "Animate the hero", "Keep the caption readable"]
    tasks = [m.Task(id=f"t{n}", title=t, done=n == 1) for n, t in enumerate(titles, 1)]
    part = m.Task(id="t4", title="Label the hero's controls", origin="review", fixes="t2")  # runs before t3
    built.plan = m.Plan(version=2, tasks=[*tasks, part])
    found = RoundFinding(id="F1", text="t2: AC-1: no timing check - fix: measure it", raised=1, state="fixed")
    verdicts = [Verdict(round=1, version=1), Verdict(round=2, version=2)]
    built.loops["plan"] = RoundLoop(subject="plan", policy=RoundPolicy(), round=2, ended="clean", findings=[found],
                                    verdicts=verdicts)  # fmt: skip
    reviewed = RoundFinding(id="F1", text="the button lacks a label - fix: name it", raised=1, state="fixed")
    built.loops["t1"] = RoundLoop(subject="t1", policy=RoundPolicy(), round=1, ended="clean", findings=[reviewed])
    store.write(Lock("flip"), built)
    with opened(base, "flip", pds) as page:
        plan = page.locator("section.info", has=page.get_by_role("heading", name="Plan", exact=True))
        now = plan.locator(":scope > ol.plan > li")
        expect(now).to_have_count(1)  # the task at work, outside the fold
        expect(now).to_contain_text("now")
        expect(now).to_contain_text("Label the hero's controls")  # the repair part the build works on
        fold = plan.locator("details", has_text="Tasks: 1 of 4 done")
        expect(fold.locator("summary")).to_have_text("Tasks: 1 of 4 done")
        expect(page.get_by_text("Keep the caption readable")).to_be_hidden()
        versions = plan.locator(".version-list > li")
        expect(versions).to_have_count(2)
        expect(versions.nth(0)).to_contain_text("v1 findings")
        expect(versions.nth(0)).to_contain_text("Challenge 1")
        expect(versions.nth(1)).to_contain_text("v2 clean, current")
        expect(versions.nth(1).locator(".dot.clean")).to_have_count(1)
        expect(plan.locator(".versions p-button")).to_have_count(0)  # the plan's versions take no action here
        pds.settled(page)
        fold.locator("summary").click()
        expect(page.get_by_text("Keep the caption readable")).to_be_visible()
        expect(plan.get_by_text("Task review")).to_have_count(0)  # its review badges show with the details
        box = fold.locator("summary").bounding_box()
        assert box is not None
        assert (box["width"] >= 24, box["height"] >= 24) == (True, True), box

        page.locator("#details-switch").click()
        first = fold.locator("li", has_text="Add the flip button")
        expect(first).to_contain_text("Task review")
        expect(first).to_contain_text("R1 \u00b7 1 unverified")


@pytest.mark.browser
def test_a_revision_with_a_finding_waits_in_the_shaping_chat(page_url, pds) -> None:
    store, base = page_url
    tail = change().model_copy(update={"slug": "tail"})
    tail.brief.challenged = None
    said = "The empty state has no check, so a list that renders nothing would pass every check we run."
    tail.brief_read.findings.append(
        BriefFinding(
            id="F1",
            place="AC-2",
            problem=said,
            ordinary_case="A visitor opens an empty list.",
            reader="route",
            raised=1,
            state="escalated",
            owner=True,
        )
    )
    store.write(Lock("tail"), tail)
    with opened(base, "tail", pds) as page:
        expect(page.locator(".actions")).to_contain_text("F1")
        expect(page.get_by_role("button", name="Approve v2")).to_be_disabled()
        page.locator("#details-switch").click()
        expect(page.get_by_text("Brief challenge findings", exact=True)).to_be_visible()
        expect(page.locator("#detail")).to_contain_text(said)
    assert store.read("tail").brief.approved_version is None


@pytest.mark.browser
def test_the_changes_tool_calls_show_under_its_spend_most_called_first(page_url, pds) -> None:  # C-28 T8
    store, base = page_url
    stored = ToolUse().plus({"ask_question": {"calls": 99}})  # the page reads the ledger, never the stored tally
    saved = m.Spend().plus({"credits": 2.5}, "saved-session")
    store.write(Lock("used"), change().model_copy(update={"slug": "used", "tool_use": stored, "spend": saved}))
    store.write(Lock("idle"), change().model_copy(update={"slug": "idle"}))
    ran(store, "used", {"ask_question": {"calls": 1}, "submit_result": {"calls": 3, "rejected": 1, "retries": 1}})
    ran(  # stopped: its run never reached the Change's own accounting, only the ledger
        store, "used", {"report_wrong_premise": {"calls": 4, "rejected": 1, "invalid": 1, "lint": 1, "late": 1}},
        {"denied": 2}, ending="interrupted",
    )  # fmt: skip
    ran(store, "idle", {}, {"no_result": 2})
    assert spend_ledger.WRITER.settled(10)
    with opened(base, "used", pds, details=True) as page:  # tool calls show with the details
        expect(page.get_by_text("Spent 2.50 credits", exact=True)).to_be_visible()
        expect(page.get_by_text("Tool calls (8)")).to_be_visible()
        page.get_by_text("Tool calls (8)").click()
        expect(page.get_by_text("report_wrong_premise: 4 calls, 25% succeeded, 25% refused (1 invalid arguments), "
                                "1 lint, 1 late, 0 retries")).to_be_visible()  # fmt: skip
        expect(
            page.get_by_text("submit_result: 3 calls, 67% succeeded, 33% refused (1 not split), 1 retry")
        ).to_be_visible()
        expect(page.get_by_text("ask_question: 1 call, 100% succeeded, 0% refused, 0 retries")).to_be_visible()
        expect(page.get_by_text("Wrong tool choices: 2 denials by the guard")).to_be_visible()
    with opened(base, "idle", pds, details=True) as page:  # no call counted, yet its wrong choices show
        page.get_by_text("Tool calls (0)").click()
        expect(page.get_by_text("Wrong tool choices: 2 turns without a result")).to_be_visible()


def ran(store: Store, slug: str, tools: dict, wrong: dict | None = None, ending: str = "result") -> None:
    """One measured run of *slug* in the test home's spend ledger, as an SDK run's ``metered`` writes it."""
    run = uuid.uuid4().hex
    place = spend_ledger.Where.of(store, change=slug, step="build")  # the place the runner enters
    spend_ledger.started(run, f"s-{run}", agent="builder", job="", model="m1", before={}, place=place)
    spend_ledger.ended(run, f"s-{run}", usage={"credits": 0.1}, ending=ending, place=place, tools=tools,
                       wrong=wrong or {})  # fmt: skip


def sent(store: Store, slug: str) -> str:
    """The one inbox item the page sent; the host stores it before it replies."""
    with store.db.read() as db:
        [(item,)] = db.execute("SELECT item FROM inbox WHERE slug = ?", (slug,)).fetchall()
    return item


def replied(page: Any, path: str) -> Any:
    """Wait, around a click, for the host's reply to the page's POST to *path*. The call can still be pending when the
    click returns, and every call of the page goes through a route handler that runs only while the test waits on
    Playwright: without this wait the call can still be held there when the browser closes."""
    return page.expect_response(lambda r: r.request.method == "POST" and r.url.split("?")[0].endswith(path))


def answer(page: Any, form: Any) -> None:
    """Click Answer and wait for the host's reply."""
    with replied(page, "/answers"):
        form.get_by_role("button", name="Answer").click()


def asking() -> m.Change:
    """A Change waiting on the owner's answer to an ordinary build question."""
    options = [m.Option(id="de", label="German"), m.Option(id="en", label="English")]
    question = m.Question(id="q1", step=m.StepKind.BUILD, text="Which language?", options=options)
    outcome = m.Outcome(exit=m.Exit.ASK, question="q1", reason="Which language?", who="you", at=NOW)
    return m.Change(
        slug="greet", handle="c2", questions=[question], outcome=outcome, step=m.Step(kind=m.StepKind.BUILD)
    )


@pytest.mark.browser
def test_an_answer_being_typed_survives_polls_that_bring_new_activity_and_is_sent(page_url, pds) -> None:
    """TD-264: the answer's draft lives in page state; a poll with new data renders the detail again around it."""
    store, base = page_url
    store.write(Lock("greet"), asking())
    with opened(base, "greet", pds, details=True) as page:
        form = page.locator("section.act", has_text="Question q1")
        expect(form).to_contain_text("Which language?")
        form.get_by_label("English").check()
        words = form.get_by_label("Your answer in words")
        words.fill("the site is read in Canada")
        store.log(Lock("greet"), "greet", {"event": "brief", "version": 9, "at": NOW.isoformat()})
        expect(page.locator(".log")).to_contain_text("Brief v9 saved", timeout=10_000)  # a poll rendered it again
        expect(words).to_have_value("the site is read in Canada")
        expect(form.get_by_label("English")).to_be_checked()
        expect(page.locator("#changes .card.current")).to_contain_text("c2")
        form.get_by_label("It only settles how the work goes on").check()
        answer(page, form)
        expect(page.locator("#detail")).not_to_contain_text("Not done")
    item = sent(store, "greet")
    assert '"option":"en"' in item.replace(" ", "")
    assert '"classed":"event"' in item.replace(" ", "")
    assert "the site is read in Canada" in item


@pytest.mark.browser
def test_a_clarification_is_sent_only_with_the_owners_confirmed_statement(page_url, pds) -> None:
    """TD-461: the owner classes his answer; a clarification carries his intent in two lines, which he confirms."""
    store, base = page_url
    store.write(Lock("greet"), asking())
    with opened(base, "greet", pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        form.get_by_label("English").check()
        form.get_by_label("Your answer in words").fill("english, the readers are in Canada mostly")
        expect(form.get_by_label("This statement is my intent")).to_have_count(0)
        form.get_by_label("It clarifies what the brief means", exact=False).check()
        form.get_by_label("Your intent, as this Change's decision records it", exact=False).fill(
            "The greeting is in English."
        )
        form.get_by_role("button", name="Answer").click()
        expect(page.locator("#error")).to_contain_text("Write your intent in at most two lines and confirm it.")
        with store.db.read() as db:
            assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)  # nothing unconfirmed is sent
        form.get_by_label("This statement is my intent").check()
        answer(page, form)
        expect(page.locator("#detail")).not_to_contain_text("Not done")
    item = sent(store, "greet").replace(" ", "")
    assert '"classed":"clarification"' in item
    assert '"statement":"ThegreetingisinEnglish."' in item


@pytest.mark.browser
def test_a_second_answer_while_one_waits_is_refused_beside_the_form(page_url, pds) -> None:
    """#791: the page keeps the form while an answer waits for the runner; a second one is refused where it was sent."""
    store, base = page_url
    store.write(Lock("greet"), asking())
    store.put_inbox("greet", AnswerItem(at=NOW, question="q1", option="de", classed="event"))
    with opened(base, "greet", pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        form.get_by_label("English").check()
        form.get_by_label("It only settles how the work goes on").check()
        answer(page, form)
        expect(form.locator(".refused")).to_contain_text("question q1 already has an answer waiting to be applied")
    assert '"option":"de"' in sent(store, "greet").replace(" ", "")  # the first answer, alone in the inbox


@pytest.mark.browser
def test_an_answer_the_change_no_longer_waits_on_is_refused_and_the_reason_stays(page_url, pds) -> None:
    """#914: the page still showed the question when the Change moved on; the refusal outlives its form."""
    store, base = page_url
    store.write(Lock("greet"), asking())
    stale: dict[str, str] = {}

    def frozen(route) -> None:  # the detail as the page first read it, whatever the store says now
        if route.request.method != "GET":
            return route.fallback()
        stale.setdefault("body", route.fetch().text())
        return route.fulfill(content_type="application/json", body=stale["body"])

    detail = re.compile(r".*/changes/greet(\?.*)?$")
    reason = "question q1 no longer waits on an answer: its intent changed"
    with opened(base, "greet", pds) as page:
        page.route(detail, frozen)
        form = page.locator("section.act", has_text="Question q1")
        expect(form).to_contain_text("Which language?")
        for _ in range(100):  # the page's next poll freezes the question's detail before the Change moves
            if "body" in stale:
                break
            page.wait_for_timeout(100)
        assert "Which language?" in stale["body"]
        moved = asking().model_copy(update={"step": m.Step(kind=m.StepKind.SHAPE), "outcome": None})
        store.write(Lock("greet"), moved)
        form.get_by_label("English").check()
        form.get_by_label("It only settles how the work goes on").check()
        answer(page, form)
        expect(form.locator(".refused")).to_contain_text(reason)
        page.unroute(detail, frozen)
        expect(form).to_have_count(0, timeout=10_000)
        top = page.locator("#detail .refused")
        expect(top).to_be_visible()
        expect(top).to_contain_text(reason)
        paused = moved.model_copy(update={"intent": m.Intent(paused_at=NOW, pause_reason="lunch")})
        store.write(Lock("greet"), paused)  # a later change of the forms keeps it too
        expect(page.locator("#detail .status p-tag")).to_have_text("Paused", timeout=10_000)
        expect(top).to_contain_text(reason)
        page.locator("#changes a[data-key='flip']").click()
        expect(page.locator("#detail h2")).to_have_text("c1")
        expect(page.locator("#detail .refused")).to_have_count(0)
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)


@pytest.mark.parametrize("left", [["de", "fr"], []])
@pytest.mark.browser
def test_an_option_the_question_no_longer_offers_is_not_sent(page_url, left, pds) -> None:
    """Sol, TD-264: a choice dropped from the question by a later poll leaves the draft too, even with none left."""
    store, base = page_url
    store.write(Lock("greet"), asking())
    with opened(base, "greet", pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        form.get_by_label("English").check()
        changed = asking()
        labels = {"de": "German", "fr": "French"}
        changed.questions[0].options = [m.Option(id=o, label=labels[o]) for o in left]
        store.write(Lock("greet"), changed)
        offered = form.locator('p-radio-group[label="Choose an option"]').get_by_role("radio")
        expect(offered).to_have_count(len(left), timeout=10_000)
        expect(offered.and_(form.get_by_role("radio", checked=True))).to_have_count(0)
        form.get_by_label("It only settles how the work goes on").check()
        answer(page, form)
        expect(page.locator("#detail")).not_to_contain_text("Not done")
    assert '"option":null' in sent(store, "greet").replace(" ", "")


@pytest.mark.browser
def test_a_bare_pick_of_the_workers_own_option_is_sent_as_an_event(page_url, pds) -> None:
    """The option the worker would take itself, picked with no words and no class, leaves the choice to the worker."""
    store, base = page_url
    asked = asking()
    asked.questions[0].options[0] = m.Option(id="autonomous", label="German")
    store.write(Lock("greet"), asked)
    with opened(base, "greet", pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        form.get_by_label("German").check()
        answer(page, form)
    item = sent(store, "greet").replace(" ", "")
    assert '"option":"autonomous"' in item
    assert '"classed":"event"' in item


@pytest.mark.browser
def test_a_card_names_the_files_its_activity_touches_without_their_paths(page_url, pds) -> None:
    """The card is a summary: a tool's path shows as its file's name; the detail keeps the whole path."""
    _, base = page_url

    now = {"now": "", "progress": None, "outcome": None}

    def doing(route) -> None:
        rows = route.fetch().json()
        for row in rows if isinstance(rows, list) else [rows]:
            row.update(now)
        route.fulfill(content_type="application/json", body=json.dumps(rows))

    with opened(base, "flip", pds) as page:
        page.route(re.compile(r".*/changes(/flip)?(\?.*)?$"), doing)
        card = page.locator("#changes .card", has_text="flip")
        for said, shown in (
            ("Build 1/2 · view /Users/me/project/README.md", "view README.md"),
            ("Build · view /Users/Jane Doe/project/README.md 3m ago", "view README.md 3m ago"),
            ("Build · ran pytest src/x/test_y.py 1m ago", "ran pytest test_y.py 1m ago"),
            ("Build · stopped: CI/CD failed · 3/4 left", "CI/CD failed"),
        ):
            now["now"] = said
            page.reload()
            expect(card).to_contain_text(shown)
            expect(card).not_to_contain_text("/Users/")
            expect(card).not_to_contain_text("src/")
        expect(page.locator("#detail")).to_contain_text("CI/CD failed · 3/4 left")
        now["now"] = said = "Build · view /Users/Jane Doe/project/README.md 3m ago"
        page.reload()
        expect(page.locator("#detail")).to_contain_text(said)  # the detail keeps the whole path
        now |= {"now": "Build · submitted its result 1 min ago", "actor": "you"}
        page.reload()
        expect(card.locator("p-tag")).to_have_text("Your turn")
        expect(card).not_to_contain_text("submitted its result")  # its status and next action say it all
        expect(page.locator("#detail")).to_contain_text("submitted its result 1 min ago")


@pytest.mark.browser
def test_a_shaping_rows_next_action_says_whether_the_owner_approves_or_the_shaping_chat_continues(
    page_url, pds
) -> None:
    """The card says the next action and reads by the Change's handle, its title beside it and its slug nowhere;
    choosing another Change and going back keeps the address and the list."""
    store, base = page_url
    waits = m.Outcome(exit=m.Exit.PENDING, waiting=m.Waiting.CHAT, who="you", reason="approve brief v2", at=NOW)
    store.write(Lock("flip"), change().model_copy(update={"outcome": waits}))  # v2 challenged: the owner approves it
    revises = waits.model_copy(update={"reason": "the shaper revises brief v1 for F1"})
    tidy = m.Brief(version=1, title="Tidy the footer")
    store.write(Lock("tidy"), m.Change(slug="tidy", brief=tidy, step=m.Step(kind=m.StepKind.SHAPE), outcome=revises))
    store.write(Lock("greet"), asking())  # no title yet
    with opened(base, "flip", pds) as page:
        flip, tidy = (page.locator(f"#changes .card:has(a[data-key='{k}']) p.next") for k in ("flip", "tidy"))
        expect(flip).to_have_text("Next: Approve brief")
        expect(tidy).to_have_text("Next: Continue in the shaping chat")
        expect(page.locator("#detail h2")).to_have_text("c1")
        needs_you = page.locator("#changes section.group", has_text="Needs you (")  # flip and tidy wait on you too
        expect(needs_you.locator("a[data-key='greet']")).to_have_count(1)
        titled, untitled = (page.locator(f"#changes .card:has(a[data-key='{k}'])") for k in ("flip", "greet"))
        expect(titled.locator("a.open")).to_have_text("c1")
        expect(titled.locator(".name .title")).to_have_text("Flip the hero")  # beside the handle, as plain text
        expect(untitled.locator("a.open")).to_have_text("c2")
        expect(untitled.locator(".name .title")).to_have_count(0)
        for card in (titled, untitled):
            assert not {"flip", "greet"} & set(card.inner_text().split()), card.inner_text()  # no slug as a name
        head = page.locator("#detail .detail-head")
        expect(head.locator("h2")).to_have_text("c1")
        expect(head.locator("p-text")).to_have_text("Flip the hero")
        page.locator("#changes a[data-key='greet']").click()
        expect(page.locator("#detail h2")).to_have_text("c2")
        expect(head.locator("h2")).to_have_text("c2")
        expect(head.locator("p-text")).to_have_count(0)
        assert page.evaluate("location.search") == "?change=greet"
        page.go_back()
        expect(page.locator("#detail h2")).to_have_text("c1")
        page.get_by_role("button", name="All Changes").click()
        expect(page.locator("#board")).not_to_have_class("open")
        assert page.evaluate("location.search") == ""


@pytest.mark.browser
def test_recent_activity_reads_in_words_with_one_line_per_merge_and_repeats_counted(page_url, pds, whole_error) -> None:
    """C4: the display only; the activity file keeps every event as recorded. A force-stop reason shows whole (#951)."""
    store, base = page_url
    stopped = f"runtime stop failed: RuntimeError: {whole_error}"
    merged = "Pull Request successfully merged\n  GitHub recorded /the/full/path"
    events = [
        {"event": "step", "kind": "cleanup", "exit": "done", "at": "2026-10-16T00:59:00+00:00",
         "reason": "workspace kept: large ignored files (/Users/Jane Doe/.owlbear/wt/flip)"},
        {"event": "tool", "tool": "submit_result", "accepted": True, "at": "2026-10-16T01:00:00+00:00"},
        {"event": "tool", "tool": "submit_result", "accepted": True, "at": "2026-10-16T01:01:00+00:00"},
        {"event": "tool", "tool": "submit_result", "accepted": True, "at": "2026-10-16T01:02:00+00:00"},
        {"event": "prepared-end", "check": "feel", "cleanup": "ok", "at": "2026-10-16T01:03:00+00:00"},
        {"event": "merge-request", "pr": 20, "head": "abc", "status": "merged",
         "message": merged, "at": "2026-10-16T01:04:00+00:00"},
        {"event": "merged", "pr": 20, "head": "abc", "sha": "77541c4e9", "method": "squash",
         "at": "2026-10-16T01:04:01+00:00"},
        {"event": "step", "kind": "merge", "exit": "done", "reason": "merged PR #20 as 77541c4 (squash)",
         "at": "2026-10-16T01:04:02+00:00"},
        {"event": "workspace-kept", "path": "/Users/me/.owlbear/wt/flip", "reason": "large ignored files",
         "at": "2026-10-16T01:05:00+00:00"},
        {"event": "lint", "ran": [], "skipped": ["ruff: no configuration for new.py"], "passed": True,
         "at": "2026-10-16T01:05:10+00:00"},
        {"event": "undo", "task": "t1", "attempt": 2, "error": "conflict in '/Users/me/repo/hero.css'",
         "at": "2026-10-16T01:05:20+00:00"},
        {"event": "undo", "task": "t1", "attempt": 2, "at": "2026-10-16T01:05:30+00:00"},
        {"event": "step", "kind": "cleanup", "exit": "pending", "reason": "waiting for checks",
         "at": "2026-10-16T01:06:00+00:00"},
        {"event": "lint", "ran": [{"tool": "ruff", "files": ["a.py"], "state": "passed"},
                                  {"tool": "mypy", "files": ["a.py"], "state": "broken"}],
         "skipped": [], "passed": True, "at": "2026-10-16T01:06:10+00:00"},  # a repeat break no longer blocks
        {"event": "force-stop", "reason": stopped, "runtime_pid": 41, "at": "2026-10-16T01:06:20+00:00"},
    ]  # fmt: skip
    for e in events:
        store.log(Lock("flip"), "flip", e)
    with opened(base, "flip", pds, details=True) as page:  # Recent activity shows with the details
        lines = page.locator("#detail .log li")
        expect(lines).to_have_count(11)
        said = lines.nth(0).locator(":scope > span")
        assert said.text_content() == f"Tried to force the session to stop: {stopped}"
        expect(lines.nth(1)).to_contain_text("Lint incomplete (ruff, mypy could not run)")
        expect(lines.nth(2)).to_contain_text("Clean-up waiting: waiting for checks")
        expect(lines.nth(3)).to_have_text(re.compile(r"Undid task t1, attempt 2$"))  # not counted with the failure
        expect(lines.nth(4)).to_contain_text("Could not undo task t1, attempt 2: conflict in '/Users/me/repo/hero.css'")
        expect(lines.nth(5)).to_contain_text("Lint not run: ruff: no configuration for new.py")
        expect(lines.nth(6)).to_contain_text("Workspace flip kept: large ignored files")
        assert lines.nth(7).locator(":scope > span").text_content() == f"Merged PR #20 as 77541c4 (squash): {merged}"
        expect(lines.nth(8)).to_have_text(re.compile(r"Check feel ended; its cleanup ran$"))
        expect(lines.nth(9)).to_have_text(re.compile(r"Submitted its result\s*\u00d73, 3 times$"))
        kept = r"Clean-up finished: workspace kept: large ignored files \(/Users/Jane Doe/\.owlbear/wt/flip\)$"
        expect(lines.nth(10)).to_have_text(re.compile(kept))  # a recorded reason shows as recorded, spaced path whole
        expect(lines.nth(6)).not_to_contain_text("/Users/")  # the entry's own path is named by its folder
        exact = page.evaluate(
            "(at) => at.map((iso) => new Date(iso).toLocaleString())", [events[1]["at"], events[3]["at"]]
        )
        expect(lines.nth(9).locator("time")).to_have_attribute("title", " to ".join(exact))  # the exact times on hover
    assert [e["event"] for e in store.events("flip")][-len(events) :] == [e["event"] for e in events]


BROKEN = m.Stop(kind=m.ErrorKind.STATE, reason="GitHub refused the push", action="Grant the token push rights",
                resume="GitHub takes the push", at=NOW)  # fmt: skip
AFTER = "Recovery accepted: Delivery reruns the step when it can run. Existing pauses are kept."
WHEN = {
    "stopped": "Delivery runs the build step again on its next pass. While",
    "sign-in": "Delivery runs the build step again on its next pass. While",
    "account": "Delivery runs the build step again on its next pass. While",
    "paused": "once you resume this Change",
    "cleanup-paused": "even while paused",
    "plan-round": "Existing pauses stay in force: while this Change or Delivery is paused, the round waits for Resume.",
}
FINDINGS = "F1: the plan names no test for the parser\nF2: task t2 has no scope"
ROUND = m.Stop(  # the stop plan_round._last records once the last allowed plan challenge round left many findings
    kind=m.ErrorKind.REVIEW,
    reason=f"{plan_rounds.LAST_STOP}.\n\nDetails: {FINDINGS}",
    explanation=f"{plan_rounds.LAST_STOP}.",
    evidence=FINDINGS,
    action=plan_rounds.ANOTHER,
    resume=plan_rounds.ANOTHER_RESUME,
    at=NOW,
)
RERUN = "Pressing \u201cDone: run the step again\u201d clears this stop, and Delivery runs"
SAYS = {  # what pressing the stop's action does, or that it offers no rerun
    "stopped": f"{RERUN} the build step again on its next pass; while Delivery is paused, it waits for Resume.",
    "sign-in": f"{RERUN} the build step again on its next pass; while Delivery is paused, it waits for Resume.",
    "account": f"{RERUN} the build step again on its next pass; while Delivery is paused, it waits for Resume.",
    "paused": f"{RERUN} the build step again on its next pass, once you resume this Change; while Delivery is paused, "
    "it waits for Resume.",
    "cleanup-paused": f"{RERUN} the cleanup again on its next pass, even while this Change or Delivery is paused.",
    "liveness": "No rerun is offered: this stop clears by itself once the host sees none of the processes.",
    "inventory": "No rerun is offered: an unchanged rerun cannot resolve this stop; you can leave the Change paused or "
    "abandon it.",
    "plan-round": f"Pressing \u201c{plan_rounds.ANOTHER}\u201d clears this stop, and Delivery challenges the revised "
    "plan once more on its next pass; while this Change or Delivery is paused, the round waits for Resume.",
}
# What a sign-in or account stop asks first, before its rerun, as the owner reads it
FIRST = {
    "sign-in": "Sign in again in a terminal (`gh auth login`, or `gh auth refresh`)",
    "account": "Sign boecht in to gh in a terminal (`gh auth login --hostname github.com`), or name another account in "
    "the project's GitHub account setting",
}
DIAGNOSED = "the watcher lost a report: disk full"


def stopped(case: str, stop: m.Stop = BROKEN) -> m.Change:
    """The approved Change stopped in its build, its cleanup or its plan challenge, for unset settings or by a CI
    inventory gate; paused by the owner, or held, also paused, by a liveness check that still sees the last step's
    process beside its older stop; or by GitHub refusing Delivery's sign-in, or gh holding no account for the project,
    as the engine stops it.
    """
    if case == "inventory":
        return inventory_stopped(stopped("paused"))
    kind = {"cleanup-paused": m.StepKind.CLEANUP, "plan-round": m.StepKind.PLAN}.get(case, m.StepKind.BUILD)
    if case == "liveness":
        stop = m.Stop(kind=m.ErrorKind.LIVENESS, reason="processes still present: 7", action="End processes 7",
                      resume="The host sees none of them", at=NOW)  # fmt: skip
    if case == "unset":  # as the runner records it
        stop = unset_settings.stop("state:build:settings-unset", NOW).stop
    stop = ROUND if case == "plan-round" else stop
    c = change()
    if case == "sign-in":
        refused = ProviderError(
            FailureCode.AUTHENTICATION_REQUIRED, "read_pr", "HTTP 401: Bad credentials", retry_safe=False
        )
        stop = engine.failed(c.model_copy(update={"step": m.Step(kind=m.StepKind.BUILD)}), refused, NOW).stop
    if case == "account":
        missing = AccountMissing(
            "gh holds no account boecht on github.com, needed to write to github.com/acme/flip (the setting names it); "
            "gh's accounts there: none. Sign it in with: gh auth login --hostname github.com, or name another account "
            "in the project's GitHub account setting"
        )
        stop = engine.failed(c.model_copy(update={"step": m.Step(kind=m.StepKind.BUILD)}), missing, NOW).stop
    brief = c.brief.model_copy(update={"approved_version": 2, "approved_at": NOW})
    c = c.model_copy(update={"brief": brief, "step": m.Step(kind=kind)})
    c = apply(c, StepResult(exit=m.Exit.STOP, reason=stop.reason, stop=stop), NOW)
    if case.endswith("paused") or case == "liveness":
        c = c.model_copy(update={"intent": c.intent.model_copy(update={"paused_at": NOW})})
    if case == "liveness":
        c = c.model_copy(update={"blocked": runner_end.block({7: "python-builder"}, NOW)})
    return c


def evidenced(store: Store, c: m.Change) -> None:
    """Diagnostics beside the stop: a diagnostic of its own and, where the stop holds evidence, one
    repeating it, as the stale decisions refresh's diagnostic repeats its stop's evidence. A stop's step logs its
    whole reason, as the host and the plan challenge log it."""
    evidence = (c.blocked or c.stop).evidence
    said = [("watcher-failed", DIAGNOSED)] + ([("decisions-refresh-failed", evidence)] if evidence else [])
    for event, reason in said:
        store.log(Lock("flip"), "flip", {"event": event, "reason": reason, "at": NOW.isoformat()})
    if not c.blocked:
        step = {"event": "step", "kind": c.step.kind, "exit": "stop", "reason": c.stop.reason, "at": NOW.isoformat()}
        store.log(Lock("flip"), "flip", step)


@contextlib.contextmanager
def launched(base: str, pds: Any, *, details: bool = False) -> Iterator[Any]:
    """The Changes page on the flip Change in Chromium, its details shown or not; a missing browser fails rather than
    skips."""
    with page_at(base, pds, (1280, 900), details=details, required=True) as page:
        page.add_init_script("sessionStorage.setItem('token', 'tok');")
        page.goto(f"{base}/?change=flip")
        yield page


def flat(said: str) -> str:
    return " ".join(said.split())


@pytest.mark.browser
@pytest.mark.parametrize(
    "case",
    [
        "stopped",
        "sign-in",
        "account",
        "paused",
        "cleanup-paused",
        "liveness",
        "unset",
        "inventory",
        "plan-round",
    ],
)
def test_the_owner_reruns_a_stopped_step_after_confirming_what_follows(page_url, pds, case, monkeypatch) -> None:
    """#754: the card and the Stopped notice read what to do, why, what pressing the stop's action does, then its
    evidence, folded once per source; "Done: run the step again" shows unless a liveness check holds the stop, a
    setting is unset (D-01M61SBWK4VE4MNTD35TR0VPS8) or an unchanged rerun cannot help."""
    store, base = page_url
    if case == "unset":
        monkeypatch.setattr(machine_settings, "BASE", None)
        monkeypatch.setattr(config, "BASE", None)
    c = stopped(case)
    store.write(Lock("flip"), c)
    shown = c.blocked or c.stop  # the record the page shows: a blocker that still holds before an older stop
    why = shown.explanation or shown.reason  # one recorded before its explanation was held apart reads whole
    paused = bool(c.intent.paused_at)  # Resume, beside the stop's action, lifts only the pause
    unset = len(work_block.of_store(store).keys)
    says = SAYS | {"unset": "No rerun is offered until then."}  # after the settings to set first
    evidenced(store, c)
    with launched(base, pds, details=True) as page:  # Recent activity shows with the details
        detail, note = page.locator("#detail"), page.locator("p-inline-notification[heading='Stopped']")
        lifts = " Resume lifts only your pause, not this stop." if paused else ""
        first = f"Set the {unset} unset settings on the Settings page, then run the step again"
        action = first if case == "unset" else shown.action  # the settings first, then the stop's own action
        if case in FIRST:  # the sign-in or account the failure names, before its rerun
            action = f"{FIRST[case]}, then run the step again"
        told = [f"What to do: {action}.{lifts}", why if why.endswith(".") else f"{why}.", says[case]]
        expect(note).to_contain_text(told[0])
        said = flat(note.text_content())
        assert -1 < said.find(flat(told[1])) < said.find(told[2]), said  # what to do first, then why, then the choice
        assert said.startswith(told[0]), said
        expect(note).not_to_contain_text("agents.")  # how many settings are unset, never which keys
        assert said.count("Settings page") == (case == "unset"), said  # the settings to set, said once
        card = page.locator("#changes li.card")
        happened, todo, said_why = (card.locator(f"[data-part={p}]") for p in ("happened", "do", "why"))
        expect(happened).to_have_count(1 if paused else 0)  # beyond its tag, only a pause happened
        lifts = " \u00b7 Resume lifts only your pause" if paused else ""
        expect(todo).to_have_text(f"Next: {action}{lifts}")  # its action (unset settings first), Resume apart
        assert in_dom_order(*([happened] if paused else []), todo, said_why, detail.locator(".row.status"), note)
        assert flat(said_why.text_content()) == flat(why)
        expect(card.locator("[data-part=evidence]")).to_have_count(1 if shown.evidence else 0)
        if paused:
            expect(detail.locator(".status p-tag")).to_have_text("Stopped" if c.blocked else "Paused")
            expect(detail.get_by_role("button", name="Resume")).to_be_visible()
        _evidence_folds_once(detail, note, shown, why, expect)
        if not c.blocked:  # the stop's step entry stays, less the reason the notice says
            expect(detail.locator(".log li > span").filter(has_text=re.compile(r" stopped$"))).to_have_count(1)
        if case == "liveness":
            assert "processes still present" not in flat(detail.inner_text())  # the older stop is not the one shown
        named = plan_rounds.ANOTHER if case == "plan-round" else "Done: run the step again"
        again = note.get_by_role("button", name=named)
        if case in {"liveness", "unset", "inventory"}:
            expect(again).to_have_count(0)
            if case == "inventory":
                expect(note.get_by_role("button")).to_have_count(0)
            return
        _confirmed(store, c, case, again, expect)


def _evidence_folds_once(detail: Any, note: Any, shown: m.Stop, why: str, expect: Any) -> None:
    """One closed fold per source, each fact once: the stop's evidence and the diagnostics. A stop
    recorded before its evidence was held apart reads whole, with its diagnostics listed as before. Recent activity
    keeps each diagnostic's entry, less what the page says. A command the stop names to run first reads once,
    as what to do."""

    def fold(summary: str) -> Any:
        return detail.locator("details").filter(has=detail.page.locator("summary", has_text=re.compile(f"^{summary}")))

    stop, diagnostics = note.locator("details"), fold("Diagnostics")
    apart = bool(shown.explanation)
    expect(stop).to_have_count(1 if shown.evidence else 0)
    expect(diagnostics).to_have_count(1 if apart else 0)
    logged = detail.locator(".log li > span").filter(has_text="Watcher failed")
    expect(logged).to_have_text("Watcher failed")
    if not apart:
        expect(detail.locator("ul.diagnostics")).to_contain_text(DIAGNOSED)
        whole = flat(detail.inner_text())
        assert (whole.count(flat(why)), whole.count(DIAGNOSED)) == (1, 1), whole
        return
    for each in (stop, diagnostics):
        if each.count():
            expect(each).not_to_have_attribute("open", "")
    assert flat(detail.inner_text()).count(flat(why)) == 1  # outside any fold, once
    for each in (stop, diagnostics):
        if each.count():
            each.locator("summary").click()
            expect(each).to_have_attribute("open", "")
    whole = flat(detail.inner_text())
    for fact in (shown.evidence, DIAGNOSED, why, *re.findall(r"`([^`]+)`", shown.first)):
        assert not fact or whole.count(flat(fact)) == 1, (fact, whole)
    if shown.evidence:
        expect(stop).to_contain_text(shown.evidence)
        expect(diagnostics.locator("li")).to_have_count(1)  # the diagnostic repeating the stop's evidence shows there
    expect(diagnostics).to_contain_text(DIAGNOSED)


def _confirmed(store: Store, c: m.Change, case: str, again: Any, expect: Any) -> None:
    """The dialog says what pressing the stop's action does and what it doesn't; confirming posts the stop it
    showed."""
    page = again.page
    posts = []
    page.on("request", lambda r: posts.append(r.post_data_json) if r.url.endswith("/recovery") else None)
    expect(again).to_be_visible()
    box = again.bounding_box()
    assert box["width"] >= 24
    assert box["height"] >= 24
    again.click()
    dialog = page.locator("p-modal.ask")
    another = case == "plan-round"
    title = f"{plan_rounds.ANOTHER}?" if another else "Run the stopped step again?"
    expect(dialog.get_by_role("heading", name=title)).to_be_visible()
    now = (
        "The stop clears, and the revised plan is challenged once more."
        if another
        else f"The stop clears: you confirm you did what it asked first ({FIRST[case]})."
        if case in FIRST  # what the stop asks before its rerun, which he has not run yet
        else f"The stop clears: you confirm you did what it asked ({c.stop.action})."
    )
    for said in [
        now,
        WHEN[case],
        "AI credits",
        "You can pause afterwards",
        "once the running step ends",
        "doesn't undo",
        "The Change stays stopped",
    ]:
        expect(dialog).to_contain_text(said)
    expect(dialog).not_to_contain_text("such as a pushed branch")  # nothing the stop's record does not hold
    if not another:
        expect(dialog).to_contain_text("If the cause is still there, the step stops again.")
    dialog.get_by_role("button", name="Keep it stopped").click()
    expect(dialog).to_have_count(0)
    expect(again).to_be_focused()
    assert posts == []
    again.click()
    with replied(page, "/recovery") as reply:
        page.locator("p-modal.ask").get_by_role(
            "button", name=title.removesuffix("?") if another else "Run it again"
        ).click()
    assert (reply.value.status, posts) == (200, [c.stop.model_dump(mode="json", include={"action", "at"})])
    assert '"kind":"recovery"' in sent(store, "flip").replace(" ", "")
    done = "Recovery accepted: one more plan challenge round. Existing pauses are kept." if another else AFTER
    expect(page.get_by_text(done)).to_be_visible()


PUSHED = "git push failed: the remote end hung up unexpectedly"
CLEANUP = "the preparer's cleanup failed: OSError: [Errno 16] Resource busy: '/tmp/flip-db'"


def composed(case: str) -> tuple[m.Change, list[dict[str, Any]], str]:
    """The flip Change stopped where the stop's reason is composed from a text its step logged as its own, the events
    the runner logs for it, and that text: a follow step's Delivery defect, retried until its allowance ran out, each
    try logged with its error; or a build stop whose preparer's cleanup then failed, logged as its own entry."""
    c, at = change(), NOW.isoformat()
    brief = c.brief.model_copy(update={"approved_version": 2, "approved_at": NOW})
    if case == "exhausted":
        c, events = c.model_copy(update={"brief": brief, "step": m.Step(kind=m.StepKind.FOLLOW)}), []
        for _ in range(budgets.DEFECT_LIMIT):
            c = apply(c, StepResult(exit=m.Exit.RETRY, cause="tooling:follow:git", reason=PUSHED), NOW)
            events.append({"event": "step", "kind": "follow", "exit": "retry", "reason": PUSHED, "at": at})
        return c, events, PUSHED
    c = c.model_copy(update={"brief": brief, "step": m.Step(kind=m.StepKind.BUILD)})
    result = engine.blocked("state:build:preview", "the preview could not start", "port 4173 is taken", NOW)
    c = apply(c, check.failed_cleanup(result, CLEANUP), NOW)
    cleanup = {"event": "preparer-cleanup-failed", "at": at, "reason": CLEANUP}
    return c, [{"event": "step", "kind": "build", "exit": "stop", "session": "s1", "at": at}, cleanup], CLEANUP


@pytest.mark.browser
@pytest.mark.parametrize("case", ["exhausted", "cleanup-failed"])
def test_a_composed_stop_shows_what_its_step_logged_once(page_url, pds, case) -> None:
    """The stop notice's evidence shows a text its step logged whole as its own entry; Recent activity keeps that
    entry without it, so the text shows once, inside the fold."""
    store, base = page_url
    c, events, text = composed(case)
    store.write(Lock("flip"), c)
    for event in events:
        store.log(Lock("flip"), "flip", event)
    with launched(base, pds, details=True) as page:
        detail, note = page.locator("#detail"), page.locator("p-inline-notification[heading='Stopped']")
        fold = note.locator("details")
        expect(fold).to_have_count(1)
        entry = "Following the pull request will try again" if case == "exhausted" else "Preparer cleanup failed"
        expect(detail.locator(".log li > span").filter(has_text=entry)).to_have_count(1)  # the entry stays
        assert flat(detail.inner_text()).count(flat(text)) == 0  # neither outside the fold nor in Recent activity
        fold.locator("summary").click()
        expect(fold).to_contain_text(text)
        assert flat(detail.inner_text()).count(flat(text)) == 1


@pytest.mark.browser
def test_a_stop_that_changed_since_the_page_showed_it_is_not_cleared(page_url, pds) -> None:
    store, base = page_url
    store.write(Lock("flip"), stopped("stopped"))
    with launched(base, pds) as page:
        again = page.get_by_role("button", name="Done: run the step again")
        again.click()
        store.write(Lock("flip"), stopped("stopped", BROKEN.model_copy(update={"at": NOW + timedelta(minutes=5)})))
        with replied(page, "/recovery") as reply:
            page.locator("p-modal.ask").get_by_role("button", name="Run it again").click()
        assert reply.value.status == 409
        refused = page.locator(".refused")
        expect(refused).to_contain_text("Not done")
        expect(refused).to_contain_text("The stop changed since the page showed it; reload")
        with store.db.read() as db:
            assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)


@pytest.mark.browser
def test_the_header_offers_abandon_until_the_change_ends_and_sends_it_only_once_confirmed(page_url, pds) -> None:
    """Every unfinished Change outside cleanup, a draft included, offers Abandon beside Pause or Resume; declining or
    dismissing its confirmation sends nothing, confirming sends the abandon intent once. One whose PR merged before its
    abandon took effect reads Done, merged, and offers no Abandon."""
    store, base = page_url  # flip, handle c1: a draft being shaped
    work = m.Change(slug="work", handle="c3", step=m.Step(kind=m.StepKind.BUILD))
    merged = m.Change(
        slug="merged",
        handle="c4",
        step=m.Step(kind=m.StepKind.CLEANUP),
        names=m.Names(pr=13),
        intent=m.Intent(abandoned_at=NOW),
        finished_at=NOW,
    )
    held = {
        case: stopped(case).model_copy(update={"slug": case, "handle": handle})
        for case, handle in (("stopped", "c5"), ("paused", "c6"))
    }
    for c in (asking(), work, merged, *held.values()):
        store.write(Lock(c.slug), c)
    with opened(base, "flip", pds) as page:
        head = page.locator("#detail .detail-head")
        abandon = head.get_by_role("button", name="Abandon", exact=True)
        for slug, handle in (("flip", "c1"), ("greet", "c2"), ("work", "c3"), ("stopped", "c5"), ("paused", "c6")):
            page.goto(f"{base}/?change={slug}")
            expect(head.get_by_role("heading", name=handle, exact=True)).to_be_visible()
            expect(abandon).to_be_visible()
            expect(head.get_by_role("button", name=re.compile(r"^(Pause|Resume)$"))).to_be_visible()

        page.goto(f"{base}/?change=merged")
        expect(head.get_by_role("heading", name="c4", exact=True)).to_be_visible()
        card = page.locator("#changes li.card", has_text="c4")
        expect(card).to_contain_text("merged PR #13")
        expect(card).not_to_contain_text("Abandoned")
        expect(abandon).to_have_count(0)

        page.goto(f"{base}/?change=work")
        expect(head.get_by_role("heading", name="c3", exact=True)).to_be_visible()
        posts = []
        page.on("request", lambda r: posts.append(r) if r.url.split("?")[0].endswith("/work/intent") else None)
        before = store.read("work")
        for decline in ("Keep the Change", "Escape"):
            abandon.click()
            dialog = pds.modal(page)
            expect(dialog.get_by_role("heading", name="Abandon this Change?")).to_be_visible()
            if decline == "Escape":
                page.keyboard.press("Escape")
            else:
                dialog.get_by_role("button", name=decline, exact=True).click()
            expect(page.get_by_role("dialog")).to_have_count(0)
        assert posts == []
        assert store.read("work") == before
        abandon.click()
        with replied(page, "/work/intent") as reply:
            pds.modal(page).get_by_role("button", name="Abandon", exact=True).click()
        assert reply.value.status == 200
        assert [r.post_data_json for r in posts] == [{"intent": "abandon"}]
    with store.lock("work") as lock:
        assert store.fold(lock, "work", NOW)[0].intent.abandoned_at is not None


@pytest.mark.browser
def test_a_refused_approval_shows_its_whole_reason(page_url, pds, monkeypatch, whole_error) -> None:
    def unavailable(*_args, **_kwargs):
        error = decision_store.DecisionsUnavailable(whole_error)
        error.add_note("NOTE-MARK")
        raise error

    monkeypatch.setattr(decision_publication.decision_archive, "lasting", unavailable)
    store, base = page_url
    reason = f"{decision_publication.REFUSED}: DecisionsUnavailable: {whole_error}\nNOTE-MARK"
    with opened(base, "flip", pds) as page:
        page.get_by_role("button", name="Approve v2").click()
        with replied(page, "/approve-brief") as reply:
            pds.modal(page).get_by_role("button", name="Approve and start").click()
        assert (reply.value.status, reply.value.json()["detail"]) == (409, reason)
        refused = page.locator(".refused p-inline-notification")
        expect(refused).to_contain_text(reason)
    assert store.read("flip").brief.approved_version is None
    (event,) = [e for e in store.events("flip") if e.get("event") == "approval-refused"]
    assert event["reason"] == reason
