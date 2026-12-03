"""Retry budgets: count failures by cause, wait out the environment, and ask once a budget is spent (D3 §3.6)."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.failures import (
    DEFECT,
    ENVIRONMENT,
    QUOTA,
    SPLITTABLE,
    WRONG_MODEL,
    cause_key,
    kind_of,
    signature,
)
from owlbear_delivery_next.change_contracts.models import (
    Budget,
    ErrorKind,
    Exit,
    Option,
    Outcome,
    Part,
    Question,
    StepKind,
    Stop,
    Waiting,
)
from owlbear_delivery_next.change_contracts.round_records import FINAL
from owlbear_delivery_next.change_flow import asking, curation_flow
from owlbear_delivery_next.change_flow.moves import ask, enter, fix_task, go
from owlbear_delivery_next.change_flow.round_marks import problem, some

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change, Score
    from owlbear_delivery_next.change_flow.loop import StepResult

RETRY_LIMIT = 3
FLAKE_LIMIT = 1
ROUND_LIMIT = 2
DEFECT_LIMIT = 3  # the same Delivery defect in a row before asking
STOP_AT = 2
COUNTED_STEPS = frozenset({StepKind.PLAN, StepKind.BUILD, StepKind.REVIEW, StepKind.CHECK})
WRONG_MODEL_LIMIT = 2  # wrong models in a row before asking: one rerun (owner decision 2026-10-15)
PAUSE = timedelta(minutes=1)
PAUSE_CAP = timedelta(minutes=30)
EPISODE_QUIET = timedelta(hours=1)
EPISODE_ASK = timedelta(hours=24)
WAITS = "The work waits on your answer."
EFFECTS = {  # what picking each of these options does, for the questions of this module
    "done": "You resolved it: the step runs again.",
    "pause": "The Change pauses until you resume it.",
    "revise": "The shaper reshapes what this Change delivers with you.",
    "narrow": "Delivery plans again for a narrower scope.",
    "retry": "The step runs again.",
    "without": "The test review goes on with the shares that ended; the others are not reviewed.",
    "abandon": "The test review ends here.",
}


def episode(c: Change) -> Budget | None:
    """The environment episode the Change is waiting out, if any."""
    o = c.outcome
    if not (o and o.exit == Exit.PENDING and kind_of(o.cause) in ENVIRONMENT):
        return None
    b = c.budgets.causes.get(o.cause or "")
    return b if b and b.since else None


def charge(change: Change, cause: str, now: datetime) -> tuple[Change, bool]:
    """Count one occurrence of *cause* outside a step exit; False once it exceeds the retry limit."""
    c = change.model_copy(deep=True)
    return c, _count(c, cause, now) <= RETRY_LIMIT


def effect_observed(change: Change, question_id: str, now: datetime) -> Change:
    """Record that an answer's effect was observed; only then, and only once, does its cause's count reset."""
    c = change.model_copy(deep=True)
    for q in c.questions:
        if q.id == question_id and q.answer is not None and q.effect_observed_at is None:
            q.effect_observed_at = now
            if q.cause:
                c.budgets.causes.pop(q.cause, None)
    return c


def recovered(change: Change, kind: ErrorKind) -> Change:
    """Observed recovery (network, capacity) resets every count of that error kind."""
    c = change.model_copy(deep=True)
    c.budgets.causes = {k: b for k, b in c.budgets.causes.items() if not k.startswith(f"{kind}:")}
    return c


def streaks(c: Change, r: StepResult) -> None:
    """An attempt that got past a failure ends its environment episode; any other attempt breaks a defect streak."""
    step = f":{c.step.kind}:"
    c.budgets.causes = {
        k: b
        for k, b in c.budgets.causes.items()
        if step not in k or k == r.cause or kind_of(k) not in ENVIRONMENT | DEFECT
    }


def _premise(c: Change, cause: str, task_id: str | None) -> str | None:
    kind, step, _ = cause.split(":", 2)
    if kind == ErrorKind.PROJECT_ENV:
        return f"profile:{c.profile_version}"
    if step in {StepKind.SHAPE, StepKind.PLAN} or kind == ErrorKind.REVIEW:
        return f"brief:{c.brief.approved_version}"
    return _scope(c, task_id)


def _scope(c: Change, task_id: str | None) -> str | None:
    task = next((t for t in c.plan.tasks if t.id == task_id), None) if c.plan else None
    return "scope:" + ",".join(sorted(task.scope)) if task else None


def round_key(c: Change) -> str:
    """Review rounds count per task scope, so a renamed task with the same scope keeps its rounds."""
    if c.step.kind == StepKind.REVIEW and c.step.task is None:
        return FINAL  # in every mode of the final review: a rejections-only check or a disputed verdict
    return _scope(c, c.step.task) or c.step.mode or str(c.step.kind)


def review_round(c: Change) -> int:
    """The round of the current review loop as the owner sees it: one plus the loops already counted (TD-189)."""
    return c.budgets.loops.get(round_key(c), 0) + 1


def _progress(c: Change, cause: str, score: Score | None) -> bool:
    """Record *score* against the streak's best; True when it is progress, which then becomes the best.

    Progress is a strict subset of the best's failures, or more criteria satisfied with no new failure.
    Swapping one failure for another is not progress, and the best moves only on progress.
    """
    if score is None:
        return False
    budget = c.budgets.causes.setdefault(cause, Budget())
    best = budget.progress
    if best is None:
        budget.progress = score
        return False
    now, was = set(score.findings), set(best.findings)
    better = now < was or (now <= was and score.satisfied > best.satisfied)
    if better:
        budget.progress = score
    return better


def _count(c: Change, cause: str, now: datetime, score: Score | None = None, reason: str = "") -> int:
    """Count one failure of *cause* under its normalised signature; a premise change or progress resets."""
    budget = c.budgets.causes.get(cause)
    if budget is None or _premise(c, cause, budget.task) not in {None, budget.premise}:
        budget = Budget(alternative=budget.alternative if budget else False)
        c.budgets.causes[cause] = budget
    sig = signature(kind_of(cause), str(c.step.kind), reason)
    counts = {} if _progress(c, cause, score) else dict(budget.counts)
    counts[sig] = counts.get(sig, 0) + 1
    task = c.step.task
    premise = _premise(c, cause, task) or budget.premise
    update = {"count": counts[sig], "counts": counts, "signature": sig, "premise": premise, "task": task, "at": now}
    c.budgets.causes[cause] = budget.model_copy(update=update)
    return counts[sig]


def _environment(c: Change, r: StepResult, now: datetime) -> None:
    """Wait out a network or capacity failure with growing pauses; ask only after a day of the same failure.

    An exhausted Copilot quota is never asked about: it waits for its reset time, else the capped pause.
    """
    cause, kind = r.cause or "", kind_of(r.cause)
    quota = cause.endswith(f":{QUOTA}")
    sig = signature(kind, str(c.step.kind), "quota" if quota else r.classified or r.reason)
    b = c.budgets.causes.get(cause)
    if b is None or b.since is None or b.signature != sig:
        b = Budget(signature=sig, since=now)
    b = b.model_copy(update={"attempts": b.attempts + 1, "at": now})
    c.budgets.causes[cause] = b
    if not quota and now - (b.since or now) >= EPISODE_ASK:
        last = r.detail or r.reason
        text = f"{kind} keeps failing for {c.step.kind} since {b.since:%Y-%m-%d %H:%M}; last error: {last}"
        what = f"A {kind} failure has kept the {c.step.kind} step from running since {b.since:%Y-%m-%d %H:%M}"
        headline = f"{what}: continue once it is resolved, or pause?"
        tries = Part(label="Tries", text=f"{b.attempts}, the last at {now:%Y-%m-%d %H:%M}.")
        ask(c, _internal(c, text, cause, headline, (tries, f"Last error: {last}")), now, said=f"{what}.")
        return
    if kind == ErrorKind.CAPACITY and r.wake_at and r.wake_at > now:
        wake = r.wake_at  # a quota or rate limit resets at its own time
    elif b.attempts == 1 and r.wake_at and r.wake_at <= now:
        wake = now  # a failure the result asks to retry now: once at once, then the growing pauses (TD-36)
    else:
        base = r.wake_at - now if r.wake_at and r.wake_at > now else PAUSE
        wake = now + min(base * 2 ** min(b.attempts - 1, 10), PAUSE_CAP)
    reason = "waiting for Copilot quota to reset" if quota else r.reason
    c.outcome = Outcome(exit=Exit.PENDING, cause=cause, reason=reason, waiting=Waiting.NETWORK, wake_at=wake, at=now)


def _defect(c: Change, r: StepResult, now: datetime) -> None:
    """Retry a Delivery defect; the same signature three times in a row asks with the error."""
    cause = r.cause or ""
    sig = signature(kind_of(cause), str(c.step.kind), r.classified or r.reason)
    b = c.budgets.causes.get(cause)
    count = b.count + 1 if b and b.signature == sig else 1
    c.budgets.causes[cause] = Budget(count=count, signature=sig, task=c.step.task, at=now)
    if _stop_repeated(c, r, count, now):
        return
    if count >= DEFECT_LIMIT:
        text = f"Delivery failed the same way {count} times ({cause}): {r.reason}"
        what = f"Delivery failed the {c.step.kind} step the same way {count} times"
        headline = f"{what}: continue once it is resolved, or pause?"
        whose = Part(label="Whose problem", text="Delivery itself failed, not this Change's work.")
        ask(c, _internal(c, text, cause, headline, (whose, f"The error: {r.reason}")), now, said=f"{what}.")
    else:
        c.step.attempt += 1


def _wrong_model(c: Change, r: StepResult, now: datetime) -> None:
    """Owner decision 2026-10-15: a wrong model reruns the step once, after its wait; a second in a row asks."""
    cause = r.cause or ""
    b = c.budgets.causes.get(cause)
    count = b.count + 1 if b else 1
    c.budgets.causes[cause] = Budget(count=count, task=c.step.task, at=now)
    if count >= WRONG_MODEL_LIMIT:
        text = f"The step ran on the wrong model again after one rerun: {r.reason}"
        what = f"The {c.step.kind} step ran on the wrong model again after one rerun"
        headline = f"{what}: continue once that is resolved, or pause?"
        fact = "Delivery won't use this run's result because it failed the model check."
        ask(c, _internal(c, text, cause, headline, (Part(label="What ran", text=fact), r.reason)), now, said=f"{what}.")
    else:
        c.step.attempt += 1


def _internal(c: Change, text: str, cause: str, headline: str, said: tuple[Part, str]) -> Question:
    """Delivery's own problem: after approval the gate stops it, never asks (#1062).

    *said* is its one part and a diagnostic, which goes whole to the details beside the cause.
    """
    part, diagnostic = said
    return Question(
        step=c.step.kind,
        text=text,
        headline=f"{headline} {WAITS}",
        parts=[part],
        details=f"{diagnostic}\n\nCause: {cause}" if diagnostic else f"Cause: {cause}",
        options=_said(_resolve_or_pause(c)),
        cause=cause,
        subject="internal",
    )


def _resolve_or_pause(c: Change) -> list[Option]:
    resolved = [Option(id="done", label="Done, continue"), Option(id="pause", label="Pause", next="pause")]
    return [*resolved, *curation_flow.without(c)]


def _said(options: list[Option]) -> list[Option]:
    """Each option with its name and what picking it does."""
    return [o.model_copy(update={"short": o.short or o.label, "effect": o.effect or EFFECTS.get(o.id, "")})
            for o in options]  # fmt: skip


def _exhausted(c: Change, r: StepResult, now: datetime) -> None:
    cause = r.cause or ""
    if c.step.kind == StepKind.CLEANUP:
        c.stop = Stop(
            kind=ErrorKind(cause.split(":")[0]),
            reason=r.reason,
            explanation="The cleanup step kept failing on the same problem, so Delivery stopped trying it again.",
            evidence=r.reason,
            action=f"Resolve {cause}",
            resume="Cleanup succeeds",
            at=now,
        )
        c.outcome = Outcome(exit=Exit.STOP, cause=cause, reason=r.reason, who="you", at=now)
        return
    if c.tests is None and _alternative(c, r, now):
        return
    options = [
        Option(id="revise", label="Change what this Change delivers", next=StepKind.SHAPE),
        Option(id="narrow", label="Deliver less: narrow the scope", next=StepKind.PLAN),
        Option(id="pause", label="Pause this Change", next="pause"),
    ]
    options = _said(curation_flow.options(c) if c.tests else options)  # a test review is never revised or re-planned
    task = next((t.title for t in c.plan.tasks if t.id == c.step.task), "") if c.plan else ""
    split = (b := c.budgets.causes.get(cause)) is not None and b.alternative
    what = f"{task!r}" if task else f"the {c.step.kind} step"
    named = f"task {c.step.task}" if task else what
    text = (  # the product consequence in plain words; the worker's evidence stays in the outcome (#1062)
        f"Delivery could not finish {what} after several tries{', and a smaller plan did not help' if split else ''}."
        + (
            " How should it go on?"
            if c.tests
            else " It goes on only with a smaller or different goal, or after a pause."
        )
    )
    detail = f"{r.reason} keeps failing ({cause})"
    question = Question(
        step=c.step.kind,
        text=text,
        headline=(
            f"Delivery could not finish {named} after several tries: "
            + ("how should the test review go on? " if c.tests else "change what it delivers, deliver less, or pause? ")
            + WAITS
        ),
        parts=[
            Part(label="The work", text=f"Task {c.step.task}: {task}" if task else f"The {c.step.kind} step"),
            *([Part(label="Tried", text="A smaller plan did not help.")] if split else []),
        ],
        details=detail,
        options=options,
        cause=cause,
        subject="product",
    )
    asked = ask(c, question, now)
    if asked and c.outcome:
        c.outcome.reason = f"{text}\n\nDetails: {detail}"


def _alternative(c: Change, r: StepResult, now: datetime) -> bool:
    """Once per cause, re-plan to split the work instead of asking; the planner sees why."""
    b = c.budgets.causes.get(r.cause or "")
    if b is None or b.alternative or kind_of(r.cause) not in SPLITTABLE or c.plan is None:
        return False
    if c.step.kind in {StepKind.SHAPE, StepKind.PLAN}:
        return False
    c.budgets.replans += 1
    c.budgets.causes[r.cause or ""] = b.model_copy(update={"alternative": True})  # the next exhaustion asks
    reason = f"re-plan to split the work after {r.cause} kept failing: {r.reason}"
    c.outcome = Outcome(exit=Exit.BACK, cause=r.cause, reason=reason, at=now)
    enter(c, StepKind.PLAN)
    return True


def _round(c: Change, r: StepResult, now: datetime) -> None:
    """One more shaping, planning or review round; resolving a previous finding starts the rounds again."""
    s, key = c.step, round_key(c)
    if _progress(c, cause_key(ErrorKind.REVIEW, s.kind, key), r.score):
        c.budgets.rounds[key] = 0
    c.budgets.rounds[key] = c.budgets.rounds.get(key, 0) + 1
    c.budgets.loops[key] = c.budgets.loops.get(key, 0) + 1  # what the owner sees; resets nowhere (TD-97)
    if c.budgets.rounds[key] > ROUND_LIMIT and not r.ungated:  # task loops end by TD-208; the owner's Fix it once
        fix = StepKind.BUILD if s.kind == StepKind.REVIEW else s.kind
        doer = "The builder" if fix == StepKind.BUILD else f"The {fix} step"
        options = [
            Option(id="fix", label="Fix the findings", next=fix, short="Fix the findings",
                   effect=f"{doer} works on them again."),
            Option(id="accept", label="Accept as it is", next="done", short="Accept as it is",
                   effect="The work ships with them open."),
        ]  # fmt: skip
        what = "the final review" if key == FINAL else (f"task {s.task}" if s.task else f"the {s.kind}")
        cause = cause_key(ErrorKind.REVIEW, s.kind, key)
        held = [r.fix_task, *r.more_fixes] if s.kind == StepKind.REVIEW and r.fix_task else []
        found = [problem(ln) for t in held for ln in t.detail.splitlines() if ln.startswith("- ")]
        wrong = f" The review says this is still wrong: {some(found)}." if found else ""
        text = (  # what may still be wrong leads, in the reviewer's words (#1168)
            f"Review findings remain on {what} after {ROUND_LIMIT} rounds.{wrong} Accept: the work ships with them "
            f"open. Fix: the builder works on them again.\n\nDetails: {r.reason}"
        )
        part = Part(label="What may still be wrong", text=f"{some(found)}.") if found else None
        q = Question(
            step=s.kind,
            text=text,
            headline=f"Review findings remain on {what} after {ROUND_LIMIT} rounds: fix them or accept them? {WAITS}",
            parts=[part or Part(label="The last round", text=r.reason)],
            details=r.reason if part else "",
            options=options,
            cause=cause,
            repair=held,
            subject="product",
        )
        ask(c, q, now)
    elif s.kind == StepKind.REVIEW:
        go(c, StepKind.BUILD, fix_task(c, r, s.task or FINAL) or s.task)
    else:
        s.attempt += 1


def _stop_repeated(c: Change, r: StepResult, count: int, now: datetime) -> bool:
    if count < STOP_AT or c.step.kind not in COUNTED_STEPS or c.tests is not None:
        return False
    asking.stop_naming(c, r.cause or "", asking.TWICE, r.evidence(), now)
    return True


def retry(c: Change, r: StepResult, now: datetime) -> None:
    """Apply a retry exit: another round, an environment wait, a defect streak or a counted cause.

    Raises:
        ValueError: The retry lacks the cause or repair task its step needs.
    """
    s = c.step
    if s.kind == StepKind.PLAN and r.plan:
        c.plan = r.plan  # the challenged plan: kept for the next round, or accepted as it is
    if r.cause is None:
        if s.kind not in {StepKind.SHAPE, StepKind.PLAN, StepKind.REVIEW}:
            msg = f"{s.kind} retry needs a cause"
            raise ValueError(msg)
        if s.kind == StepKind.REVIEW and s.task is None and r.fix_task is None:
            msg = 'fix_task: empty - final review findings need a repair task, e.g. Task(id="f1", title="fix")'
            raise ValueError(msg)
        _round(c, r, now)
        return
    if kind_of(r.cause) in ENVIRONMENT:
        _environment(c, r, now)
        return
    if r.cause.endswith(f":{WRONG_MODEL}"):
        _wrong_model(c, r, now)
        return
    if kind_of(r.cause) in DEFECT:
        _defect(c, r, now)
        return
    limit = FLAKE_LIMIT if s.kind == StepKind.FOLLOW else RETRY_LIMIT
    count = _count(c, r.cause, now, r.score, r.classified or r.reason)
    if _stop_repeated(c, r, count, now):
        return
    if count > limit:
        _exhausted(c, r, now)
    else:
        s.attempt += 1


def back(c: Change, r: StepResult, now: datetime) -> None:
    """Integrate as progress; other back exits count their cause, not unrelated re-plans.

    Raises:
        ValueError: The back exit has no cause.
    """
    target = r.back_to
    if target == StepKind.BUILD and r.fix_task is not None and r.fix_task.origin == "integration":
        enter(c, target, fix_task(c, r))
        return
    if r.cause is None:
        msg = f"{c.step.kind} back needs a cause"
        raise ValueError(msg)
    if c.tests is not None and target in curation_flow.FIXED:  # never counted, never a re-plan (TD-390)
        curation_flow.stop(c, r.reason or f"it would go back to {target}", r.cause, now)
        return
    count = _count(c, r.cause, now, r.score, r.classified or r.reason)
    if _stop_repeated(c, r, count, now):
        return
    if count > RETRY_LIMIT:
        _exhausted(c, r, now)
        return
    if target == StepKind.PLAN:
        c.budgets.replans += 1
    enter(c, target, fix_task(c, r) if target == StepKind.BUILD else None)
