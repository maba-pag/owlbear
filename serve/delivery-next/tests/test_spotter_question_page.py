"""The Changes page on a question the Spotter stopped a step to ask (#717), driven in a real browser.

Allowing what the Spotter stopped starts a brief amendment (TD-185): the Brief panel lists it as from his Allow it and
the question is not asked again. The page shows an answer the host refused beside the question.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from playwright.sync_api import Error, expect, sync_playwright

from owlbear_delivery_next.change_contracts import models as m
from owlbear_delivery_next.change_contracts.round_records import FINAL, RoundFinding, RoundLoop, RoundPolicy
from owlbear_delivery_next.change_flow import round_flow
from owlbear_delivery_next.change_flow.moves import ask
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.state_store.store import Lock, Store

from .test_approval_view import Host
from .test_delivery_target_page import in_dom_order

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = datetime(2026, 11, 2, 9, 55, tzinfo=UTC)
STOPPED = "The Spotter stopped this step for irreversible harm: it would force-push over main."
SLUG = "steer"


def stopped() -> m.Change:
    """A Change whose plan the Spotter stopped to ask the owner."""
    brief = m.Brief(version=1, approved_version=1, challenged=1, outcome="The shop lists its products")
    brief.approved = [brief.model_copy(deep=True)]
    c = m.Change(slug=SLUG, brief=brief, step=m.Step(kind=m.StepKind.PLAN))
    return with_stored_stop(c, STOPPED, NOW)


def with_stored_stop(c: m.Change, reason: str, at: datetime) -> m.Change:
    kind = c.step.kind
    cause = f"gate:{kind}:spotter-ask"
    q = m.Question(
        id=f"q{len(c.questions) + 1}", step=kind, text=reason, cause=cause,
        headline=(f"The Spotter stopped the {kind} step: allow what it stopped, run the step again with its reason, or "
                  "replan? The step waits on your answer."),
        parts=[m.Part(label="What the Spotter said", text=reason)],
        options=[
            m.Option(id="allow", label="Allow it: the brief is amended first, then the step goes on", short="Allow it",
                     effect="The brief is amended to allow it first, then the step goes on."),
            m.Option(id="again", label="Run it again with the Spotter's reason", next="retry", short="Run it again",
                     effect="The step runs again with the Spotter's reason."),
            m.Option(id="replan", label="Replan with the whole plan in view", next=m.StepKind.PLAN, short="Replan",
                     effect="The planner plans again with the whole plan in view."),
        ],
    )  # fmt: skip
    c.questions.append(q)
    c.outcome = m.Outcome(exit=m.Exit.ASK, cause=cause, reason=reason, who="you", question=q.id, at=at)
    return c


@pytest.fixture
def page_url(tmp_path) -> Iterator[tuple[Store, str]]:
    store = Store(tmp_path)
    store.write(Lock(SLUG), stopped())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(api.create_app(store, "tok", Host(store)), log_level="warning", timeout_keep_alive=60)
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the owned page server stopped before startup"
                time.sleep(0.05)
            yield store, f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "the owned page server did not stop"


@contextlib.contextmanager
def opened(base: str, pds: Any, *, details: bool = False) -> Iterator[Any]:
    """The Changes page on the stopped Change in a real browser, its details shown or not: only the test host and the
    PDS CDN answer."""
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Error as exc:
            pytest.skip(f"no Playwright Chromium: {exc}")
        page = browser.new_page()
        pds.only(page, base)
        page.add_init_script("sessionStorage.setItem('token', 'tok');")
        if details:
            page.add_init_script("localStorage.setItem('owlbear-improvement-detail', 'on');")
        page.goto(f"{base}/?change={SLUG}")
        yield page
        browser.close()


def answer(page: Any, form: Any) -> Any:
    """Click Answer and wait for the host's reply to it."""
    posted = page.expect_response(lambda r: r.request.method == "POST" and r.url.split("?")[0].endswith("/answers"))
    with posted as reply:
        form.get_by_role("button", name="Answer").click()
    return reply.value


@pytest.mark.browser
def test_allowing_what_the_spotter_stopped_starts_an_amendment_instead_of_asking_again(page_url, pds) -> None:
    """The answer reaches the amendment path (design §8 item 7): listed from his Allow it, no question comes back."""
    store, base = page_url
    with opened(base, pds, details=True) as page:  # its amendment shows with the details
        first = page.locator("section.act", has_text="Question q1")
        first.get_by_role("radio", name="Allow it").check()
        assert answer(page, first).status == 200
        store.fold(Lock(SLUG), SLUG, NOW)
        listed = page.locator(".brief .amendment", has_text="A1, proposed at the plan step")
        expect(listed).to_contain_text("the owner allowed it. (from your Allow it)", timeout=10_000)
        expect(listed).to_contain_text("in progress")
        expect(page.locator("section.act", has_text="Question")).to_have_count(0)
    c = store.read(SLUG)
    assert (c.amending.id, c.amendments[0].source, c.questions[0].answer.option) == ("A1", "allow", "allow")


@pytest.mark.browser
def test_an_answer_without_an_option_is_refused_beside_the_question_at_once(page_url, pds) -> None:
    """Answer clicked on the question asked again, its options cleared: refused at once, never queued for the fold."""
    store, base = page_url
    with opened(base, pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        assert answer(page, form).status == 422
        expect(form.locator(".refused")).to_contain_text("choose one of")
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)


@pytest.mark.browser
def test_an_answer_the_fold_did_not_apply_is_shown_with_its_reason_on_the_question(page_url, pds) -> None:
    """#791's activity line, beside the question it was meant for while that question stays open."""
    store, base = page_url
    why = "question q1 is settled only by one of its options, a reconsideration by a note"
    store.log(Lock(SLUG), SLUG, {"event": "answer-not-applied", "at": NOW.isoformat(), "question": "q1", "reason": why})
    with opened(base, pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        expect(form.locator(".refused")).to_contain_text(f"was not applied: {why}")


@pytest.mark.browser
def test_an_answer_the_fold_did_not_apply_is_shown_on_the_final_reviews_question_too(page_url, pds) -> None:
    """The final review's last-round question has its own form; a stale Rebuild the fold refused shows on it too."""
    store, base = page_url
    t1 = m.Task(id="t1", title="one", scope=["x.txt"])
    finding = RoundFinding(id="F1", text="x.txt:1: p - fix: f", raised=1, tasks=["t1"])
    lp = RoundLoop(subject=FINAL, policy=RoundPolicy(max_rounds=1), round=1, found=1, last=True, findings=[finding])
    lp.head = "a" * 40
    c = m.Change(slug=SLUG, plan=m.Plan(tasks=[t1]), step=m.Step(kind=m.StepKind.BUILD, task="t1"), loops={FINAL: lp})
    ask(c, round_flow.question(c, lp, t1), NOW)
    store.write(Lock(SLUG), c)
    why = "question q1: the page showed an earlier attempt or head; reload"
    store.log(Lock(SLUG), SLUG, {"event": "answer-not-applied", "at": NOW.isoformat(), "question": "q1", "reason": why})
    with opened(base, pds) as page:
        form = page.locator("section.act", has_text="Question q1")
        expect(form).to_contain_text("Plan tasks to rebuild")
        expect(form.locator(".refused")).to_contain_text(f"was not applied: {why}")
        _reads_in_order(form, c.questions[0])


def _reads_in_order(form: Any, q: m.Question) -> None:
    """The final review's question: its headline, parts, the task ticks, the options with effects, closed Details if
    any, then Rebuild and Accept."""
    tick = form.locator("p-checkbox[label='t1: one']")
    expect(tick).to_be_visible()
    assert tick.evaluate("e => e.checked") is True  # its open finding ticks it for him
    folded = form.locator("details").filter(has=form.page.get_by_text("Details", exact=True))
    said = [
        form.get_by_text(q.headline),
        *(form.get_by_text(f"{p.label}: {p.text}") for p in q.parts),
        form.get_by_role("heading", name="Plan tasks to rebuild"),
        tick,
        *(form.get_by_text(f"{o.short} — {o.effect}") for o in q.options),
        *([folded] if q.details else []),
        form.locator("p-button", has_text="Rebuild 1 task"),
    ]
    for s in said:
        expect(s).to_be_visible()
    if q.details:
        expect(folded).not_to_have_attribute("open", "")
    assert in_dom_order(*said)
