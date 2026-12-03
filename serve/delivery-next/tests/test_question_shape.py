"""AC-1 to AC-4: a question about a Change reads as a headline, labelled parts, options with effects, and details."""

import json
import re
from datetime import UTC, datetime

import pytest

from owlbear_delivery_next.change_contracts import pick_tools, tools
from owlbear_delivery_next.change_contracts.inbox import AnswerItem
from owlbear_delivery_next.change_contracts.models import (
    HEADLINE,
    Brief,
    Change,
    Exit,
    Outcome,
    Plan,
    Question,
    Step,
    StepKind,
    Task,
)
from owlbear_delivery_next.change_contracts.round_records import RoundFinding, RoundLoop, RoundPolicy
from owlbear_delivery_next.change_flow import answer_kinds, budgets, loop, moves, round_flow
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.runtimes import session_result
from owlbear_delivery_next.state_store.store import Store
from owlbear_delivery_next.workflow_steps import worker_questions

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
K = StepKind
STOCK = ("In stock only", "Pause")  # the labels of a builder's two options
IN_STOCK = "List only colours with stock today."  # what its first option does


def shaped(q: Question, *facts: str) -> None:
    """The creation rule holds, no part repeats the headline or another part, and each of *facts* is still shown."""
    assert q.unshaped() == []
    stops = re.findall(r"(?<!\be\.g)(?<!\bi\.e)(?<!\bInc)[.?!][\"\u201d\u2019)]*(?=\s|$)", q.headline)  # "e.g." none
    assert len(stops) <= 2, q.headline
    texts = [p.text for p in q.parts]
    assert len(set(texts)) == len(texts)
    assert not [t for t in texts if t in q.headline]
    assert all(o.short and o.effect for o in q.options)
    shown = " ".join([q.headline, *(f"{p.label}: {p.text}" for p in q.parts), q.details,
                      *(f"{o.short}: {o.effect}" for o in q.options)])  # fmt: skip
    missing = [f for f in facts if " ".join(f.split()) not in " ".join(shown.split())]
    assert not missing, (missing, shown)


def building() -> Change:
    plan = Plan(tasks=[Task(id="t1", title="The filter panel", scope=["a"])])
    brief = Brief(version=1, approved_version=1, approved_at=NOW)
    return Change(slug="c1", brief=brief, plan=plan, step=Step(kind=K.BUILD, task="t1", started_at=NOW))


def worker(
    question: str, why: str, labels: tuple[str, str] = STOCK, decides: str = "", effect: str = IN_STOCK
) -> Question:
    """A builder's question as admission records it, its first option the one the builder would take."""
    proposed = tools.AskQuestion(
        question=question,
        why=why,
        options=[
            {"label": labels[0], "effect": effect, "action": "continue"},
            {"label": labels[1], "effect": "Pause the Change until the shop decides.", "action": "pause"},
        ],
        recommended=0,
    )
    judged = [{"index": i, "executable": True, "why": "The step carries it.", "check_related": False,
               "recommends": i == 0} for i in range(2)]  # fmt: skip
    verdict = pick_tools.QuestionJudgment(
        subject="product", plain=True, decides=decides, why="It changes the page.", options=judged
    )
    return worker_questions.admitted(building(), proposed, verdict, None).question


def test_a_long_worker_question_leads_with_its_decision_and_repeats_nothing_of_it():
    lead = "The results page lists colours from the catalogue. " * 4
    decision = "Should the colour filter offer only colours in stock, or every colour the shop has ever sold?"
    after = "Either answer ships in this task."
    question = f"{lead}{decision} {after}".ljust(500, ".")[:500]
    why = ("The brief names the colour filter but not which colours it lists. " * 8)[:500]
    assert (len(question), len(why)) == (500, 500)

    q = worker(question, why)

    shaped(q, lead.strip(), after, why.strip(), "The build step of task t1 (The filter panel) waits on your answer.")
    assert q.headline == f"{decision} {worker_questions.WAITS}"
    assert [p.label for p in q.parts] == ["Context", "Why it is yours", "Waiting"]
    assert q.options[0].short == "Autonomous (In stock only)"
    assert q.options[1].short == "Pause"
    assert q.options[0].effect == f"List only colours with stock today. {worker_questions.BARE}"
    assert q.details.startswith("Checked before offering:")
    assert q.text.startswith(question)  # the whole wording stays for the answer console

    lead, request, after = (  # the lead names a choice too, but the request is the decision
        "The brief does not say which colours the catalogue lists.",
        "Please choose whether the filter should list sold-out colours.",
        "I can make that change in this task.",
    )
    q = worker(f"{lead} {request} {after}", "That changes what shoppers see.")  # no sentence ends in "?"
    shaped(q, lead, request, after)
    assert q.headline == f"{request} That changes what shoppers see."
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", f"{lead} {after}")]
    assert (q.subject, q.recommended, q.text.split("\n")[0]) == ("product", "autonomous", f"{lead} {request} {after}")

    lead, request = (  # the lead says "you" choose, but the sentence that opens with a request is the decision
        "The brief lets you choose the filter defaults.",
        "Let me know if you want sold-out colours shown too.",
    )
    q = worker(f"{lead} {request}", "That changes what shoppers see.")
    shaped(q, lead, request)
    assert q.headline == f"{request} That changes what shoppers see."
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", lead)]

    request, note = (  # a bare "Please" opens no request: the choice asked of "you" stays the decision
        "I need you to choose whether the colour filter should include sold-out colours.",
        "Please note that showing them will also include them in the count.",
    )
    q = worker(f"{request} {note}", "That changes what shoppers see.")
    shaped(q, request, note)
    assert q.headline == f"{request} That changes what shoppers see."
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", note)]

    note, request = (  # a note that opens with "Please" never outranks the request after it
        "Please note that the filter currently lists every colour.",
        "Please let me know whether to keep sold-out colours in the filter.",
    )
    q = worker(f"{note} {request}", "That changes what shoppers see.")
    shaped(q, note, request)
    assert q.headline == f"{request} That changes what shoppers see."
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", note)]


CHOICES = "The builder asks you to choose: In stock only or Pause. The work waits."
WHOLE = ["The question", "Why it is yours", "Waiting"]
FILTERS = "Should the colour filter {}list only colours in stock?"
SEVERAL = (  # 330 characters
    "Should the colour filter on the main search results page, and its neighbouring size and price filters, "
    + "and every filter the shop adds later, " * 5
    + "list only the colours in stock today?"
)
DECIDES = "Should the filters list only colours in stock?"
WORDY = f"Should the filters {'and the sort order ' * 8}list only the colours in stock?"  # 202 characters
TOO_WORDY = f"Should the filters {'and the sort order ' * 14}list only the colours in stock?"  # past the wait
YES_NO = "The builder proposes: List only colours with stock today. The work waits."  # what Yes does, not the rows
YES_OR_NO = ("Yes", "No")
UNCHANGED = "Keep all colours visible on product pages. List only colours in stock in the search filters."
HELP = "Hide the search assistant in Help. Keep it on product pages."  # "Help." may end an abbreviation
BEGINS = (  # WIDE's first sentence, named as its beginning
    "The work waits on your yes to what the builder proposes, which begins: "
    "Hide the search assistant on the help pages."
)
NEAR = (  # 267 characters: whole only behind the shortest wait
    "Hide the search assistant on the help pages. Keep it on "
    + "product, category and offer pages, " * 5
    + "and on the basket and checkout page."
)
WIDE = (  # 284 characters: past the bound behind every wait, so its first sentence leads and Yes keeps it whole
    "Hide the search assistant on the help pages. Keep it on "
    + "product, category and offer pages, " * 6
    + "and on the basket."
)
HIDE = "Hide sold-out colours from the colour filter on the search results page"
CHANGE = f"{HIDE}, the category pages, the offer pages and the brand pages."
KEPT_FIRST = (  # 278 characters: what stays as it is comes first and last, the change between
    f"Keep current prices and checkout unchanged. {CHANGE} "
    "Keep the size and price filters, their order and their defaults exactly as they are on every page today."
)
ONE_LONG = (  # 281 characters, one sentence: its change, after what it keeps, is cut at a word
    f"Keep current prices and checkout unchanged, and {HIDE[0].lower()}{HIDE[1:]}, "
    + "the category pages, " * 7
    + "and the brand pages."
)
KEPT_OBJECTS = (  # "and checkout" is a second thing kept, not an action
    "Keep product pages and checkout as they work now. Hide sold-out colours in search filters. "
    "Apply this to category searches as well."
)
FREE_DELIVERY = (  # the change shares its sentence with what stays; a later follow-up has a sentence of its own
    "Stop charging for standard delivery; keep the existing item prices. Update the checkout copy to match. "
    "Keep express and international delivery fees as they are."
)
FREE_FIRST = (  # the change it begins with, not the later follow-up
    "The work waits on your yes to what the builder proposes, which begins: "
    "Stop charging for standard delivery; keep the existing item prices."
)
KEPT_LIST = (  # ", and" closes the list of what stays, so its last item is no action
    "Keep express delivery, international delivery, and existing item prices. Stop charging for standard delivery. "
    "Update the checkout copy to match."
)
KEPT_BUT = (  # a comma before ", but" makes no list of it: the contrast is the change
    "Keep current prices, including sale prices, but stop charging for standard delivery. "
    "Update the checkout copy to match. Keep the existing delivery windows."
)
KEPT_WHILE = (  # "while the promotion runs" says how long the prices stay, so it is no change of its own
    "Keep current prices, including sale prices, while the promotion runs. Stop charging for standard delivery. "
    "Update the checkout copy to match."
)
WHILE_CHANGING = (  # "while making" may be the change: its sentence is named whole, the follow-up after it
    "Keep current prices, while making standard delivery free. Update the checkout copy to match. "
    "Keep the existing delivery windows."
)
WHILE_WAITING = (  # "while waiting" may say when: the change after it is named with it
    "Keep the current delivery fee while waiting for the new carrier rates. Stop charging for standard delivery "
    "once the new carrier takes over. Update the checkout copy to match."
)
BEGINS_WITH = "The work waits on your yes to what the builder proposes, which begins: "
INCLUDES = "The work waits on your yes to what the builder proposes, which includes: "
CUT = (  # cut at a word, never inside one
    f"{INCLUDES}{HIDE}, " + "the category pages, " * 7 + "and the\u2026"
)


@pytest.mark.parametrize(
    ("question", "offered", "decides", "headline", "parts"),
    [
        (
            FILTERS.format("and its neighbouring filter " * 8),
            (STOCK, IN_STOCK),
            "",
            "{question} The work waits.",
            WHOLE[1:],
        ),
        (FILTERS.format("and its neighbouring filter " * 9), (STOCK, IN_STOCK), "", CHOICES, WHOLE),
        (SEVERAL, (YES_OR_NO, IN_STOCK), DECIDES, f"{DECIDES} {worker_questions.WAITS}", WHOLE),  # not "Yes or No"
        (SEVERAL, (YES_OR_NO, IN_STOCK), DECIDES[:-1], f"{DECIDES[:-1]}. {worker_questions.WAITS}", WHOLE),
        (SEVERAL, (YES_OR_NO, IN_STOCK), WORDY, f"{WORDY} {worker_questions.WAITS}", WHOLE),  # fits beside the wait
        (SEVERAL, (YES_OR_NO, IN_STOCK), TOO_WORDY, YES_NO, WHOLE),  # admitted, but too long to lead
        (
            SEVERAL,
            (YES_OR_NO, UNCHANGED),  # what stays unchanged leads, the change follows: Yes proposes both
            "",
            f"The work waits on what the builder proposes: {UNCHANGED}",
            WHOLE,
        ),
        (SEVERAL, (YES_OR_NO, HELP), "", f"The work waits on what the builder proposes: {HELP}", WHOLE),
        (SEVERAL, (YES_OR_NO, NEAR), "", f"The work waits on your yes: {NEAR}", WHOLE),
        (
            SEVERAL,
            (YES_OR_NO, WIDE),
            "",
            BEGINS,
            WHOLE,
        ),
        (SEVERAL, (YES_OR_NO, KEPT_FIRST), "", f"{INCLUDES}{CHANGE}", WHOLE),  # the change, not what stays
        (SEVERAL, (YES_OR_NO, ONE_LONG), "", CUT, WHOLE),  # never "in its Yes option"
        (SEVERAL, (YES_OR_NO, KEPT_OBJECTS), "", f"{INCLUDES}Hide sold-out colours in search filters.", WHOLE),
        (SEVERAL, (YES_OR_NO, FREE_DELIVERY), "", FREE_FIRST, WHOLE),
        (SEVERAL, (YES_OR_NO, KEPT_LIST), "", f"{INCLUDES}Stop charging for standard delivery.", WHOLE),
        (SEVERAL, (YES_OR_NO, KEPT_BUT), "", f"{INCLUDES}Stop charging for standard delivery.", WHOLE),
        (SEVERAL, (YES_OR_NO, KEPT_WHILE), "", f"{INCLUDES}Stop charging for standard delivery.", WHOLE),
        (
            SEVERAL,
            (YES_OR_NO, WHILE_CHANGING),
            "",
            (
                f"{BEGINS_WITH}Keep current prices, while making standard delivery free. "
                "Update the checkout copy to match."
            ),
            WHOLE,
        ),
        (
            SEVERAL,
            (YES_OR_NO, WHILE_WAITING),
            "",
            (
                f"{BEGINS_WITH}Keep the current delivery fee while waiting for the new carrier rates. "
                "Stop charging for standard delivery once the new carrier takes over."
            ),
            WHOLE,
        ),
        (SEVERAL, (YES_OR_NO, WHILE_WAITING), DECIDES, f"{DECIDES} {worker_questions.WAITS}", WHOLE),
    ],
    ids=[
        "shorter-clause",
        "choices",
        "decides",
        "decides-unpunctuated",
        "decides-long",
        "decides-too-long",
        "yes-two-sentences",
        "yes-after-a-possible-abbreviation",
        "yes-behind-the-shortest-wait",
        "yes-too-long-behind-the-wait",
        "yes-keeps-before-it-changes",
        "yes-one-long-sentence",
        "yes-keeps-two-objects",
        "yes-changes-and-keeps-in-its-first-sentence",
        "yes-keeps-a-list",
        "yes-keeps-then-contrasts",
        "yes-keeps-for-a-while",
        "yes-keeps-while-it-changes",
        "yes-keeps-while-it-waits",
        "yes-keeps-while-it-waits-decides",
    ],
)
def test_a_decision_too_long_for_the_headline_is_never_clipped_and_shown_once(
    question, offered, decides, headline, parts
):
    assert len(f"{question} {worker_questions.WAITS}") > HEADLINE

    labels, effect = offered  # the option labels and what the first option does
    q = worker(question, "That changes what shoppers see.", labels, decides, effect)

    shaped(q, question)
    assert q.headline == headline.format(question=question)
    assert [p.label for p in q.parts] == parts
    assert " ".join([q.headline, *(p.text for p in q.parts), q.details]).count(question) == 1
    assert "Pause the Change until the shop decides" not in q.headline  # each pick's whole effect is its option's
    assert [o.effect.split(" Picked")[0] for o in q.options] == [effect, "Pause the Change until the shop decides."]


def test_a_fragment_never_leads_and_an_abbreviation_ends_no_sentence():
    why = "That changes what shoppers see."
    question = "Should the filter hide sold-out colours (e.g. colours coming back next week)?"
    q = worker(question, why, ("Yes", "No"), DECIDES)
    shaped(q, question)
    assert q.headline == f"{question} {why}"

    question = "Should the footer name Acme Inc. USA as the seller?"
    q = worker(question, why, ("Yes", "No"), DECIDES)
    shaped(q, question)
    assert q.headline == f"{question} {why}"

    question = "Should the footer name Acme Bros. USA as the seller?"  # "USA as the seller?" may be a tail
    q = worker(question, why, ("Yes", "No"), DECIDES)
    shaped(q, question)
    assert q.headline == f"{DECIDES} {worker_questions.WAITS}"
    assert (q.parts[0].label, q.parts[0].text) == ("The question", question)

    lead, request = "The brief says \u201cShow all colours.\u201d", "Should the filter hide sold-out colours?"
    q = worker(f"{lead} {request}", why, ("Yes", "No"), DECIDES)  # a closing quote after the stop ends the lead
    shaped(q, lead, request)
    assert q.headline == f"{request} {why}"
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", lead)]

    request = "Should the empty results link to the help centre?"
    copy = "The brief calls the link \u201cNeed help?\u201d"
    q = worker(f"{request} {copy}", why, ("Yes", "No"), DECIDES)  # a quoted "?" asks the owner nothing
    shaped(q, request, copy)
    assert q.headline == f"{request} {why}"
    assert [(p.label, p.text) for p in q.parts if p.label != "Waiting"] == [("Context", copy)]


def test_a_new_question_without_a_headline_is_refused_and_a_stored_one_answered_keeps_its_keys(tmp_path):
    c = building()
    with pytest.raises(ValueError, match=r"headline: empty.*; parts: 0"):
        moves.ask(c, Question(step=K.BUILD, text="Keep it?"), NOW)
    assert (c.questions, c.outcome) == ([], None)

    stored = Question(id="q1", step=K.BUILD, text="Which key?")  # saved before headlines
    c.questions, c.outcome = [stored], Outcome(exit=Exit.ASK, question="q1", reason=stored.text, who="you", at=NOW)
    store = Store(tmp_path)
    with store.lock("c1") as lock:
        store.write(lock, c)
    saved = keys(store)
    store.put_inbox("c1", AnswerItem(at=NOW, question="q1", text="FOO"))
    with store.lock("c1") as lock:
        answered, _ = store.fold(lock, "c1", NOW)
    assert answered.questions[0].answer.text == "FOO"
    assert keys(store) == saved  # answering writes it again with exactly its saved keys
    assert saved.isdisjoint({"headline", "parts", "details"})


def keys(store: Store) -> set[str]:
    """The keys of the Change's first question as its stored record holds them."""
    with store.db.read() as db:
        (record,) = db.execute("SELECT record FROM changes WHERE slug = 'c1'").fetchone()
    return set(json.loads(record)["questions"][0])


def test_a_step_the_spotter_stopped_asks_with_its_reason_as_a_part():
    said = "The builder was about to delete the shop's product photos."
    shaped(answer_kinds.spotter(K.BUILD, said), said)


def test_a_delivery_defect_before_approval_asks_with_its_whole_error_and_cause():
    c = building()
    c.brief = Brief(version=1)  # after approval it stops instead (asking.offered)
    c.step = Step(kind=K.PUBLISH, started_at=NOW)  # a counted step stops at the second repeat
    error = "git push: remote rejected main -> main (pre-receive hook declined)\nremote: size limit exceeded"
    for _ in range(budgets.DEFECT_LIMIT):
        c = loop.apply(c, StepResult(exit=Exit.RETRY, cause="tooling:publish:git", reason=error), NOW)
    q = loop.open_question(c)
    shaped(q, f"{budgets.DEFECT_LIMIT} times", error, "tooling:publish:git")
    assert (q.details.count(error), [p.text for p in q.parts if "remote" in p.text or "\n" in p.text]) == (1, [])
    assert [o.id for o in q.options] == ["done", "pause"]

    c = building()
    c.brief = Brief(version=1)
    wrong = "wrong model: a turn ran on gpt-6-sol, the step needs gpt-6-luna; " + "the call log: ... " * 20
    run = session_result.Run("s", detail=wrong, model_check="mismatch", termination=Termination(confirmed=True))
    for _ in range(budgets.WRONG_MODEL_LIMIT):
        c = loop.apply(c, session_result.to_result(run, K.BUILD, NOW), NOW)
    q = loop.open_question(c)
    shaped(q, wrong, "tooling:build:wrong-model")
    assert ([p.label for p in q.parts], [p.text for p in q.parts if "gpt-6" in p.text]) == (["What ran"], [])
    assert (q.details.count(wrong), q.details.index(wrong) < q.details.index("Cause:")) == (1, True)
    assert ([o.id for o in q.options], q.text) == (
        ["done", "pause"],
        f"The step ran on the wrong model again after one rerun: {wrong}",
    )


def test_a_step_that_could_not_finish_after_several_tries_keeps_its_evidence_in_the_details():
    c = building()
    c.step = Step(kind=K.PUBLISH, started_at=NOW)
    for i in range(budgets.RETRY_LIMIT + 2):  # the first exhaustion re-plans to split the work, the second asks
        if i == budgets.RETRY_LIMIT + 1:
            c.step = Step(kind=K.PUBLISH, started_at=NOW)
        c = loop.apply(c, StepResult(exit=Exit.RETRY, cause="conflict:publish:push", reason="push rejected"), NOW)
    q = loop.open_question(c)
    shaped(q, "publish step", "A smaller plan did not help.", "push rejected keeps failing (conflict:publish:push)")
    assert [o.id for o in q.options] == ["revise", "narrow", "pause"]
    assert c.outcome.reason.endswith("Details: push rejected keeps failing (conflict:publish:push)")


def test_a_repair_task_whose_findings_remain_after_the_round_limit_asks_fix_or_accept():
    c = building()
    c.plan.tasks.append(Task(id="f1", title="fix", origin="review", fixes="t1"))
    c.step = Step(kind=K.REVIEW, task="f1", started_at=NOW)
    c.budgets.rounds[budgets.round_key(c)] = budgets.ROUND_LIMIT
    repair = Task(id="f2", title="fix again", origin="review", detail="- F1: a.txt:1: drops tabs - fix: keep them")
    c = loop.apply(c, StepResult(exit=Exit.RETRY, reason="F1 still open", fix_task=repair), NOW)
    q = loop.open_question(c)
    assert [o.id for o in q.options] == ["fix", "accept"]
    shaped(q, "task f1", "drops tabs", "F1 still open", "The work ships with them open.")


def test_findings_an_earlier_round_left_unresolved_keep_their_place_and_fix_in_the_details():
    c = building()
    lp = RoundLoop(subject="t1", policy=RoundPolicy(max_rounds=2), round=2, found=1)
    lp.findings = [
        RoundFinding(id=f"F{n}", text=f"a.txt:{n}: problem {n} - fix: fix {n}", raised=1) for n in range(1, 6)
    ]
    lp.findings.append(RoundFinding(id="F6", text="b.txt:6: problem 6 - fix: fix 6", raised=2))
    q = round_flow.question(c, lp, c.plan.tasks[0])
    assert q.parts[0].text.endswith("and 3 more.")  # the parts name three; the details hold every one
    shaped(q, "F1 open: a.txt:1 - fix: fix 1", "F4 open: a.txt:4: problem 4 - fix: fix 4", "F5 open: a.txt:5")


def test_an_unreadable_read_only_inspection_names_the_session_and_reruns_the_step_it_ran_for():
    detail = "the read-only Git ref writes could not be read: ref watch ended early"
    ended = Termination(confirmed=False, survivors=(4242,))
    run = session_result.Run("s1", "read-only-unread", detail=detail, termination=ended)
    q = session_result.to_result(run, K.REVIEW, NOW, K.PLAN).question  # a planner's review, as sessions.judges runs it
    shaped(q, detail, "processes 4242 still present", "No shared Git setting was restored")
    assert "read-only Git inspection after the review session" in q.headline
    assert "rerun the plan step" in q.headline
    assert ([o.id for o in q.options], q.step, q.details) == (["retry"], K.PLAN, detail)
