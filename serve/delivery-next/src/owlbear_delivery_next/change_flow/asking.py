"""One gate for every question recorded after brief approval (#1062, #1064; D-01M776YT24FGD86TMX9T682EHT).

After approval the owner is asked only what changes what he gets and what a decision reserves for him;
a question about Delivery's own problem (``subject="internal"``) stops the step with the whole evidence. One cause
reaches him at most twice; its second question names the answer that did not resolve it, and its third goes the
internal way. A cause is a question's root: the question a worker's re-ask follows, else its engine cause (a
read-back of typed commands is part of the question it reads back), else the question itself. CI inventory counts
across workflow digests; missing tools count by the stopped check/task, never by the worker's description.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.failures import cause_key, kind_of
from owlbear_delivery_next.change_contracts.models import PARTS, ErrorKind, Exit, Outcome, Part, StepKind, Stop

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change, Question
    from owlbear_delivery_next.change_flow.loop import StepResult

READ_BACK = "-typed-"  # the cause infix of a project-check read-back (``project_checks``): never a question of its own
LIMIT = 2  # questions one cause may put to the owner
RERUN = "Run the step again"
TWICE = "The same problem stopped this step twice"  # a repeated failure's lead (``budgets``)
UNRESOLVED = "Delivery could not resolve this by itself"  # the lead of a stop that takes a question's place
PAUSE_OR_ABANDON = "Pause or abandon the Change"
TERMINAL = frozenset({"pause", "abandon"})
DECLARED = "gate:follow:declared-"
TOOLS = "missing-tool:"


def inventory_stop(c: Change) -> bool:
    """An exhausted inventory allowance on a merge step; unchanged retry cannot help."""
    return bool(
        c.stop
        and c.outcome
        and c.outcome.exit == Exit.STOP
        and c.step.kind in {StepKind.FOLLOW, StepKind.MERGE}
        and (c.outcome.cause or "").startswith(DECLARED)
        and c.stop.kind == ErrorKind.GATE
        and len(_counted(c, DECLARED.rstrip("-"))) >= LIMIT
        and "It reached you twice already (" in c.stop.reason
    )


def root(q: Question) -> str:
    """The cause *q* asks about, as the limit counts it."""
    key = q.follows or (q.cause or "").split(READ_BACK, 1)[0] or q.id
    return DECLARED.rstrip("-") if key.startswith(DECLARED) else key


def _tool_root(c: Change) -> str:
    s = c.step
    generation = f"plan-{c.plan.version}" if c.plan else f"brief-{c.brief.version}"
    context = s.task or s.mode or "step"
    if s.kind != "check":
        context = f"{generation}:{context}" if s.kind != "plan" else f"brief-{c.brief.version}"
    return f"{TOOLS}{s.kind}:{context}"


def scoped(c: Change, result: StepResult) -> StepResult:
    """Bind a missing report's marker to the engine-owned check/task before stopping."""
    if result.root != f"{TOOLS}{c.step.kind}":
        return result
    key = _tool_root(c)
    cause = cause_key(ErrorKind(kind_of(result.cause or "")), c.step.kind, key)
    question = result.question
    if question is not None:
        question = question.model_copy(update={"cause": cause, "follows": key})
    return result.model_copy(update={"cause": cause, "root": key, "question": question})


def _counted(c: Change, key: str) -> list[Question]:
    return [q for q in c.questions if root(q) == key and READ_BACK not in (q.cause or "")]


def offered(c: Change, q: Question, now: datetime, said: str = "") -> Question | None:
    """The question to record, with its preface on a cause's second question; None when it went elsewhere.

    *said* states the problem of an internal question plainly, for the stop that takes its place.
    """
    if c.brief.approved_version is None or READ_BACK in (q.cause or "") or _terminal(q):
        return q
    if q.subject == "internal":
        why = said or f"{UNRESOLVED}, so it stopped this step instead of asking you."
        stopped(c, q.cause or "", details(UNRESOLVED, q.text), (why, _facts(q)), now)
        return None
    key = root(q)
    earlier = _counted(c, key)
    if len(earlier) >= LIMIT:
        twice = ", ".join(x.id for x in earlier)
        said = f"{q.text}\n\nIt reached you twice already ({twice}). Delivery stops this step."
        cause = q.cause or cause_key(ErrorKind.PROJECT_ENV, c.step.kind, f"question-{key}")
        why = f"This problem reached you twice already ({twice}) and is not resolved, so Delivery stopped this step."
        stopped(c, cause, details(UNRESOLVED, said), (why, _facts(q)), now)
        return None
    if earlier and q.cause:  # a worker's re-ask says itself why (worker_questions.admitted)
        previous = earlier[-1]
        changed = ""
        if (q.cause or "").startswith(DECLARED) and q.cause != previous.cause:
            changed = (
                f" The workflow evidence changed from {(previous.cause or '').removeprefix(DECLARED)} "
                f"to {q.cause.removeprefix(DECLARED)}; the merge-check basis needs approval again."
            )
        said = f"{_led(previous)}{changed}"
        update: dict[str, object] = {"text": f"{said}\n\n{q.text}"}
        if q.headline and len(q.parts) < PARTS:
            update["parts"] = [*q.parts, Part(label="Your earlier answer", text=said)]
        elif q.headline:
            update["details"] = f"{said}\n\n{q.details}".strip()
        return q.model_copy(update=update)
    return q


def _terminal(q: Question) -> bool:
    """Only pause or abandon: how the Change ends is his alone, so no stop may take the question's place."""
    return bool(q.options) and all(o.next in TERMINAL for o in q.options)


def failed(prev: Question) -> str:
    """The second question's opening: which of the owner's answers did not resolve the cause."""
    a = prev.answer
    label = next((o.label for o in prev.options if a and o.id == a.option), "") if a else ""
    said = label or (a.text if a else "") or "no answer yet"
    return f"Your answer to {prev.id} ({said}) did not resolve this:"


def _led(prev: Question) -> str:
    """An engine cause's second question: what the owner's first answer led to."""
    a = prev.answer
    label = next((o.label for o in prev.options if a and o.id == a.option), "") if a else ""
    said = label or (a.text if a else "")
    if not said:
        return f"{prev.id} asked this before and got no answer; the same problem stopped the work again."
    if prev.effect_observed_at:
        return f'You answered {prev.id} with "{said}". Delivery did that, and the same problem came back.'
    return f'You answered {prev.id} with "{said}", but the same problem stopped the work again.'


def sentence(text: str) -> str:
    """*text* as one sentence: capitalised, with its closing stop."""
    text = text.strip()
    return f"{text[:1].upper()}{text[1:]}{'' if text.endswith(('.', '!', '?')) else '.'}" if text else ""


def _facts(q: Question) -> str:
    """The facts of *q*, which a stop takes the place of: its labelled parts and details, never its request."""
    if not q.headline:
        return q.text
    return "\n\n".join(filter(None, [*(f"{p.label}: {p.text}" for p in q.parts), q.details.strip()]))


def details(lead: str, detail: str) -> str:
    """A stop's whole reason: the plain *lead* first and the whole evidence after it."""
    return f"{lead}.\n\nDetails: {detail}"


def naming(lead: str, detail: str) -> tuple[str, str]:
    """Where *lead* is generic: the explanation adds *detail*'s first line, the actual blocker; the rest is evidence."""
    first, _, rest = detail.strip().partition("\n")
    return sentence(f"{lead}: {first}" if first else lead), rest.strip()


def stop(c: Change, cause: str, reason: str, detail: str, now: datetime) -> None:
    """Stop the step for the owner's rerun, the plain reason first and the whole evidence after it.

    *reason* is the stop's explanation and *detail* its evidence.
    """
    stopped(c, cause, details(reason, detail), (sentence(reason), detail), now)


def stop_naming(c: Change, cause: str, lead: str, detail: str, now: datetime) -> None:
    """Stop as `stop` does where *lead* is generic, its explanation naming the blocker (`naming`)."""
    stopped(c, cause, details(lead, detail), naming(lead, detail), now)


def shows(stop: Stop, text: str) -> None:
    """Keep *text*, which the stop's step logged whole apart from its reason, as one *stop* shows already.

    Only a stop holding its explanation apart keeps it, and only where each of its lines is in that explanation or the
    evidence: Recent activity then names that entry without it. Any other text stays whole there.
    """
    shown = f"{stop.explanation}\n{stop.evidence}".casefold()
    lines = [ln.strip().casefold() for ln in text.splitlines() if ln.strip()]
    kept = {stop.reason.strip(), *stop.logged}
    if stop.explanation and lines and text.strip() not in kept and all(ln in shown for ln in lines):
        stop.logged.append(text.strip())


def stopped(c: Change, cause: str, said: str, told: tuple[str, str], now: datetime) -> None:
    """Stop the step for the owner's rerun: its whole reason is *said*, *told* its explanation and evidence apart."""
    """Record the stop whose whole reason is *said*, with *told*'s explanation and evidence apart."""
    kind = kind_of(cause)
    error = ErrorKind(kind) if kind in {e.value for e in ErrorKind} else ErrorKind.STATE
    c.stop = Stop(
        kind=error,
        reason=said,
        explanation=told[0],
        evidence=told[1],
        action=RERUN,
        resume="the step runs again",
        at=now,
    )
    c.outcome = Outcome(exit=Exit.STOP, cause=cause, reason=said, who="you", at=now)
    if inventory_stop(c):
        c.stop.action = PAUSE_OR_ABANDON
        c.stop.resume = "The Change is paused or abandoned"
