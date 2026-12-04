"""A terminal delivery mismatch has a usable owner choice, including while paused."""

import json
import socket
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest
import uvicorn

from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_contracts.models import Brief, Change, Exit, Names, Question, Step, StepKind
from owlbear_delivery_next.change_flow import budgets, loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.state_store.store import Lock, Store

NOW = datetime(2026, 10, 24, tzinfo=UTC)
ERROR = "git push: remote rejected main -> main (pre-receive hook declined)\nremote: size limit exceeded"
WRONG = "wrong model: a turn ran on gpt-6-sol, the step needs gpt-6-luna"
ASKED = "section.panel[data-form*=':question:']"
RELAYED = ["id", "headline", "parts", "options", "details", "cause", "answer_in"]  # the order a chat relays it in
FOLLOWING = (  # each element follows the one before it in the page
    "(els) => els.every((e, i) => !i || Boolean(els[i - 1].compareDocumentPosition(e) "
    "& Node.DOCUMENT_POSITION_FOLLOWING))"
)


@pytest.mark.browser
@pytest.mark.parametrize("paused", [False, True])
def test_the_owner_can_abandon_a_wrong_delivery_without_approving_it(tmp_path, pds, paused):
    from playwright.sync_api import expect, sync_playwright  # noqa: PLC0415 - optional browser runtime

    store = Store(tmp_path)
    c = Change(slug="c1", step=Step(kind=StepKind.MERGE), names=Names(pr=7, branch="owlbear/c1", target="release"))
    if paused:
        c.intent.paused_at = NOW
    c, ready = loop.schedule(c, [], NOW, "misdelivered")
    assert ready is None
    store.write(Lock("c1"), c)
    host = Host(store, tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(api.create_app(store, "tok", host), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                pds.only(page, base)
                _questions_read_in_order(page, base, store, expect, paused=paused)  # it leaves the page on c1
                said = page.get_by_text("Delivery cannot confirm that this Change was delivered", exact=False)
                expect(said.first).to_be_visible()
                page.get_by_role("radio", name="Abandon —").check()
                page.get_by_role("button", name="Answer", exact=True).click()
                modal = pds.modal(page)
                expect(modal).to_contain_text("marked abandoned")
                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/changes/c1/answers"),
                ) as accepted:
                    modal.get_by_role("button", name="Abandon", exact=True).click()
                assert accepted.value.status == 200
                after, _ = store.fold(Lock("c1"), "c1", NOW, "misdelivered")
                assert after.step.kind is StepKind.CLEANUP
                assert after.step.mode == "abandon"
                assert after.finished_at is None
                assert after.stop is None
                assert loop.next_step(after, NOW) is not None
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        assert not thread.is_alive()


def _questions_read_in_order(page, base: str, store: Store, expect, *, paused: bool) -> None:
    """A repeated multiline defect's panel and the wrong delivery's, on the page and in the rows show_status returns."""
    defect = Change(slug="c2", handle="c2", brief=Brief(version=1), step=Step(kind=StepKind.PUBLISH, started_at=NOW))
    for _ in range(budgets.DEFECT_LIMIT):  # before approval a repeated defect asks instead of stopping
        defect = loop.apply(defect, StepResult(exit=Exit.RETRY, cause="tooling:publish:git", reason=ERROR), NOW)
    store.write(Lock("c2"), defect)
    _relayed(base, paused=paused)
    page.goto(f"{base}/?change=c2#token=tok")
    panel = page.locator(ASKED)
    folded = panel.locator("details")
    expect(folded).to_have_count(1)
    expect(folded).not_to_have_attribute("open", "")
    expect(panel).to_contain_text("Whose problem:")
    shown = _reads_in_order(panel, loop.open_question(defect))  # with Details closed
    headline = " ".join(loop.open_question(defect).headline.split())  # the headline only: the card's why, the panel's
    card = page.locator("li.card").filter(has=page.get_by_role("link", name="c2", exact=True))
    said = {p: " ".join(card.locator(f"[data-part={p}]").inner_text().split()) for p in ("happened", "why")}
    assert (said["happened"].endswith("waiting for you"), said["why"]) == (True, headline), said
    status = " ".join(page.locator("#detail .row.status").inner_text().split())
    assert status.endswith("waiting for you What to do: Answer."), status  # the panel below reads its headline
    assert " ".join(page.locator("#detail").inner_text().split()).count(headline) == 1
    assert "size limit exceeded" not in shown  # the multiline error is folded away, its part one line
    folded.locator("summary").click()
    expect(folded.get_by_text("size limit exceeded", exact=False)).to_be_visible()
    assert " ".join(folded.inner_text().split()).count(" ".join(ERROR.split())) == 1
    _wrong_model_reads_in_order(page, base, store, expect)
    page.goto(f"{base}/?change=c1#token=tok")
    asked = page.locator(ASKED)
    expect(asked).to_contain_text("Pause —")
    shown = _reads_in_order(asked, loop.open_question(store.read("c1")))
    assert (shown.count("release"), asked.locator("details").count()) == (1, 0), shown
    abandon = shown.find("Abandon — This Change ends here: the merge that happened is not undone")
    assert -1 < abandon < shown.find("Pause — This Change and its work stay as they are."), shown  # each its own


def _wrong_model_reads_in_order(page, base: str, store: Store, expect) -> None:
    """An unapproved Change's second wrong model in a row: a short fact and both options, its diagnostic folded."""
    c = Change(slug="c3", brief=Brief(version=1), step=Step(kind=StepKind.PUBLISH, started_at=NOW))
    for _ in range(budgets.WRONG_MODEL_LIMIT):
        c = loop.apply(c, StepResult(exit=Exit.RETRY, cause="tooling:publish:wrong-model", reason=WRONG), NOW)
    store.write(Lock("c3"), c)
    page.goto(f"{base}/?change=c3#token=tok")
    panel = page.locator(ASKED)
    folded = panel.locator("details")
    expect(folded).not_to_have_attribute("open", "")
    shown = _reads_in_order(panel, q := loop.open_question(c))
    assert ([o.id for o in q.options], "gpt-6-sol" in shown) == (["done", "pause"], False), shown
    folded.locator("summary").click()
    expect(folded.get_by_text(WRONG, exact=False)).to_be_visible()
    opened = " ".join(folded.inner_text().split())
    assert opened.count(WRONG) == 1
    assert opened.index(WRONG) < opened.index("Cause: tooling:publish:wrong-model"), opened


def _reads_in_order(panel, q: Question) -> str:
    """The panel's visible text, which shows *q*'s headline, each labelled part, then each option with its own
    effect, in that order; its folded Details, if any, after the last option and before the answer controls."""
    for o in q.options:  # an option's text is in the DOM before its radio shows, and inner_text skips it until then
        panel.get_by_role("radio", name=f"{o.short} —").wait_for()
    shown = " ".join(panel.inner_text().split())
    said = [q.headline, *(f"{p.label}: {p.text}" for p in q.parts), *(f"{o.short} — {o.effect}" for o in q.options)]
    at = [shown.find(" ".join(s.split())) for s in said]
    assert -1 not in at, (said, shown)
    assert at == sorted(at), (said, shown)
    if panel.locator("details").count():
        answer = panel.locator("p-textarea[label='Your answer in words']")
        assert in_dom_order(panel.locator("p-radio-group-option").last, panel.locator("details > summary"), answer)
    return shown


def in_dom_order(*found) -> bool:
    """Whether each of the *found* elements follows the one before it in the page."""
    handles = [f.element_handle() for f in found]
    return found[0].page.evaluate(FOLLOWING, handles)


def _relayed(base: str, *, paused: bool) -> None:
    """The rows show_status returns: each question in the order a chat relays it, its diagnostic only in details."""
    headers = {"authorization": "Bearer tok", chat_contract.HEADER: str(chat_contract.CHAT)}
    rows = {r["slug"]: r for r in httpx.get(f"{base}/api/next/changes", headers=headers, timeout=10).json()}
    for slug in ("c1", "c2"):
        q = rows[slug]["question"]
        assert list(q) == RELAYED
        shown = json.dumps({k: v for k, v in q.items() if k != "details"})
        assert [line for line in ERROR.split("\n") if line in shown] == []
        if slug == "c2" or not paused:
            assert rows[slug]["line"].endswith(f"waiting for you: {q['headline']}"), rows[slug]["line"]
    assert rows["c2"]["question"]["details"].count(ERROR) == 1
