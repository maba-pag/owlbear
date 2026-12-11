"""Step moves: where a Change goes next, the questions it asks and the tasks it opens (D3 §3.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import approval_tools
from owlbear_delivery_next.change_contracts.evidence import cover
from owlbear_delivery_next.change_contracts.models import Exit, Outcome, Return, Step, StepKind
from owlbear_delivery_next.change_contracts.round_records import FINAL, PLAN
from owlbear_delivery_next.change_flow import asking, repairs

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change, Plan, Question, Report, Task
    from owlbear_delivery_next.change_contracts.round_records import RoundLoop
    from owlbear_delivery_next.change_flow.loop import StepResult


def go(c: Change, kind: StepKind, task: str | None = None, mode: str | None = None) -> None:
    """Make *kind* the Change's current step; leaving planning ends its challenge attempt (TD-190) and its return.

    A rerun of planning keeps the return it plans from.
    """
    if c.step.kind == StepKind.PLAN != kind and (lp := c.loops.get(PLAN)) is not None and not lp.ended:
        lp.ended = "replanned"  # an accepted plan ended it already; any other way out makes the next plan anew
    if not c.step.kind == kind == StepKind.PLAN:
        c.returned = None
    c.step = Step(kind=kind, task=task, mode=mode)


def returned(c: Change, task_id: str | None, report: Report | None = None, amendment: str = "") -> None:
    """Keep the return to planning of the plan task *task_id* descends from, with the plan as it stood.

    A task of another origin, a final-review repair or no task keeps none: that planning plans the whole plan again.
    """
    tasks = {t.id: t for t in c.plan.tasks} if c.plan else {}
    subject = tasks.get(subject_of(c, tasks[task_id])) if task_id in tasks else None
    if subject is None or subject.origin != "plan" or not (report or amendment):
        return
    plan = [t.model_copy(deep=True) for t in tasks.values()]
    version = c.plan.version if c.plan else 0
    c.returned = Return(task=subject.id, plan=plan, report=report, amendment=amendment, version=version)


def enter(c: Change, kind: StepKind, task: str | None = None) -> None:
    """Move to *kind*, keeping the task when the step needs it."""
    s = c.step
    again = kind == s.kind == StepKind.CHECK  # an answer during a check returns to that same check
    keep = task or (s.task if kind == StepKind.BUILD or again else None)
    final = "final" if kind == StepKind.REVIEW and keep is None else None  # a review without a task is final
    go(c, kind, keep, final)


def resume(c: Change) -> None:
    """Resume a paused Change, releasing a pause chosen on cleanup's own decision without waiving an open gate."""
    q = next((q for q in c.questions if c.outcome and q.id == c.outcome.question), None)
    if (
        c.step.kind == StepKind.CLEANUP
        and q
        and q.answer
        and any(o.id == q.answer.option and o.next == "pause" for o in q.options)
    ):
        c.outcome = None
    c.intent.paused_at, c.intent.pause_reason = None, ""


def subject_of(c: Change, task: Task) -> str:
    """The task a review repair descends from, or ``final`` for a final-review repair (TD-208).

    Other repairs of no task, the visual check's and the pre-push hook's, are their own subjects: no loop has them.
    """
    tasks = {t.id: t for t in c.plan.tasks} if c.plan else {}
    seen = {task.id}
    while task.fixes in tasks and task.fixes not in seen:
        task = tasks[task.fixes]
        seen.add(task.id)
    return FINAL if task.fixes == FINAL else task.id


def integration_of(c: Change, task: Task | None) -> Task | None:
    """The integration task a build or its transitive review repair belongs to."""
    subject = subject_of(c, task) if task else None
    return next((t for t in c.plan.tasks if t.id == subject and t.origin == "integration"), None) if c.plan else None


def carry_integrations(c: Change, plan: Plan) -> Plan:
    """Keep unfinished integrations and their repair families when replacing a plan (#1203)."""
    tasks = c.plan.tasks if c.plan else []
    roots = {root.id for t in tasks if not t.done and (root := integration_of(c, t))}
    kept = [t for t in tasks if (root := integration_of(c, t)) and root.id in roots]
    ids = {t.id: f"t{len(plan.tasks) + i}" for i, t in enumerate(kept, 1)}
    carried = [t.model_copy(deep=True, update={"id": ids[t.id], "fixes": ids.get(t.fixes)}) for t in kept]
    return plan.model_copy(update={"tasks": [*plan.tasks, *carried]})


def loop_of(c: Change, task: Task | None) -> RoundLoop | None:
    """The challenge loop a task's work counts in; for no task, the final review's."""
    return c.loops.get(subject_of(c, task) if task else FINAL)


def open_task(c: Change) -> Task | None:
    """The first unfinished plan task, or its first unfinished repair part, which runs before any later task."""
    tasks = c.plan.tasks if c.plan else []
    task = next((t for t in tasks if not t.done), None)
    while task and (part := next((t for t in tasks if t.fixes == task.id and not t.done), None)):
        task = part
    return task


def ask(
    c: Change, question: Question, now: datetime, *, evidence_apart: bool = False, said: str = ""
) -> Question | None:
    """Record *question* from the current step and wait for the owner; None when the gate sent it elsewhere (#1062).

    A new question needs its headline and labelled parts: one without them raises ``ValueError`` naming the field.
    *evidence_apart* marks the outcome of a usage gate whose question holds its evidence in its details; *said*
    states an internal question's problem plainly, for the stop that takes its place (`asking.offered`).
    """
    if errors := question.unshaped():
        msg = f"a question about a Change cannot be recorded without its shape: {'; '.join(errors)}"
        raise ValueError(msg)
    q = asking.offered(
        c, question.model_copy(update={"id": f"q{len(c.questions) + 1}", "step": c.step.kind}), now, said
    )
    if q is None:
        return None
    c.questions.append(q)
    said = q.text.partition(approval_tools.DIFF)[0]  # the status names the request; its panel shows the patch once
    c.outcome = Outcome(
        exit=Exit.ASK, cause=q.cause, reason=said, who="you", question=q.id, evidence_apart=evidence_apart, at=now
    )
    return q


def resolved(c: Change, task_id: str | None) -> set[str]:
    """The passed task and, transitively, each task whose review findings it fixed once all its repair parts pass."""
    tasks = {t.id: t for t in c.plan.tasks} if c.plan else {}
    found: set[str] = set()
    while task_id and task_id not in found:
        found.add(task_id)
        task_id = tasks[task_id].fixes if task_id in tasks else None
        if any(t.fixes == task_id and not t.done and t.id not in found for t in tasks.values()):
            break  # another part of the same repair is still open
    return found


def fix_task(c: Change, r: StepResult, fixes: str | None = None) -> str | None:
    """Add the result's repair task, and the parts of a repair too long for it, to the plan once; return its id.

    A review repair resumes the session that produced the reviewed work, once per session (TD-123).
    """
    if r.fix_task is None or c.plan is None:
        return None
    if any(t.id == r.fix_task.id for t in c.plan.tasks):
        return r.fix_task.id  # an unfinished task already in the plan is resumed, not duplicated
    lineage = repairs.lineage(c, fixes, r.fix_task.origin)
    c.plan.tasks += [t.model_copy(update=lineage) for t in [r.fix_task, *r.more_fixes]]
    cover(c)
    return r.fix_task.id
