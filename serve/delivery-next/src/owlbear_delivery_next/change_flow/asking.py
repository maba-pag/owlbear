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
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, Outcome, StepKind, Stop
from owlbear_delivery_next.local_system import codebase

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change, Question
    from owlbear_delivery_next.change_flow.loop import StepResult

READ_BACK = "-typed-"  # the cause infix of a project-check read-back (``project_checks``): never a question of its own
LIMIT = 2  # questions one cause may put to the owner
RERUN = "Run the step again"
PAUSE_OR_ABANDON = "Pause or abandon the Change"
TERMINAL = frozenset({"pause", "abandon"})
DECLARED = "gate:follow:declared-"
TOOLS = "missing-tool:"
LEGACY_INVENTORIES = frozenset(
    f"{opening}{changed}. It waits for the checks GitHub requires, for every check that starts on the pull request, "
    "and for those it could read: none it could read. Merge on that basis?"
    for opening in (
        "Delivery read the names of the checks this project's CI runs before a merge",
        "Delivery could not read the names of every check this project's CI runs before a merge",
    )
    for changed in ("", " (the CI check-detection evidence changed)")
)


def legacy_inventory(q: Question) -> bool:
    """The complete old engine proposal and its still-effective explicit yes, not an arbitrary suffix."""
    return bool(
        (q.cause or "").startswith(DECLARED)
        and q.answer
        and q.answer.option == "yes"
        and q.answer.superseded_at is None
        and q.text.rsplit("\n\n", 1)[-1] in LEGACY_INVENTORIES
    )


def inventory_stop(c: Change) -> bool:
    """An exhausted inventory allowance on a merge step; unchanged retry cannot help."""
    return bool(
        c.stop
        and c.outcome
        and c.outcome.exit == Exit.STOP
        and c.step.kind in {StepKind.FOLLOW, StepKind.MERGE}
        and (c.outcome.cause or "").startswith(DECLARED)
        and c.stop.kind == ErrorKind.GATE
        and c.repairs.current is None
        and len(_counted(c, DECLARED.rstrip("-"))) >= LIMIT
        and "It reached you twice already (" in c.stop.reason
    )


MERGE_BASIS = 1342
FIXED = (MERGE_BASIS,)


def historical_repair_stop(c: Change) -> bool:
    """Whether this stop belongs to a completed repair saved by an earlier release."""
    if not (c.stop and c.outcome and c.outcome.exit == Exit.STOP) or c.stop.action == RERUN or c.repairs.current:
        return False
    r = next((r for r in reversed(c.repairs.done) if r.cause == c.outcome.cause), None)
    return bool(r and r.phase in {"stopped", "applied"} and c.stop.kind == kind_of(r.cause))


def inventory_remedy(c: Change) -> bool:
    """Only the old inventory stop can continue on the corrected merge-check basis."""
    q = next((q for q in reversed(c.questions) if (q.cause or "").startswith(DECLARED) and q.answer), None)
    if not inventory_stop(c) or q is None or c.stop is None or c.outcome is None:
        return False
    expected = ", ".join(q.id for q in c.questions if root(q) == DECLARED.rstrip("-"))
    return bool(
        legacy_inventory(q)
        and q.ci_basis is None
        and q.cause == c.outcome.cause
        and c.stop.action == RERUN
        and c.stop.resume == "the step runs again"
        and c.stop.reason.startswith("Delivery could not resolve this by itself.\n\nDetails: ")
        and c.stop.reason.endswith(f"It reached you twice already ({expected}): Delivery handles it now.")
        and not any(r.step in {StepKind.FOLLOW, StepKind.MERGE} for r in c.repairs.done)
        and MERGE_BASIS in FIXED
        and MERGE_BASIS not in (c.stop.fixed_defects or [])
        and not (
            c.finished_at
            or c.intent.abandoned_at
            or c.pending_child
            or c.pending_question
            or c.blocked
            or c.amending
            or c.queue
        )
        and all(q.answer is not None for q in c.questions)
    )


def root(q: Question) -> str:
    """The cause *q* asks about, as the limit counts it."""
    key = q.follows or (q.cause or "").split(READ_BACK, 1)[0] or q.id
    return DECLARED.rstrip("-") if key.startswith(DECLARED) else key


def _legacy_tool(cause: str) -> str:
    """Old missing reports kept the step but not which check/task they stopped."""
    kind, _, rest = cause.partition(":")
    step, _, subject = rest.partition(":")
    return step if kind in {"scope", "project-env"} and subject.startswith(("tool-", "check-")) else ""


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
    step = key.removeprefix(TOOLS).partition(":")[0] if key.startswith(TOOLS) else ""
    return [
        x
        for x in c.questions
        if (root(x) == key or (step and not x.follows.startswith(TOOLS) and _legacy_tool(x.cause or "") == step))
        and READ_BACK not in (x.cause or "")
    ]


def offered(c: Change, q: Question, now: datetime) -> Question | None:
    """The question to record, with its preface on a cause's second question; None when it went elsewhere."""
    if c.brief.approved_version is None or READ_BACK in (q.cause or "") or _terminal(q):
        return q
    if _legacy_tool(q.cause or "") and not q.follows.startswith(TOOLS):
        q = q.model_copy(update={"follows": _tool_root(c)})
    if q.subject == "internal":
        stop(c, q.cause or "", "Delivery could not resolve this by itself", q.text, now)
        return None
    key = root(q)
    earlier = _counted(c, key)
    if len(earlier) >= LIMIT:
        twice = ", ".join(x.id for x in earlier)
        said = f"{q.text}\n\nIt reached you twice already ({twice}). Delivery stops this step."
        if any(_legacy_tool(x.cause or "") for x in earlier):
            said += " Earlier tooling questions did not save their check/task identity; their allowance is kept."
        cause = q.cause or cause_key(ErrorKind.PROJECT_ENV, c.step.kind, f"question-{key}")
        stop(c, cause, "Delivery could not resolve this by itself", said, now)
        return None
    if earlier and q.cause:  # a worker's re-ask says itself why (worker_questions.admitted)
        previous = earlier[-1]
        changed = ""
        if (q.cause or "").startswith(DECLARED) and q.cause != previous.cause:
            changed = (
                f" The workflow evidence changed from {(previous.cause or '').removeprefix(DECLARED)} "
                f"to {q.cause.removeprefix(DECLARED)}; the merge-check basis needs approval again."
            )
        return q.model_copy(update={"text": f"{_led(previous)}{changed}\n\n{q.text}"})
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


def stop(c: Change, cause: str, reason: str, detail: str, now: datetime) -> None:
    """Stop the step for the owner's rerun, the plain reason first and the whole evidence after it."""
    kind = kind_of(cause)
    said = f"{reason}.\n\nDetails: {detail}"
    error = ErrorKind(kind) if kind in {e.value for e in ErrorKind} else ErrorKind.STATE
    c.stop = Stop(
        kind=error,
        reason=said,
        action=RERUN,
        resume="the step runs again",
        at=now,
        runtime=codebase.release(),
        fixed_defects=list(FIXED),
    )
    c.outcome = Outcome(exit=Exit.STOP, cause=cause, reason=said, who="you", at=now)
    if inventory_stop(c):
        c.stop.action = PAUSE_OR_ABANDON
        c.stop.resume = "An applicable Delivery fix is installed, or the Change is paused or abandoned"
