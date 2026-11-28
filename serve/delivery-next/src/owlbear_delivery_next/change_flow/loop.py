"""Delivery-next step loop: choose the next step and apply exits and the inbox (D3 §3.3, §3.6)."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic resolves StepResult.wake_at at runtime
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from owlbear_delivery_next.change_contracts import evidence, owner_look
from owlbear_delivery_next.change_contracts.failures import DEFECT, ENVIRONMENT, UNREAD, VISUAL_MODEL, kind_of
from owlbear_delivery_next.change_contracts.inbox import (
    AnswerItem,
    BriefApproval,
    CheckResult,
    ConsentItem,
    IntentItem,
    ObjectionItem,
    PullItem,
    Recovery,
    RestartItem,
    WithdrawItem,
)
from owlbear_delivery_next.change_contracts.models import (
    VISUAL,
    Actor,
    Answer,
    Exit,
    MergeConsent,
    Option,
    Outcome,
    Plan,
    Question,
    Record,
    Review,
    Score,
    Step,
    StepKind,
    Stop,
    Task,
    Waiting,
)
from owlbear_delivery_next.change_flow import (
    amend_apply,
    amending,
    answer_kinds,
    asking,
    brief_rounds,
    budgets,
    curation_flow,
    decision_baseline,
    delivery_target,
    disputes,
    owner_answers,
    picks,
    plan_rounds,
    rebuilds,
    round_flow,
    shaping_capture,
)
from owlbear_delivery_next.change_flow.moves import ask, enter, fix_task, go, open_task, resolved

if TYPE_CHECKING:
    from collections.abc import Iterable

    from owlbear_delivery_next.change_contracts.inbox import InboxItem
    from owlbear_delivery_next.change_contracts.models import Change

type PrState = Literal["open", "merged", "closed", "misdelivered"]
type Seen = tuple[PrState | None, bool]  # the PR's end state; whether a consent wait saw a comment or a new head

_FIVE = frozenset(Exit) - {Exit.PENDING}
EXITS: dict[StepKind, frozenset[Exit]] = {
    StepKind.SHAPE: frozenset(Exit) - {Exit.BACK},
    StepKind.PLAN: _FIVE,
    StepKind.TESTS: _FIVE - {Exit.BACK},  # a test review never goes back: its brief and plan are fixed (TD-390)
    StepKind.BUILD: _FIVE,
    StepKind.REVIEW: _FIVE,
    StepKind.INTEGRATE: _FIVE,
    StepKind.PUBLISH: frozenset(Exit),
    StepKind.FOLLOW: frozenset(Exit),
    StepKind.CHECK: frozenset(Exit),
    StepKind.MERGE: frozenset(Exit),
    StepKind.CLEANUP: frozenset({Exit.DONE, Exit.RETRY, Exit.STOP, Exit.ASK, Exit.PENDING}),
}
BACK: dict[StepKind, frozenset[StepKind]] = {
    StepKind.PLAN: frozenset({StepKind.SHAPE}),
    StepKind.BUILD: frozenset({StepKind.PLAN, StepKind.INTEGRATE, StepKind.BUILD}),  # build: an I6 integration task
    StepKind.REVIEW: frozenset({StepKind.PLAN}),
    StepKind.INTEGRATE: frozenset({StepKind.PLAN}),
    StepKind.PUBLISH: frozenset({StepKind.INTEGRATE, StepKind.BUILD, StepKind.REVIEW}),
    StepKind.FOLLOW: frozenset({StepKind.BUILD, StepKind.PUBLISH}),  # publish: a reviewed fix not yet pushed
    StepKind.CHECK: frozenset({StepKind.BUILD}),
    StepKind.MERGE: frozenset({StepKind.INTEGRATE, StepKind.BUILD, StepKind.PUBLISH, StepKind.FOLLOW}),
}
PR_CLOSED = "gate:merge:pr-closed"
CONSENT = "gate:merge:consent"
OBSOLETE = "obsolete"  # the answer option of a consent question closed because ask-before-merge is off


class StepResult(Record):
    """What one step attempt reports to the loop; the loop records the exit."""

    exit: Exit
    cause: str | None = None
    reason: str = ""
    classified: str = ""  # what retries sign when reason says more (#971)
    back_to: StepKind | None = None
    question: Question | None = None
    stop: Stop | None = None
    waiting: Waiting | None = None
    who: Actor = "delivery"
    wake_at: datetime | None = None
    plan: Plan | None = None
    review: Review | None = None
    fix_task: Task | None = None
    more_fixes: list[Task] = Field(default_factory=list)  # further parts of a repair too long for one task
    paths: dict[str, str] = Field(default_factory=dict)
    preserved: list[str] = Field(default_factory=list)
    denial: str | None = None
    head: str | None = None  # a passing CI observation's pull-request head, or an accepted build's commit
    score: Score | None = None  # how far a work failure got; better than the streak's best is progress
    detail: str = ""  # the raw error behind a stable reason; shown when the owner is asked, never part of a signature
    operational: bool = False  # about the session's tools, not its work: a plan challenge passes it on as it is
    challenged: bool = False  # the plan challenge's findings sent the plan back (TD-188)
    ungated: bool = False  # a task loop or the owner's Fix it governs the repair: no round gate (TD-193, TD-208)
    setup: bool = False  # a setup problem stops the step without retrying or going back
    root: str = ""  # the identity of the check or task that reported a missing tool

    def evidence(self) -> str:
        """The reason and any separate raw error, without repeating an error already included."""
        return f"{self.reason}\n{self.detail}" if self.detail and self.detail not in self.reason else self.reason


def waiting_consent(c: Change) -> bool:
    """The Change waits only for the owner's consent to merge."""
    o = c.outcome
    return bool(o and o.exit == Exit.ASK and o.cause == CONSENT)


def consent_moved(c: Change, offered: str | None, head: str, opened: Iterable[str]) -> bool:
    """While waiting for consent, an open conversation item or a head other than the offered one."""
    return waiting_consent(c) and (head != offered or any(True for _ in opened))


def open_question(c: Change) -> Question | None:
    """The unanswered question the Change waits on, if any; a paused decision's hold is not a new question."""
    o = c.outcome
    return next((q for q in c.questions if o and o.exit == Exit.ASK and q.id == o.question and q.awaiting_answer), None)


def ordinary(q: Question) -> bool:
    """A worker's question, answerable in chat; engine-raised decisions with a cause stay Changes-page actions (T6)."""
    return q.cause is None


def usage_gated(c: Change) -> bool:
    """The step's model check could not read its usage; nothing of it runs until the owner reruns it (TD-54)."""
    o = c.outcome
    if not (o and o.exit == Exit.ASK and (o.cause or "").endswith(f":{UNREAD}")):
        return False
    q = next((q for q in c.questions if q.id == o.question), None)
    return q is None or not any(x.next == "accept" for x in q.options)  # a held result is his yes or no (#1168)


DECISIONS = frozenset({"retry", "accept", "repair", "reconsider", "another", "rebuild", "repair-apply", "repair-stop"})

LAST_ROUND = 1399


def rerun_offer(c: Change) -> tuple[int, str] | None:
    """The specific continuation for an older merge-inventory or last-round stop."""
    if asking.inventory_remedy(c):
        return asking.MERGE_BASIS, "Recheck merge checks and continue"
    if (
        plan_rounds.last_stop(c)
        and c.stop
        and c.stop.action == asking.RERUN
        and not (c.finished_at or c.intent.abandoned_at or c.pending_child or c.pending_question or c.amending)
        and all(q.answer is not None for q in c.questions)
    ):
        return LAST_ROUND, plan_rounds.ANOTHER
    return None


def stop_action(c: Change, stop: Stop) -> str:
    """The action to display, including for an older exhausted inventory stop."""
    if offer := rerun_offer(c):
        return offer[1]
    return asking.PAUSE_OR_ABANDON if asking.inventory_stop(c) else stop.action


def _rerun(c: Change, item: Recovery) -> None:
    if c.stop is None or (item.stop_at is not None and item.stop_at != c.stop.at):
        return
    if item.remedy is not None:
        if item.stop_at != c.stop.at or (item.remedy, item.action) != rerun_offer(c):
            return
    elif item.action != c.stop.action or asking.inventory_stop(c) or asking.historical_repair_stop(c):
        return
    if plan_rounds.last_stop(c):
        plan_rounds.another(c)
    c.stop = c.outcome = None


def owner_gated(c: Change) -> bool:
    """An owner-only gate: a persisted delivery discrepancy or an amendment's question too; nothing settles past it."""
    q = open_question(c)
    return delivery_target.held(c) or bool(q and ({o.next for o in q.options} & DECISIONS or amending.owned(q)))


def next_step(c: Change, now: datetime) -> Step | None:
    """Return the step a runner should run now, or None while waiting, paused or finished."""
    o = c.outcome
    if c.finished_at or (c.intent.paused_at and c.step.kind != StepKind.CLEANUP):
        return None
    if o is None or o.exit in {Exit.DONE, Exit.BACK}:
        return c.step
    if o.exit in {Exit.ASK, Exit.STOP}:
        return None
    if o.who == "you":  # an owed pick or the draft's capture runs while the chat revises or approves (TD-459)
        return c.step if o.waiting == Waiting.CHAT and (picks.owed(c) or shaping_capture.owed(c)) else None
    return None if o.wake_at and o.wake_at > now else c.step


def schedule(  # noqa: PLR0913 - the PR observation, the profile's consent setting and the answers not applied
    change: Change,
    items: Iterable[InboxItem],
    now: datetime,
    pr_state: PrState | None = None,
    *,
    moved: bool = False,
    asking: bool = True,
    dropped: list[tuple[AnswerItem, str]] | None = None,
) -> tuple[Change, Step | None]:
    """Fold the inbox, observe the PR's end and intent flags, and only then apply exclusions."""
    c = fold(change, amending.unmerged(change, items, dropped) if pr_state == "merged" else items, now, dropped)
    routed = delivery_target.route(c, pr_state, now)
    if not routed and not c.finished_at and c.step.kind != StepKind.CLEANUP:
        if not asking and waiting_consent(c) and (q := open_question(c)) is not None:
            q.answer = Answer(option=OBSOLETE, text="ask before merge is off", at=now)
            c.outcome = None  # the merge gate runs again without asking
        if moved and waiting_consent(c):
            c.outcome = None  # the merge step runs again: it routes the comment or offers the moved head
        if pr_state == "merged" or c.intent.abandoned_at:
            if pr_state != "merged":
                amending.left(c, "the Change stopped before it ended")
            go(c, StepKind.CLEANUP, mode=None if pr_state == "merged" else "abandon")
            c.outcome = None
        elif pr_state == "closed" and not any(q.cause == PR_CLOSED and not q.effect_observed_at for q in c.questions):
            # A closed-PR question holds until it is answered and, for reopen, the PR is observed open again.
            go(c, StepKind.MERGE)
            options = [
                Option(id="reopen", label="Yes: reopen it and go on", next=StepKind.FOLLOW),
                Option(id="abandon", label="No: abandon this Change", next="abandon"),
            ]
            text = "This Change's pull request was closed on GitHub without being merged. Reopen it and go on?"
            q = Question(step=StepKind.MERGE, text=text, options=options, cause=PR_CLOSED, subject="reserved")
            ask(c, q, now)
        elif c.intent.hold and c.step.kind != StepKind.MERGE:
            amending.left(c, "the brief is reshaped")  # its question no longer approves anything
            go(c, StepKind.SHAPE)
            c.intent.hold = False
            c.outcome = None
    curation_flow.fixed(c, change.step, now)  # a test review's change request stops it instead (TD-390)
    return c, next_step(c, now)


def fold(  # noqa: C901, PLR0912 - per item kind
    change: Change, items: Iterable[InboxItem], now: datetime, dropped: list[tuple[AnswerItem, str]] | None = None
) -> Change:
    """Apply inbox items in arrival order; a reconciled item makes the Change runnable again."""
    c = change.model_copy(deep=True)
    for item in items:
        match item:
            case BriefApproval(version=version) if version == c.brief.version == c.brief.challenged:
                decision_baseline.approved(c, item.baseline, item.at if item.unpinned else None)
                c.brief.approved_version, c.brief.approved_at, c.brief.reference = version, item.at, version
                c.brief.approve_if_clean = None  # the owner's recorded approval is spent with this one (#986)
                c.brief.picked = item.picked or c.brief.picked  # what the approval validated, not a later retry
                c.reference = c.shaped  # its capture, ended before approval: the design reference
                held = {p.id: p for p in c.decisions_published} | {p.id: p for p in item.published}
                c.decisions_published = list(held.values())
                if all(b.version != version for b in c.brief.approved):  # with its person checks (TD-185)
                    amend_apply.kept(c)
                if c.step.kind == StepKind.SHAPE:
                    _done(c, None, now)
                    c.outcome = None
            case AnswerItem() if answer_kinds.held(c, item, now) or amending.answered(c, item, now, dropped):
                pass  # #717: the Spotter's question, kept; an amendment's, recorded or dropped by its path (TD-185)
            case ObjectionItem():
                amending.objected(c, item, now)
            case AnswerItem():  # one that settles nothing goes to *dropped* with why, for the activity (#791)
                if (why := _answer(c, item, now)) and dropped is not None:
                    dropped.append((item, why))
            case CheckResult():  # recorded only; the host settles it by its inputs and ends the wait then
                for check in c.checks:
                    if check.id == item.check:
                        check.answer = Answer(
                            text=item.note, channel=item.channel, at=item.at, passed=item.passed, inputs=item.inputs
                        )
            case Recovery():
                _rerun(c, item)
            case ConsentItem() if waiting_consent(c):  # a consent a restart retired, or older, counts for nothing
                c.consent = MergeConsent(head=item.head, at=item.at, channel=item.channel, delta=item.delta)
                if c.outcome and c.outcome.cause == CONSENT:
                    answer = AnswerItem(
                        at=item.at, channel=item.channel, question=c.outcome.question or "", text=item.head
                    )
                    if (why := _answer(c, answer, now)) and dropped is not None:
                        dropped.append((answer, why))
                    c.outcome = None
            case IntentItem():
                owner_answers.intent(c, item)
            case PullItem():
                c.pull_requested = item.at
            case RestartItem() if not round_flow.restartable(c):  # checked again under the lock (TD-215)
                round_flow.restart(c, item.at)
            case WithdrawItem():
                for k in c.owner_criteria:
                    if k.id == item.criterion and k.withdrawn_at is None:
                        k.withdrawn_at = item.at
            case _:
                pass
    curation_flow.fixed(c, change.step, now)
    return c


def _target(q: Question, option: str | None) -> str | None:
    """The chosen move; only legacy menus and engine gates implicitly retry on any answer."""
    if not owner_answers.admitted(q) and q.options and all(o.next == "retry" for o in q.options):
        return "retry"
    return next((o.next for o in q.options if o.id == option), None)


def _answer(c: Change, item: AnswerItem, now: datetime) -> str:
    """Record the answer; why it settles nothing, naming its question, or "" once recorded."""
    q = next((q for q in c.questions if q.id == item.question and q.awaiting_answer), None)
    if q is None or (late := answer_kinds.superseded(c, q)):
        return late if q else f"question {item.question} is no longer open"
    gate = bool(c.outcome and c.outcome.question == q.id)
    if (q.repair or plan_rounds.owned(q) or brief_rounds.owned(q)) and not gate:
        return f"the Change moved on since question {q.id} asked"  # so no session receives it
    if why := rebuilds.refused(c, q, item.option, item.tasks, (item.attempt, item.head)):
        return f"question {q.id}: {why[1]}"  # a final retry's selection the page no longer showed (TD-217)
    kind = item.classed if ordinary(q) else None  # TD-461: only a worker's question is classed
    said = {"kind": kind, "statement": item.statement if kind == "clarification" else ""}
    q.answer = Answer(option=item.option, text=item.text, channel=item.channel, at=item.at, tasks=item.tasks, **said)
    target = _target(q, item.option)
    if owner_answers.refused(q, target, item, DECISIONS):
        q.answer = None  # settled only by one of its options; a reconsideration needs the owner's note (TD-193)
        return f"question {q.id} is settled only by one of its options, a reconsideration by a note"
    if gate and (target != "pause" or c.step.kind != StepKind.CLEANUP):
        c.outcome = None
    if (amended := owner_answers.amended(c, q, item, (kind, target, gate), now)) is not None:
        return amended
    if q.cause and kind_of(q.cause) in ENVIRONMENT | DEFECT and target != "pause":
        c.budgets.causes.pop(q.cause, None)  # "Done, continue" starts a new episode or streak
    if target in DECISIONS:
        _decided(c, q, item, target, gate=gate)
    elif target is not None:
        _moved(c, q, item, target, now)
    return ""


def _moved(c: Change, q: Question, item: AnswerItem, target: str, now: datetime) -> None:
    """The answer's own move: a pause, done, abandon, or another step."""
    if target == "pause":
        c.intent.paused_at, c.intent.pause_reason = now, q.text
        q.effect_observed_at = item.at  # the engine's decision; never resumed into a session as its answer
    elif target == "done":
        _done(c, None, now)
    elif target == "abandon":
        c.intent.abandoned_at = item.at
    else:
        _entered(c, q, target)


def _entered(c: Change, q: Question, target: str) -> None:
    """Move to the answer's step; the round gate's Fix builds the review's held findings as its repair."""
    if target == StepKind.BUILD and q.repair:
        held = StepResult(exit=Exit.RETRY, fix_task=q.repair[0], more_fixes=q.repair[1:])
        go(c, StepKind.BUILD, fix_task(c, held, c.step.task))
    else:
        enter(c, StepKind(target))


def _decided(c: Change, q: Question, item: AnswerItem, target: str, *, gate: bool) -> None:  # noqa: C901 - per owner
    """An engine decision about the open step; its answer is never resumed into a worker session."""
    q.effect_observed_at = item.at
    if not gate:
        return  # the Change moved on since it asked
    if (q.cause or "").startswith(disputes.PREFIX):  # TD-176: the owner's decision on one upheld finding
        disputes.decided(c, q, target, item.at, item.text)
    elif (q.cause or "").startswith(round_flow.PREFIX):  # TD-208: another round, or a retry of the work
        round_flow.decided(c, q, target)
    elif plan_rounds.owned(q):  # TD-190: the plan loop's disputes and its last round
        plan_rounds.decided(c, q, target, item.text, item.at)
    elif brief_rounds.owned(q):  # TD-221: the brief loop's disputes and its last round
        brief_rounds.decided(c, q, target, item.text, item.at)
    elif decision_baseline.owned(q):  # TD-419: continue on the decisions now in force
        decision_baseline.decided(c, target)
    elif answer_kinds.owned(q):  # TD-461: the worker's question opens again for an answer within the brief
        answer_kinds.decided(c, q, target, item.at)
    elif (q.cause or "").endswith(f":{VISUAL_MODEL}"):  # TD-94: the step reruns and takes a waived round if it holds
        kept = c.visual_rounds[-1] if c.visual_rounds else None
        if kept and kept.outcome == "model":
            kept.model_waived = target == "accept"
        go(c, c.step.kind, c.step.task, c.step.mode)
    elif target == "retry" or (q.cause or "").endswith(f":{UNREAD}"):  # an accepted hold is taken by the runner
        go(c, c.step.kind, c.step.task, c.step.mode)
    else:
        owner_answers.decided(c, target, item)


def answer_delivered(change: Change, question_id: str, now: datetime) -> Change:
    """Record that a session acknowledged the answer; delivery alone resets no budget."""
    c = change.model_copy(deep=True)
    for q in c.questions:
        if q.id == question_id and q.answer is not None and q.delivered_at is None:
            q.delivered_at = now
    return c


def apply(change: Change, result: StepResult, now: datetime) -> Change:
    """Record one step attempt's exit or pending condition and move the Change on (D3 exit table).

    Raises:
        ValueError: The exit is not defined for the current step kind or lacks its record.
    """
    c = change.model_copy(deep=True)
    result = asking.scoped(c, result)
    kind = c.step.kind
    if result.exit not in EXITS[kind]:
        msg = f"{kind} has no {result.exit} exit"
        raise ValueError(msg)
    c.outcome = Outcome(exit=result.exit, cause=result.cause, reason=result.reason, who=result.who,
                        waiting=result.waiting, wake_at=result.wake_at, denial=result.denial,
                        challenged=result.challenged, at=now)  # fmt: skip
    budgets.streaks(c, result)
    if result.setup:
        asking.stop(c, result.cause or "", "Delivery could not set up this step", result.evidence(), now)
        curation_flow.fixed(c, change.step, now)
        return c
    match result.exit:
        case Exit.DONE:
            c.stop = None
            _done(c, result, now)
        case Exit.RETRY:
            budgets.retry(c, result, now)
        case Exit.BACK:
            if result.back_to is None or result.back_to not in BACK.get(kind, frozenset()):
                msg = f"{kind} cannot go back to {result.back_to}"
                raise ValueError(msg)
            budgets.back(c, result, now)
        case Exit.ASK if result.question:
            ask(c, result.question, now)
        case Exit.STOP if result.stop:
            c.stop = result.stop
            c.outcome.who = result.stop.actor
        case Exit.PENDING if result.waiting:
            pass
        case _:
            msg = f"{result.exit} needs its question, stop or waiting condition"
            raise ValueError(msg)
    curation_flow.fixed(c, change.step, now)
    return c


def _done(c: Change, r: StepResult | None, now: datetime) -> None:  # noqa: C901, PLR0912, PLR0915 - a case per kind
    s = c.step
    paths = r.paths if r else {}
    match s.kind:
        case StepKind.SHAPE | StepKind.PLAN:
            if s.kind == StepKind.SHAPE and not brief_rounds.ready(c):
                return  # the shape step reviews the approved version first
            c.budgets.rounds.pop(str(s.kind), None)
            if s.kind == StepKind.PLAN and r and r.plan:
                c.plan = r.plan
            if s.kind == StepKind.PLAN:
                plan_rounds.accepted(c, now)  # its loop ends, the replaced plan's loops join it, criteria are covered
            task = open_task(c) if s.kind == StepKind.PLAN else None
            go(c, StepKind.BUILD if s.kind == StepKind.PLAN else StepKind.PLAN, task.id if task else None)
        case StepKind.TESTS:
            curation_flow.reviewed(c)
        case StepKind.BUILD:
            curation_flow.unchanged(c) or round_flow.built(c, r, now)
        case StepKind.REVIEW:
            if r and r.review:
                c.reviews.append(r.review)
            if round_flow.passed(c, now):
                return  # the owner chooses after the last allowed round
            c.budgets.rounds.pop(budgets.round_key(c), None)
            done = resolved(c, s.task)
            for t in c.plan.tasks if c.plan else []:
                t.done = t.done or t.id in done
            task = open_task(c)
            if task:
                go(c, StepKind.BUILD, task.id)
            elif s.task is None:  # the final review, in any of its modes
                go(c, StepKind.PUBLISH)
            else:
                go(c, StepKind.REVIEW, mode="final")
        case StepKind.INTEGRATE:
            final = next((v for v in reversed(c.reviews) if v.task is None), None)
            if final and not evidence.review_valid(c, final, paths):
                go(c, StepKind.REVIEW, mode="final")
            else:
                go(c, StepKind(s.mode or StepKind.PUBLISH), s.task)
        case StepKind.PUBLISH:
            go(c, StepKind.FOLLOW)
        case StepKind.FOLLOW | StepKind.CHECK:
            check, person = evidence.next_check(c, paths), any(p.visual for p in c.checks)
            states = evidence.need(ui=c.brief.ui, states=bool(c.brief.visual), person=person) == "states"
            if (
                s.kind == StepKind.FOLLOW
                and states
                and not owner_look.approved(c)
                and not evidence.visual_valid(c, r.head if r else None)
            ):
                go(c, StepKind.CHECK, VISUAL)  # the visual check runs before person-only checks
            elif check:
                go(c, StepKind.CHECK, check.id)
            else:
                go(c, StepKind.MERGE)
        case StepKind.MERGE:
            go(c, StepKind.CLEANUP)
        case StepKind.CLEANUP:
            c.finished_at = now
            c.names.preserved += r.preserved if r else []
