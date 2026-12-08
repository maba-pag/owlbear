"""The Brief panel's amendments and the owner's amendment question in a real browser (TD-185, design §8 item 13)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from owlbear_delivery_next.change_contracts import models as m
from owlbear_delivery_next.change_contracts.amend_tools import Affected, CandidateItem, CandidateResult, VerdictResult
from owlbear_delivery_next.change_contracts.amendment_records import AmendedItem
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, ObjectionItem
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy
from owlbear_delivery_next.change_flow import amending, loop
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.state_store.store import Lock, Store

from .test_approval_view import Host, opened, served
from .test_approval_view import big as big_enough
from .test_approval_view import replied as posted

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = datetime(2026, 11, 4, 9, tzinfo=UTC)
SLUG = "greet"
DECLINED = "Newlines must stay trimmed too"


def approved() -> m.Change:
    """Brief v3 approved and building: AC-1 generated, AC-2 the owner's."""
    brief = m.Brief(
        version=3, approved_version=3, challenged=3, approved_at=NOW, title="Greet", outcome="greet(name) greets",
        scope=["packages/app"], specified=["AC-2"],
        criteria=[m.Criterion(id="AC-1", text="greet() trims the name"), m.Criterion(id="AC-2", text="Says Hallo")],
    )  # fmt: skip
    plan = m.Plan(tasks=[m.Task(id="t1", title="one", scope=["a.txt"])])
    c = m.Change(slug=SLUG, brief=brief, plan=plan, step=m.Step(kind=m.StepKind.BUILD, task="t1"))
    brief.approved = [brief.model_copy(deep=True)]
    return c


def proposed(c: m.Change, key: str, text: str, reason: str, **said: Any) -> None:
    """A worker's amendment of criterion *key* to *text*, prepared and judged in one clean round."""
    amending.start(c, "worker", reason=reason, now=NOW)
    amending.prepared(c, CandidateResult(items=[CandidateItem(field="criterion", key=key, text=text, why=reason)]),
                      RoundPolicy(), NOW)  # fmt: skip
    amending.judged(c, VerdictResult(**{"verdict": "equivalent", "reasons": "AC-3 covers it"} | said), "ch", NOW)


def answered(c: m.Change, option: str, text: str = "") -> None:
    q = loop.open_question(c)
    assert q is not None
    assert amending.answered(c, AnswerItem(question=q.id, option=option, text=text, at=NOW), NOW, [])


def applied_and_declined() -> m.Change:
    """A1 applied alone as v4; A2, a weaker one, declined with his reason."""
    c = approved()
    proposed(c, "AC-1", "greet() trims spaces", "AC-1 is over-specific", qualifies=True)
    proposed(c, "AC-1", "greet() trims spaces and tabs", "tabs are spaces too", verdict="weaker",
             reasons="drops the trim of newlines")  # fmt: skip
    answered(c, "within", DECLINED)
    return c


def tightening_asked() -> m.Change:
    """A3, a tightening of the owner's AC-2, waits on his question."""
    c = applied_and_declined()
    proposed(c, "AC-2", "Says Hallo in bold", "the design asks for bold",
             tightening="AC-2 now also checks the weight: one more visual state, about 2 credits")  # fmt: skip
    return c


@pytest.fixture
def page_url(tmp_path) -> Iterator[tuple[Store, str]]:
    store = Store(tmp_path)
    store.write(Lock(SLUG), approved())
    with served(api.create_app(store, "tok", Host())) as base:
        yield store, base


@pytest.mark.browser
def test_the_brief_panel_lists_each_amendment_and_takes_an_objection_to_an_applied_one(page_url, pds) -> None:
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    store, base = page_url
    with opened(base, SLUG, pds, details=True) as page:
        part = page.locator(".brief section").filter(has=page.get_by_role("heading", name="Amendments", exact=True))
        expect(part).to_contain_text("Current version v3; reference version v3, from which the challenger judges")
        expect(part).to_contain_text("None.")  # none yet: the part says so instead of an empty list

        c = applied_and_declined()
        c.amendments[1].unreviewed = True  # its final wording was revised after its last round
        c.amendments[0].items += [
            AmendedItem(field="check", key="check-1", old="it greets", new="it greets twice", steps=["open /"],
                        covers=["AC-1"], visual=True),
            AmendedItem(field="visual", key="home", old="shows Hallo", new="shows Hello",
                        actions=[{"do": "click", "target": "Greet"}]),
        ]  # fmt: skip
        store.write(Lock(SLUG), c)
        page.reload()
        expect(part).to_contain_text("Current version v4; reference version v3")
        expect(part).to_contain_text("Earlier versions, kept unchanged: v3")
        first = part.locator(".amendment", has_text="A1, proposed at the build step")
        for said in ["criterion AC-1", "greet() trims the name → greet() trims spaces",
                     "AC-1 is over-specific (from a worker)", "session ch: equivalent: AC-3 covers it",
                     "applied, made v4, applied by Delivery alone",
                     "it greets → it greets twice (steps: open /) (covers AC-1) (judged by look)",
                     'shows Hallo → shows Hello (actions: click "Greet")']:  # fmt: skip
            expect(first).to_contain_text(said)
        second = part.locator(".amendment", has_text="A2, proposed at the build step")
        for said in ["greet() trims spaces → greet() trims spaces and tabs",
                     "weaker (on an earlier wording): drops the trim", "declined", "Your reason",
                     DECLINED]:  # fmt: skip
            expect(second).to_contain_text(said)
        expect(second.get_by_role("button", name="Object")).to_have_count(0)  # only an applied one takes it

        obj = first.get_by_role("button", name="Object")
        big_enough(obj)
        obj.click()
        dialog = page.locator("p-modal.ask")
        expect(dialog.get_by_role("heading", name="Object to amendment A1?")).to_be_visible()
        for said in ["Work that depends on it pauses once the running step ends", "revert it as a new brief version",
                     "merged or published work can't be undone", "The amendment stays applied"]:  # fmt: skip
            expect(dialog).to_contain_text(said)
        dialog.get_by_role("button", name="Keep it as it is").click()
        expect(dialog).to_have_count(0)
        expect(obj).to_be_focused()  # focus returns where it came from
        obj.click()
        with posted(page, "/amendments/A1/objection") as reply:
            page.locator("p-modal.ask").get_by_role("button", name="Object", exact=True).click()
        assert reply.value.status == 200
        with store.db.read() as db:
            assert '"amendment":"A1"' in db.execute("SELECT item FROM inbox").fetchone()[0].replace(" ", "")


def test_folding_an_objection_names_affected_evidence_before_the_owner_chooses(tmp_path) -> None:
    store = Store(tmp_path)
    c = approved()
    c.checks = [
        m.PersonCheck(id="criterion", criteria=["AC-1"]),
        m.PersonCheck(id="named", criteria=["AC-2"]),
        m.PersonCheck(id="unrelated", answer=m.Answer(at=NOW, passed=True)),
        m.PersonCheck(id="answered"),
    ]
    proposed(
        c, "AC-1", "greet() trims spaces", "AC-1 is over-specific", qualifies=True,
        affected=[Affected(item="check:named", reason="it also reads the greeting")],
    )  # fmt: skip
    c.reviews = [
        m.Review(task="t1", commit="before", tree="before-tree", inputs=m.Inputs(), verdict="pass", brief=3),
        m.Review(task="t1", commit="after", tree="after-tree", inputs=m.Inputs(), verdict="pass", brief=4),
        m.Review(commit="final", tree="final-tree", inputs=m.Inputs(), verdict="pass", brief=4),
    ]
    later = NOW.replace(hour=10)
    c.checks[-1].answer = m.Answer(at=later, passed=True)
    store.write(Lock(SLUG), c)
    store.put_inbox(SLUG, ObjectionItem(amendment="A1", at=later))
    with store.lock(SLUG) as lock:
        c, step = store.fold(lock, SLUG, later)

    assert step is None
    q = loop.open_question(c)
    assert q is not None
    assert "reviews: task t1 (brief v4, after), final review (brief v4, final)" in q.text
    assert "checks: answered, criterion, named;" in q.text
    assert "brief v3, before" not in q.text
    assert "unrelated" not in q.text


@pytest.mark.browser
def test_an_amendment_applied_in_an_unreviewed_wording_is_an_open_item_with_the_details_off(page_url, pds) -> None:
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    store, base = page_url
    c = applied_and_declined()
    for a in c.amendments:
        a.unreviewed = True  # A1 applied, A2 declined
    store.write(Lock(SLUG), c)
    with opened(base, SLUG, pds, details=False) as page:
        items = page.locator("#detail .actions")
        expect(items).to_contain_text(
            "Amendment A1 was applied in a wording no challenger reviewed: turn on Show details to read it, and object "
            "if you disagree"
        )
        expect(items).not_to_contain_text("A2")  # a declined one changed nothing
        expect(page.locator(".brief .amendment")).to_have_count(0)
        page.locator("#details-switch").click()
        expect(page.locator(".brief .amendment", has_text="A1,").get_by_role("button", name="Object")).to_be_visible()


@pytest.mark.browser
def test_the_question_on_a_tightening_says_what_it_sets_off_and_its_one_primary_action_is_answer(page_url, pds) -> None:
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    store, base = page_url
    store.write(Lock(SLUG), tightening_asked())
    with opened(base, SLUG, pds, details=True) as page:
        first = page.locator(".brief .amendment", has_text="A1, proposed at the build step")
        expect(first).to_contain_text("Object: not now, an amendment runs now; object after it ends.")
        expect(page.locator(".brief .amendment", has_text="A3, proposed")).to_contain_text("in progress")

        form = page.locator("section.act", has_text="Change the approved brief as amendment A3 proposes?")
        for said in [
            "criterion AC-2: 'Says Hallo' -> 'Says Hallo in bold'",
            "the design asks for bold",
            "Tightening, its scope and cost: AC-2 now also checks the weight: one more visual state",
        ]:
            expect(form).to_contain_text(said)
        details = form.locator("details", has_text="Brief v4, amendment A3, from a worker.")
        details.locator("summary").click()
        for said in ["Challenger: equivalent - AC-3 covers it", "Redone after it: the final review."]:
            expect(details).to_contain_text(said)
        labels = form.locator("p-radio-group-option")
        expect(labels).to_have_count(4)
        assert [labels.nth(i).locator("strong").text_content() for i in range(4)] == [
            "Yes: apply it",
            "No: work on within the approved brief",
            "Reshape the brief",
            "Stop the Change",
        ]
        expect(labels.nth(1)).to_contain_text("your reason goes to the work")
        actions = form.locator("p-button")
        expect(actions).to_have_count(1)  # one primary action, and it is never Stop
        expect(actions).to_have_text("Answer")
        go = form.get_by_role("button", name="Answer")
        big_enough(go)

        form.get_by_role("radio", name="Yes: apply it").check()
        go.click()
        dialog = page.locator("p-modal.ask")
        expect(dialog.get_by_role("heading", name="Yes: apply it?")).to_be_visible()
        for said in ["applies as a new brief version, as approved by you; earlier versions stay unchanged",
                     "Evidence it touches no longer counts", "the final review and the checks it affects run again",
                     "This uses AI credits", "You can object to it later on the Brief panel"]:  # fmt: skip
            expect(dialog).to_contain_text(said)
        dialog.get_by_role("button", name="Back to the options").click()
        expect(dialog).to_have_count(0)
        expect(go).to_be_focused()
        go.click()
        with posted(page, "/answers") as reply:
            page.locator("p-modal.ask").get_by_role("button", name="Yes: apply it").click()
        assert reply.value.status == 200


@pytest.mark.browser
def test_the_headers_abandon_asks_as_the_questions_stop_does_and_says_a_running_step_finishes_first(
    page_url, pds
) -> None:
    from playwright.sync_api import expect  # noqa: PLC0415 - the optional browser runtime

    store, base = page_url
    c = tightening_asked()
    c.names.pr = 7  # open and unmerged
    store.write(Lock(SLUG), c)
    with opened(base, SLUG, pds) as page:

        def confirmation() -> tuple[str, list[str], list[list[str]]]:
            """The open confirmation's title, buttons and labelled parts, then declined."""
            dialog = pds.modal(page)
            title = dialog.get_by_role("heading").text_content()
            buttons = dialog.locator("[slot=footer] p-button").all_text_contents()
            parts = dialog.locator(".parts > div").evaluate_all(
                "ds => ds.map((d) => [...d.querySelectorAll('p-text')].map((t) => t.textContent))"
            )
            dialog.get_by_role("button", name="Keep the Change", exact=True).click()
            expect(page.get_by_role("dialog")).to_have_count(0)
            return title, buttons, parts

        form = page.locator("section.act", has_text="Change the approved brief as amendment A3 proposes?")
        form.get_by_role("radio", name="Stop the Change").check()
        form.get_by_role("button", name="Answer").click()
        asked = confirmation()
        page.locator("#detail .detail-head").get_by_role("button", name="Abandon", exact=True).click()
        headed = confirmation()
    assert asked[:2] == headed[:2] == ("Abandon this Change?", ["Abandon", "Keep the Change"])
    (now, then, after, instead), (now2, then2, after2, instead2) = asked[2], headed[2]
    assert "pull request #7" in then[1]
    assert (then, after) == (then2, after2)
    assert now2 == [now[0], f"{now[1]} A running step finishes first; the Change is abandoned after it."]
    assert instead == ["If you don't", "The question stays open and the Change waits for your answer."]
    assert instead2 == ["If you don't", "The Change stays as it is."]
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone() == (0,)
