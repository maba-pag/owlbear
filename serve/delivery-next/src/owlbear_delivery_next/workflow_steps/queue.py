"""Merging through a GitHub merge queue (TD-226): enqueue once, follow, handle removals, leave before moving on.

GitHub's queue state is read on every pass and never stored (DR5): ``Change.queue`` is Delivery's own attempt and
``Change.queue_seen`` the last removal it handled. Live facts (2026-10-17, porsche-code/brief-layover): an entry's
head commit is the merge group's commit once it is built; a removal's ``before`` is that group's commit; the
reasons seen were ``merged``, ``failed_checks``, ``checks_timed_out`` and ``manual``; a second enqueue is refused
as "already in the queue" and a stale expected head is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.merge_records import QUEUE_UNSEEN
from owlbear_delivery_next.change_contracts.models import (
    ErrorKind,
    Exit,
    Option,
    Part,
    QueueClaim,
    Score,
    StepKind,
    Waiting,
)
from owlbear_delivery_next.change_flow import delivery_target
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.github.provider import SUCCESS, EnqueueStatus, ProviderError
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.settings.config import SettingsUnset
from owlbear_delivery_next.state_store import github_writer
from owlbear_delivery_next.workflow_steps import engine

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.github.provider import Provider, PullRequest, QueueEvent, QueueState, Rules
    from owlbear_delivery_next.state_store.store import Store
    from owlbear_delivery_next.workflow_steps.engine import Ctx

    type Gate = Callable[[Ctx, Change, PullRequest, Rules], tuple[Change, StepResult | None]]
    type Leave = Callable[[Change, Change], Change | None]

M = StepKind.MERGE
QUIET = 3  # passes without evidence of an enqueue before the owner is asked
UNSEEN = QUEUE_UNSEEN
TIMED_OUT = cause_key(ErrorKind.GATE, M, "queue-timed-out")
REMOVED = cause_key(ErrorKind.GATE, M, "queue-removed")
AGAIN = Option(
    id="again",
    label="Yes: put it back in the queue",
    next=M,
    short="Yes: put it back in the queue",
    effect="Delivery puts the pull request back in the merge queue and follows it until it merges.",
)
ASK_AGAIN = Option(
    id="again",
    label="Yes: ask GitHub again",
    next=M,
    short="Yes: ask GitHub again",
    effect="Delivery asks GitHub once more to put the pull request in the merge queue.",
)
PAUSE = engine.PAUSE
PAUSE_UNSEEN = PAUSE.model_copy(  # an earlier request may still land in the queue
    update={
        "effect": "The Change pauses; if the pull request has appeared in the merge queue by then, Delivery tries to "
        "take it out first."
    }
)


def _seen(c: Change, q: QueueState) -> None:
    """Count every removal GitHub shows now as handled: a confirmed exit or a new attempt starts from here."""
    if q.removed:
        c.queue_seen = q.removed.id


def _owner_cleared(c: Change, now: datetime) -> None:
    """The owner's "enqueue again" ends an attempt that never showed up."""
    for q in c.questions:
        if q.cause == UNSEEN and q.answer and q.answer.option == AGAIN.id and not q.effect_observed_at:
            c.queue, q.effect_observed_at = None, now


def _merged(ctx: Ctx, c: Change, pr: PullRequest) -> StepResult:
    done = ctx.gh.read_pull_request(ctx.repository, pr.number)
    if held := engine.landed(ctx, c, done):
        return held
    sha = done.merge_commit_sha or ""
    ctx.log(c.slug, "merged", pr=pr.number, head=pr.head_sha, sha=sha, method="queue")
    return StepResult(exit=Exit.DONE, reason=f"merged PR #{pr.number} through the merge queue as {sha[:7]}")


def _group_fix(ctx: Ctx, c: Change, pr: PullRequest, r: QueueEvent) -> StepResult:
    """A fix task with the failing job's log of the very group this removal ended (bound by its commit)."""
    try:
        runs = ctx.gh.group_runs(ctx.repository, r.before) if r.before else ()
        failed = [x for x in runs if x.conclusion and x.conclusion not in SUCCESS]
        log = ctx.gh.group_log(ctx.repository, failed[0].id) if failed else ""
    except ProviderError:
        failed, log = [], ""
    group = f"group {r.before[:7]}" if r.before else "a group"
    where = f"PR #{pr.number} merged with {c.names.target} and any PRs queued ahead ({group})"
    detail = f"The merge queue's required checks failed on {where}.\n{log}"
    if not log:
        detail = f"The merge queue's required checks failed on {where}; the failing run could not be read."
    fix = engine.task(c, "Fix the check that failed in the merge queue", "ci", detail)
    result = engine.back(ErrorKind.CHECKS, M, "merge-queue", "fixing the merge queue's failed checks", fix)
    names = sorted({x.name or "merge-queue" for x in failed}) or ["merge-queue"]
    return result.model_copy(update={"score": Score(failing=len(names), findings=names)})  # fewer is progress


def _removed(ctx: Ctx, c: Change, pr: PullRequest, r: QueueEvent) -> StepResult:
    """One removal, handled once: ``queue_seen`` advances in the write that records this step's result."""
    ctx.log(c.slug, "queue-removed", pr=pr.number, reason=r.reason, group=r.before, actor=r.actor)
    if r.reason == "failed_checks":
        result = _group_fix(ctx, c, pr, r)
    elif r.reason == "checks_timed_out":  # Delivery's own problem: no question, a stop (#1168)
        said = (
            "The merge queue dropped this Change's pull request because its required checks never reported there. "
            "Most likely this project's CI does not run for the merge queue (a workflow without `merge_group:`). "
            "Once it does, run the step again"
        )
        result = engine.blocked(TIMED_OUT, said, f"PR #{pr.number}, merge group {(r.before or 'unknown')[:7]}", ctx.now)
    elif "conflict" in r.reason:
        result = engine.integrate(c, M, f"origin/{c.names.target}")
    else:
        who = f" by {r.actor}" if r.actor else ""
        why = "" if r.reason in {"", "manual"} else f" (GitHub's reason: {r.reason})"
        text = (
            f"This Change's pull request was taken out of the merge queue{who}{why}. "
            "Put it back in the queue so it merges?"
        )
        headline = (
            "Put this Change's pull request back in the merge queue so it merges? It was taken out of the queue, "
            "and nothing merges until you answer."
        )
        removed = f"Pull request #{pr.number} was taken out of the merge queue{who}{why}."
        result = engine.ask(
            M,
            engine.Wording(text, headline, [Part(label="Taken out", text=removed)], ""),
            REMOVED,
            [AGAIN, PAUSE],
            subject="reserved",
        )
    c.queue, c.queue_seen = None, r.id
    return result


def _wake(ctx: Ctx) -> datetime | None:
    """When an uncertain withdrawal is looked at again: the poll interval when it is set, else the next pass."""
    try:
        return ctx.poll()
    except SettingsUnset:  # no interval is invented; the removal is still uncertain, so the barrier holds
        return None


def _withdraw(ctx: Ctx, c: Change, pr: PullRequest) -> StepResult | None:
    """Take the PR out of the queue and read it back; None once GitHub shows it out, else the answer to return."""
    try:
        ctx.gh.dequeue(pr)
        q = ctx.gh.read_queue(ctx.repository, pr.number)
    except ProviderError as exc:
        return engine.pending(Waiting.GITHUB, f"taking PR #{pr.number} out of the merge queue ({exc})", _wake(ctx))
    if q.merged:
        return _merged(ctx, c, pr)
    if q.entry is not None:
        return engine.pending(Waiting.GITHUB, f"taking PR #{pr.number} out of the merge queue", _wake(ctx))
    c.queue = None
    _seen(c, q)
    return None


def _leave(ctx: Ctx, c: Change, pr: PullRequest, held: StepResult) -> tuple[Change, StepResult]:
    """A gate that fails while the PR is queued takes it out first, then routes as the gate says."""
    if (result := _withdraw(ctx, c, pr)) is not None:
        return c, result
    ctx.log(c.slug, "queue-left", pr=pr.number, reason=held.reason)
    return c, held


def _unset_left(ctx: Ctx, c: Change, pr: PullRequest, reason: str) -> tuple[Change, StepResult] | None:
    """A missing setting for a queued PR: its removal is confirmed first; None once out and the question may escape."""
    if (result := _withdraw(ctx, c, pr)) is not None:
        return c, result
    ctx.log(c.slug, "queue-left", pr=pr.number, reason=reason)
    ctx.store.write(ctx.lock, c)  # the runner re-reads the Change to ask, so the cleared claim must land first
    return None


def hold(ctx: Ctx, c: Change, held: StepResult) -> tuple[Change, StepResult]:
    """A question the merge step asks before reading the queue (a rules change): a queued PR is taken out first."""
    pr = ctx.gh.read_pull_request(ctx.repository, c.names.pr or 0)
    q = ctx.gh.read_queue(ctx.repository, pr.number)
    if q.merged:
        return c, _merged(ctx, c, pr)
    return (c, held) if q.entry is None else _leave(ctx, c, pr, held)


def _enqueue(ctx: Ctx, c: Change, pr: PullRequest, q: QueueState) -> StepResult:
    """Write the claim, then send once; only a definite answer settles it (``expectedHeadOid`` guards the head)."""
    wake = ctx.poll()  # a missing interval is asked before any claim or send, so nothing is queued meanwhile
    c.queue = QueueClaim(head=pr.head_sha, at=ctx.now)
    _seen(c, q)
    ctx.store.write(ctx.lock, c)  # the claim outlives a crash between the send and the step's own write
    result = ctx.gh.enqueue(pr, pr.head_sha)
    ctx.log(c.slug, "merge-enqueue", pr=pr.number, head=pr.head_sha, status=result.status, message=result.message)
    message = result.message or ""
    if result.status == EnqueueStatus.ENQUEUED or "already in the queue" in message:
        c.queue.settled, c.queue.queued_at = True, result.queued_at  # a refusal's entry binds on the next read
        return engine.pending(Waiting.GITHUB, f"PR #{pr.number} added to the merge queue", wake)
    if result.status == EnqueueStatus.UNKNOWN:
        return engine.pending(Waiting.GITHUB, f"waiting for GitHub to show PR #{pr.number} queued", wake)
    c.queue = None
    if "head oid does not match" in message:
        cause = cause_key(ErrorKind.CONFLICT, M, "head")
        return StepResult(exit=Exit.RETRY, cause=cause, reason="the PR head changed since the gate")
    text = f"add PR #{pr.number} to the merge queue in GitHub: {message}"
    return engine.pending(Waiting.OWNER_ACTION, text, None, who="you")


def _relevant(c: Change, q: QueueState) -> QueueEvent | None:
    """A removal of this attempt not handled yet: after the added event GitHub timed as this attempt's entry."""
    r, a, claim = q.removed, q.added, c.queue
    if claim is None or claim.queued_at is None or r is None or a is None:
        return None  # an attempt not bound to its entry yet has no removal of its own
    if r.id == c.queue_seen or r.reason == "merged" or a.at != claim.queued_at:
        return None
    return r if q.removed_last else None


def _queued(  # noqa: PLR0913, PLR0917 - the merge step's own inputs and this pass's read
    ctx: Ctx, c: Change, pr: PullRequest, rules: Rules, gate: Gate, q: QueueState
) -> tuple[Change, StepResult]:
    """The PR is queued: adopt a person's entry, keep gating, and take it out when a gate fails (design §3.3)."""
    e = q.entry
    if c.queue is None:  # a person enqueued it: Delivery follows it under the same gate
        c.queue = QueueClaim(head=pr.head_sha, at=ctx.now, settled=True, adopted=True)
        ctx.log(c.slug, "queue-adopted", pr=pr.number, head=pr.head_sha)
    c.queue.settled, c.queue.quiet = True, 0
    if e is not None and c.queue.queued_at != e.enqueued_at:  # the PR's one entry binds the attempt
        if c.queue.queued_at is not None:  # removed and enqueued again between two passes: follow the new entry
            ctx.log(
                c.slug, "queue-rebound", pr=pr.number, old=c.queue.queued_at.isoformat(), new=e.enqueued_at.isoformat()
            )
        c.queue.queued_at = e.enqueued_at
    try:
        c, held = gate(ctx, c, pr, rules)
    except SettingsUnset:  # the owner is asked next, so GitHub must not merge the PR meanwhile
        if (done := _unset_left(ctx, c, pr, "merge method unset")) is not None:
            return done
        raise
    if held is not None:
        return _leave(ctx, c, pr, held)
    where = f"position {e.position}, {e.state.lower().replace('_', ' ')}" if e else "queued"
    try:
        wake = ctx.poll()
    except SettingsUnset:  # the same rule for the poll interval: the PR is withdrawn before the owner is asked
        if (done := _unset_left(ctx, c, pr, "ci poll interval unset")) is not None:
            return done
        raise
    return c, engine.pending(Waiting.GITHUB, f"PR #{pr.number} in the merge queue: {where}", wake)


def _untraced(ctx: Ctx, c: Change, pr: PullRequest) -> StepResult:
    """An attempt GitHub shows no trace of yet: never sent again without the owner."""
    claim = c.queue
    if claim is not None:
        claim.quiet += 1
        if claim.quiet >= QUIET:
            text = (
                "Delivery asked GitHub to put this Change's pull request in the merge queue, but GitHub does not "
                "show it there. Ask GitHub again? If the first request arrived after all, GitHub refuses the second, "
                "so nothing merges twice."
            )
            headline = (
                "Ask GitHub again to put this Change's pull request in the merge queue? GitHub does not show it "
                "there, so Delivery sends no second request until you answer."
            )
            parts = [
                Part(
                    label="What Delivery saw",
                    text=f"Delivery asked GitHub to queue pull request #{pr.number}, but GitHub still does not show "
                    f"it in the merge queue after {claim.quiet} looks.",
                ),
                Part(
                    label="Why asking again is safe",
                    text="If the first request arrived after all, GitHub refuses the second, so nothing merges twice.",
                ),
            ]
            return engine.ask(
                M, engine.Wording(text, headline, parts, ""), UNSEEN, [ASK_AGAIN, PAUSE_UNSEEN], subject="reserved"
            )
    return engine.pending(Waiting.GITHUB, f"waiting for GitHub to show PR #{pr.number} queued", _wake(ctx))


def _locked(ctx: Ctx, c: Change, pr: PullRequest, rules: Rules, gate: Gate) -> tuple[Change, StepResult]:
    """Under the target's merge lock everything is read and gated again; only then is the PR enqueued."""
    with ctx.store.merge_lock(c.names.target) as locked:
        if not locked:
            text = f"another Change is merging into {c.names.target}"
            return c, engine.pending(Waiting.GITHUB, text, ctx.poll(), who="delivery")
        pr = ctx.gh.read_pull_request(ctx.repository, pr.number)
        if pr.merged:
            return c, _merged(ctx, c, pr)
        c, held = gate(ctx, c, pr, rules)
        if held is not None:
            return c, held
        q = ctx.gh.read_queue(ctx.repository, pr.number)
        if q.merged:
            return c, _merged(ctx, c, pr)
        if q.entry is not None:  # queued meanwhile by someone else: follow it, never send a second time
            return _queued(ctx, c, pr, rules, gate, q)
        return c, _enqueue(ctx, c, pr, q)


def run(ctx: Ctx, c: Change, pr: PullRequest, rules: Rules, gate: Gate) -> tuple[Change, StepResult]:  # noqa: PLR0911
    """One pass of the merge step on a queue-required target (design §3.4)."""
    q = ctx.gh.read_queue(ctx.repository, pr.number)
    if q.merged:
        return c, _merged(ctx, c, pr)
    if (r := _relevant(c, q)) is not None:  # before the owner's "again": a removal's repair comes first
        if q.entry is not None:  # removed after this attempt, yet queued: GitHub's reads disagree for now
            return c, engine.pending(Waiting.GITHUB, f"reading PR #{pr.number}'s merge queue again", _wake(ctx))
        return c, _removed(ctx, c, pr, r)
    _owner_cleared(c, ctx.now)
    if q.entry is not None:
        return _queued(ctx, c, pr, rules, gate, q)
    if c.queue is not None:
        return c, _untraced(ctx, c, pr)
    c, held = gate(ctx, c, pr, rules)
    if held is not None:
        return c, held
    return _locked(ctx, c, pr, rules, gate)


def leaving(before: Change, after: Change) -> bool:
    """Whether folding the inbox moves a Change off its merge step, pauses it, abandons it or amends its brief."""
    if before.step.kind != M:
        return False
    paused = after.intent.paused_at is not None and before.intent.paused_at is None
    abandoned = after.intent.abandoned_at is not None and before.intent.abandoned_at is None
    amended = after.amending is not None and before.amending is None  # TD-185: never merged while it runs
    objected = {(a.id, a.objected_at) for a in after.amendments if a.objected_at} - {
        (a.id, a.objected_at) for a in before.amendments if a.objected_at
    }  # a later objection to the same amendment too
    return after.step.kind != M or paused or abandoned or amended or bool(objected)


def _resolved(before: Change, after: Change) -> bool:
    """The owner chose, in this fold, how an untraced attempt goes on; a restart's retirement is no choice."""
    open_ids = {q.id for q in before.questions if q.cause == UNSEEN and q.answer is None}
    chosen = {AGAIN.id, PAUSE.id}
    return any(q.id in open_ids and q.answer is not None and q.answer.option in chosen for q in after.questions)


def _terminal_leave(before: Change, after: Change, pr: PullRequest, repository: str) -> Change | None:
    """A queue merge releases its local claim only after validating the intended or explicitly abandoned outcome."""
    if not pr.merged:
        return None
    if delivery_target.mismatch(before, pr, repository):
        if after.intent.abandoned_at and after.step.kind == StepKind.CLEANUP and after.step.mode == "abandon":
            after.queue = None
            return after
        return after if delivery_target.held(after) else None
    return after if after.step.kind == StepKind.CLEANUP and after.step.mode != "abandon" else None


def barrier(store: Store, repo: Path) -> Leave:
    """The pre-fold step both fold callers use: a queued PR is taken out before an action leaves the merge step.

    Returns the folded Change to write, or None to keep the inbox items waiting for the next pass. An attempt
    ends only by a removal after it, a dequeue read back, the merge, or the owner's answer (design §3.4).
    """

    def leave(before: Change, after: Change) -> Change | None:  # noqa: PLR0911 - one exit per observation
        if not before.names.pr:
            return after
        prof = store.read_profile()
        queued = before.queue is not None or bool(prof and profile.value(prof, profile.QUEUE) == "yes")
        if not (queued and leaving(before, after) and prof):
            return after
        gh: Provider = profile.provider(prof, repo, github_writer.of(store, repo))
        repository = profile.value(prof, profile.REPO)
        try:
            q = gh.read_queue(repository, before.names.pr)
            if q.merged:  # the action waits until the fold itself observes the merge and ends the Change
                return _terminal_leave(before, after, gh.read_pull_request(repository, before.names.pr), repository)
            if q.entry is None:
                if before.queue is not None and _relevant(before, q) is None and not _resolved(before, after):
                    return None  # an attempt without a trace may still appear in the queue
                after.queue = None
                _seen(after, q)
                return after
            gh.dequeue(gh.read_pull_request(repository, before.names.pr))
            q = gh.read_queue(repository, before.names.pr)
        except ProviderError, SettingsUnset:  # an unset account holds the items, as unreachable GitHub does
            return None
        if q.entry is not None or q.merged:
            return None
        after.queue = None
        _seen(after, q)
        return after

    return leave
