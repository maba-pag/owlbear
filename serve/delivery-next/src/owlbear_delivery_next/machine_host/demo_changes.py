"""The demo's six example Changes, each under a fixed slug, written through Delivery's own question and stop code.

Only the inputs are made up here: briefs, a challenge finding, a worker's proposal and the error evidence. The
worker questions, their options and the stop report come from ``worker_questions.admitted`` and ``asking.stop``,
as a running Delivery would write them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from owlbear_decisions import new_id
from owlbear_delivery_next.change_contracts import brief_review, pick_tools, tools
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import (
    Brief,
    BriefDecision,
    Change,
    Criterion,
    ErrorKind,
    Exit,
    Names,
    Outcome,
    PersonCheck,
    Plan,
    Step,
    StepKind,
    Task,
    VisualState,
    Waiting,
)
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.visual_records import ShapingCapture, VisualResult
from owlbear_delivery_next.change_flow import asking, brief_rounds, brief_snapshot, loop, shaping_capture
from owlbear_delivery_next.state_store.store import Store
from owlbear_delivery_next.workflow_steps import worker_questions

if TYPE_CHECKING:
    from pathlib import Path

SHOP, DOCS = "example-shop", "example-docs"
CHANGES = (  # (project, slug): the address of each is /?change=<the project's id>/<slug> on every start
    (SHOP, "example-shop-cart-badge"),  # being built
    (SHOP, "example-shop-gift-cards"),  # waiting on a disputed brief finding
    (SHOP, "example-shop-search-filters"),  # waiting on a worker's question
    (DOCS, "example-docs-link-checker"),  # stopped after a failed check
    (DOCS, "example-docs-dark-theme"),  # paused
    (DOCS, "example-docs-install-guide"),  # done
)


def seed(clones: dict[str, Path]) -> None:
    """Write the six Changes into the stores of the registered example projects, named in *clones*."""
    now = datetime.now(UTC)
    made = [_building(now), _disputed(now), _asking(now), _stopped(now), _paused(now), _done(now)]
    for (project, slug), c in zip(CHANGES, made, strict=True):
        store = Store.open(clones[project])
        with store.lock(slug) as lock:
            store.write(lock, c)


def _change(n: int, title: str, outcome: str, criteria: list[str], *, approved: bool = True) -> Change:
    slug = CHANGES[n][1]
    brief = Brief(
        version=1,
        title=title,
        outcome=outcome,
        scope=["src/", "tests/"],
        criteria=[Criterion(id=f"AC-{i}", text=t) for i, t in enumerate(criteria, 1)],
    )
    if approved:
        brief.approved = [brief.model_copy(deep=True)]
        brief.approved_version, brief.challenged = 1, 1
    names = Names(branch=f"owlbear/{slug}", target="main")
    return Change(slug=slug, handle=f"c{n % 3 + 1}", profile_version=1, brief=brief, names=names)


def _plan(*titles: str) -> Plan:
    return Plan(tasks=[Task(id=f"t{i}", title=t, scope=["src/"]) for i, t in enumerate(titles, 1)])


def _building(now: datetime) -> Change:
    c = _change(
        0,
        "A count badge on the cart icon",
        "Shoppers see how many items their cart holds without opening it.",
        ["The cart icon shows the number of items in the cart, and no badge when it is empty."],
    )
    c.brief.approved_at = now - timedelta(hours=3)
    c.plan = _plan("Count the cart's items for the header", "Show the badge on the cart icon")
    c.plan.tasks[0].done = True
    c.step = Step(kind=StepKind.BUILD, task="t2", started_at=now - timedelta(minutes=12))
    return c


def _disputed(now: datetime) -> Change:
    c = _change(
        1,
        "Gift cards at checkout",
        "Shoppers can pay part or all of an order with a gift card code: a valid code lowers the order total by "
        "the card's balance, at most to zero.",
        ["A valid gift card code lowers the order total by its balance, at most to zero."],
        approved=False,
    )
    c.brief.non_goals = ["Selling gift cards in the shop"]
    c.brief.decisions = [
        BriefDecision(
            id=new_id(), question="Where is the code entered?", answer="On the checkout page", origin="decided"
        ),
        BriefDecision(id=new_id(), question="Field label", answer="Gift card code", origin="approved"),
        BriefDecision(
            id=new_id(), question="Remaining balance", answer="Stays on the card for a later order", origin="autonomous"
        ),
    ]
    c.brief.visual = [
        VisualState(name="applied", path="/checkout", expect="The total shows the gift card's amount taken off")
    ]
    c.brief.ui = True
    nothing = VisualResult(head="", tree="", findings=["the demo starts no preview"], at=now - timedelta(days=2))
    c.shaped = ShapingCapture(key=shaping_capture.key(c.brief), result=nothing)  # else approval waits on a capture
    c.checks = [
        PersonCheck(
            id="real-card",
            steps=["Pay a test order with a real gift card code"],
            expect="The order total drops by the card's balance",
        )
    ]
    finding = brief_review.BriefFinding(
        id="F1",
        reader="route",
        place="AC-1",
        problem="An expired or already used code is not covered.",
        ordinary_case="A shopper enters an expired code and sees an untranslated payment provider error.",
        raised=1,
        state="escalated",
        owner=True,
    )
    c.brief.specified = ["AC-1"]
    c.brief_read = brief_review.BriefRead(
        policy=RoundPolicy(),
        findings=[finding],
        snapshot=brief_snapshot.snapshot(c),
        verdicts=[Verdict(round=1, version=1)],
    )
    c.outcome = Outcome(
        exit=Exit.PENDING,
        waiting=Waiting.CHAT,
        who="you",
        reason=brief_rounds.next_reason(c),
        at=now - timedelta(days=1, hours=22, minutes=30),  # the waits began at different times: the list shows each
    )
    return c


def _asking(now: datetime) -> Change:
    c = _change(
        2,
        "Filters on the search results",
        "Shoppers narrow search results by price, size and colour.",
        ["The results page offers price, size and colour filters, and the count updates as each is set."],
    )
    c.brief.approved_at = now - timedelta(days=1)
    c.plan = _plan("Filter the search query", "The filter panel on the results page")
    c.step = Step(kind=StepKind.BUILD, task="t1", started_at=now - timedelta(minutes=25))
    proposed = tools.AskQuestion(
        question="Should the colour filter offer only colours in stock, or every colour the shop has ever sold?",
        why="The brief names the colour filter but not which colours it lists; that changes what shoppers see.",
        options=[
            {"label": "In stock only", "effect": "List only colours with stock today.", "action": "continue"},
            {
                "label": "Every colour",
                "effect": "List every colour, greyed out when none is in stock.",
                "action": "continue",
            },
            {"label": "Pause", "effect": "Pause the Change until the shop decides.", "action": "pause"},
        ],
        recommended=0,
    )
    verdict = pick_tools.QuestionJudgment(
        subject="product",
        plain=True,
        why="Which colours the filter offers changes what the shopper sees.",
        options=[
            {
                "index": i,
                "executable": True,
                "why": "The current step carries it.",
                "check_related": False,
                "recommends": i == 0,
            }
            for i in range(3)
        ],
    )
    return loop.apply(c, worker_questions.admitted(c, proposed, verdict, None), now - timedelta(minutes=8))


EVIDENCE = """The step's checks failed: `npm run test:links` exited 1 after 41.2 s.
docs/install.md:14: https://example.invalid/downloads/latest -> 404 Not Found
docs/install.md:52: https://example.invalid/downloads/checksums.txt -> 404 Not Found
docs/guide/upgrade.md:8: ../install.md#before-you-start -> anchor not found
docs/guide/upgrade.md:61: https://status.example.invalid/ -> timed out after 10 s (3 tries)
docs/reference/cli.md:203: ./flags.md#--dry-run -> anchor not found
5 broken links in 3 of 48 files; 1 211 links checked."""


def _stopped(now: datetime) -> Change:
    c = _change(
        3,
        "Check every link in the docs on each build",
        "A broken link in the docs fails the build instead of reaching readers.",
        ["The docs build fails and names the file and line of each link that does not answer."],
    )
    c.brief.approved_at = now - timedelta(days=2)
    c.plan = _plan("Run the link checker in the docs build")
    c.step = Step(kind=StepKind.BUILD, task="t1", started_at=now - timedelta(hours=2))
    asking.stop_naming(
        c,
        cause_key(ErrorKind.PROJECT_ENV, StepKind.BUILD, "links"),
        asking.TWICE,
        EVIDENCE,
        now - timedelta(minutes=50),
    )
    return c


def _paused(now: datetime) -> Change:
    c = _change(
        4,
        "A dark theme for the docs",
        "Readers can switch the docs to a dark theme that follows their system setting.",
        ["The docs follow the reader's system theme, and a switch in the header overrides it."],
    )
    c.brief.approved_at = now - timedelta(days=3)
    c.plan = _plan("Theme colours for both modes", "The theme switch in the header")
    c.step = Step(kind=StepKind.PLAN)
    c.intent.paused_at = now - timedelta(hours=5)
    return c


def _done(now: datetime) -> Change:
    c = _change(
        5,
        "An install guide for Windows",
        "Windows readers install the tool from the docs without asking for help.",
        ["The install page has a Windows section with each step and its expected output."],
    )
    c.brief.approved_at = now - timedelta(days=6)
    c.plan = _plan("Write the Windows section of the install guide")
    c.plan.tasks[0].done = True
    c.names.pr = 42
    c.step = Step(kind=StepKind.CLEANUP)
    return loop.apply(c, loop.StepResult(exit=Exit.DONE), now - timedelta(days=4))
