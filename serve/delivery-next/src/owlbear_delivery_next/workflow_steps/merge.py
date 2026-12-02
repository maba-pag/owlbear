"""Merge: an automatic gate at the exact PR head, re-checked under a per-target lock, then a guarded merge (TD-15)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import evidence, owner_look
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, Part, StepKind, Waiting
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.github import merge_offer
from owlbear_delivery_next.github.merge_offer import Block
from owlbear_delivery_next.github.provider import MergeMethod, MergeRequest, MergeStatus, Refusal
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.settings.config import pref
from owlbear_delivery_next.workflow_steps import check, engine, follow, publish, queue, visual

if TYPE_CHECKING:
    from collections.abc import Sequence

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.github.merge_offer import Decision
    from owlbear_delivery_next.github.provider import CiState, MergeResult, PullRequest, Rules
    from owlbear_delivery_next.workflow_steps.engine import Ctx

M = StepKind.MERGE
_ASSISTED = {Block.RULES_UNKNOWN, Block.NO_PERMISSION, Block.METHOD_NOT_ALLOWED, Block.WRONG_BASE, Block.PROTECTION}


def settle_method(c: Change, method: MergeMethod | None) -> None:
    """Release a refused method's owner wait after its preference changes; the full merge gate runs again."""
    o = c.outcome
    if (
        method is None
        or c.step.kind != M
        or c.finished_at
        or c.stop
        or c.blocked
        or c.amending
        or c.queue
        or c.intent.paused_at
        or c.intent.abandoned_at
        or c.intent.hold
        or o is None
        or (o.exit, o.waiting, o.who) != (Exit.PENDING, Waiting.OWNER_ACTION, "you")
    ):
        return
    for refused in MergeMethod:
        # Existing persisted waits have no structured refused-method field.
        reason = f"merge PR #{c.names.pr} in GitHub ({Block.METHOD_NOT_ALLOWED}: {refused} is not allowed)"
        if o.reason == reason and method != refused:
            c.outcome = None
            return


def checks(state: CiState) -> list[dict[str, str]]:
    """The expected checks at the offered head, for the merge dialog."""
    rows = [(n, "passed") for n in state.passed] + [(c.name, "failed") for c in state.failed]
    rows += [(n, "running") for n in state.running] + [(n, "not started") for n in state.missing]
    return [{"name": n, "state": s} for n, s in rows]


def visual_ok(c: Change, head: str, ui: Sequence[str], *, repository: str = "") -> bool:
    """Fail-closed visual acceptance of *head*: states need a passed result for its exact head and tree.

    An approved OwlBear after-release look defers only this gate. Other UI Changes still need current visual
    evidence, a visual person check, or the owner's "Not a UI change" for this version and these paths.
    """
    if repository.lower() == owner_look.REPOSITORY and owner_look.approved(c):
        return True
    person = any(p.visual for p in c.checks)
    match evidence.need(ui=c.brief.ui or bool(ui), states=bool(c.brief.visual), person=person):
        case "states":
            try:
                tree = visual.tree(Path(c.names.worktree), head)
            except subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError:
                return False  # an unreadable head tree is never accepted
            return evidence.visual_valid(c, head, tree)
        case "unmet":
            return visual.not_ui(c, ui)
        case _:
            return True


def offer(ctx: Ctx, c: Change, pr: PullRequest, state: CiState) -> StepResult:
    """Ask for consent to merge the PR's exact head; a consent for another head is void and the delta is shown."""
    old = c.consent.head if c.consent else None
    delta = ctx.gh.compare(ctx.repository, old, pr.head_sha) if old else ""
    settings = ctx.store.settings()
    method = pref(settings, "merge_method")
    fields = {"pr": pr.number, "url": pr.url, "head": pr.head_sha, "checks": checks(state), "method": method}
    ctx.log(c.slug, "merge-offer", **fields, void=old, delta=delta)
    target, head = c.names.target, pr.head_sha[:7]
    text = f"Merge pull request #{pr.number} into {c.names.target}?"
    text += f" It changed since you approved it: {delta}." if old else ""
    headline = (  # the target, whatever its length, is named in the parts
        f"Merge pull request #{pr.number} at {head}? The merge waits on your approval of this exact head."
    )
    retires = (  # as cleanup retires it: a branch that moved after the merge is kept
        "deletes the branch on GitHub unless it moved after the merge, " if settings.prefs.delete_remote_branch else ""
    )
    parts = [  # what approving does, as the Merge panel's confirmation says it
        Part(
            label="What approving does",
            text=f"Delivery merges exactly {head} into {target} ({method}). If the pull request gets a new head "
            "first, this approval no longer counts.",
        ),
        Part(
            label="Then",
            text=f"It checks the gates once more, merges, {retires}removes the worktree after saving work only it "
            f"holds, and updates your local {target} if that is safe.",
        ),
        Part(
            label="After the merge", text=f"The change is on {target}; reversing it needs a revert you make yourself."
        ),
        *([Part(label="Changed since you approved it", text=f"{old[:7]} to {head}: {delta}")] if old else []),
    ]
    details = f"Pull request: {pr.url}\nHead: {pr.head_sha}"
    return engine.ask(M, engine.Wording(text, headline, parts, details), loop.CONSENT, subject="reserved")


def _review(ctx: Ctx, pr: PullRequest) -> StepResult | None:
    """Pending while GitHub waits for a required human review, naming the requested reviewers."""
    decision, reviewers = ctx.gh.review_request(ctx.repository, pr.number)
    if not merge_offer.review_required(decision):
        return None
    return _waiting_review(ctx, reviewers)


def _waiting_review(ctx: Ctx, reviewers: tuple[str, ...]) -> StepResult:
    return engine.pending(Waiting.REVIEWER, f"waiting for review by {', '.join(reviewers) or 'a reviewer'}", ctx.poll())


def _blocked(  # noqa: PLR0911 - one exit per block reason
    ctx: Ctx, c: Change, pr: PullRequest, state: CiState, decision: Decision
) -> tuple[Change, StepResult]:
    block, detail = decision.block, decision.detail
    match block:
        case Block.CHECKS_FAILED:
            return c, follow.fix_ci(ctx, c, state, M)
        case Block.CHECKS_RUNNING if state.missing and not state.running:
            return follow.missing(ctx, c, pr, state)
        case Block.CHECKS_RUNNING:
            return c, follow.waiting(state, ctx)
        case Block.CONFLICTS | Block.BEHIND:
            return c, engine.integrate(c, M, f"origin/{c.names.target}")
        case Block.DRAFT:
            ctx.gh.mark_ready(pr)
            return c, engine.pending(Waiting.GITHUB, f"PR #{pr.number} marked ready again", ctx.poll())
        case b if b in _ASSISTED:
            text = f"merge PR #{pr.number} in GitHub ({b}: {detail or 'not supported here'})"
            return c, engine.pending(Waiting.OWNER_ACTION, text, None, who="you")
        case _:
            reason = f"GitHub is still computing whether PR #{pr.number} can merge"
            return c, engine.pending(Waiting.GITHUB, reason, ctx.poll())


def gate(  # noqa: C901, PLR0911 - one exit per condition
    ctx: Ctx, c: Change, pr: PullRequest, rules: Rules
) -> tuple[Change, StepResult | None]:
    """Every merge condition at the PR's exact head; the first unmet one is the exit, None when it may merge."""
    path, target = Path(c.names.worktree), c.names.target
    if not publish.reviewed(c, path, pr.head_sha):
        reason = f"no valid final review of {pr.head_sha[:7]}"
        return c, StepResult(
            exit=Exit.BACK, back_to=StepKind.PUBLISH, cause=cause_key(ErrorKind.GATE, M, "review"), reason=reason
        )
    if (person := evidence.next_check(c, check.declared(c))) is not None:
        reason = f"{person.id} needs your result again"
        return c, StepResult(
            exit=Exit.BACK, back_to=StepKind.FOLLOW, cause=cause_key(ErrorKind.GATE, M, person.id), reason=reason
        )
    if (local := engine.head(path)) != pr.head_sha:
        reason = f"local head {local[:7]} is not the PR head {pr.head_sha[:7]}"
        return c, StepResult(
            exit=Exit.BACK, back_to=StepKind.PUBLISH, cause=cause_key(ErrorKind.GATE, M, "local-head"), reason=reason
        )
    c, held = follow.conversation(ctx, c, pr, M)  # open items, replies or resolutions hold the merge
    if held is not None:
        return c, held
    engine.fetch(path, target, ctx.writer.access())
    if not engine.contains(path, f"origin/{target}", pr.head_sha):
        return c, engine.integrate(c, M, f"origin/{target}")  # whatever GitHub's mergeable state says
    names, held = follow.declared(ctx, c, pr, M)
    if held is not None:
        return c, held
    state = follow.ci(ctx, pr, names)
    c = follow.episode(ctx, c, pr.head_sha, state)
    decision = merge_offer.decide(
        pr,
        target=target,
        ci=state,
        rules=rules,
        rules_confirmed=profile.known(ctx.profile, profile.RULES),
        method=pref(ctx.store.settings(), "merge_method"),
        methods=tuple(MergeMethod(m.strip()) for m in profile.names(ctx.profile, profile.METHODS)),
        can_push=follow.can_push(ctx),
    )
    if decision.block in {None, Block.PROTECTION} and (held := _review(ctx, pr)) is not None:
        return c, held
    if decision.block is not None:
        return _blocked(ctx, c, pr, state, decision)
    ui = [] if c.brief.visual else visual.ui_paths(c, pr.head_sha)
    c = visual.decide(c, ui, ctx.now)
    if not visual_ok(c, pr.head_sha, ui, repository=ctx.repository):
        return c, visual.held(c, pr.head_sha, ui)
    asking = pref(ctx.store.settings(), "ask_before_merge")
    if asking and merge_offer.consent(c.consent.head if c.consent else None, pr.head_sha) != "valid":
        return c, offer(ctx, c, pr, state)
    return c, None


def _readback(ctx: Ctx, c: Change, req: MergeRequest, result: MergeResult) -> StepResult:
    number, head = req.number, req.expected_head_sha
    pr = ctx.gh.read_pull_request(ctx.repository, number)
    match merge_offer.readback(pr, head):
        case "applied":
            if held := engine.landed(ctx, c, pr):
                return held
            sha = pr.merge_commit_sha or result.sha or ""
            method = req.method  # the method sent, not the preference as it reads now
            ctx.log(c.slug, "merged", pr=number, head=head, sha=sha, method=method)
            return StepResult(exit=Exit.DONE, reason=f"merged PR #{number} as {sha[:7]} ({method})")
        case "not-applied":  # confirmed absence: the next attempt sends the merge again
            reason = f"merge of {head[:7]} not applied: {result.message or result.status}"
            return StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.NETWORK, M, "merge"), reason=reason)
        case _:
            reason = f"PR #{number} moved during the merge"
            return StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.CONFLICT, M, "head"), reason=reason)


def submit(ctx: Ctx, c: Change, pr: PullRequest) -> StepResult:
    """Send the merge with ``sha`` = the gated head and the profile's method, then read the PR back."""
    method = pref(ctx.store.settings(), "merge_method")
    req = MergeRequest(repository=ctx.repository, number=pr.number, expected_head_sha=pr.head_sha, method=method)
    result = ctx.gh.request_merge(req)
    ctx.log(c.slug, "merge-request", pr=pr.number, head=pr.head_sha, status=result.status, message=result.message)
    match result.status:
        case MergeStatus.REFUSED if result.refusal == Refusal.HEAD_CHANGED:
            reason = "the PR head changed since the gate"
            return StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.CONFLICT, M, "head"), reason=reason)
        case MergeStatus.REFUSED if merge_offer.review_required(None, result.message):
            return _waiting_review(ctx, ctx.gh.review_request(ctx.repository, pr.number)[1])
        case MergeStatus.REFUSED if result.refusal == Refusal.NOT_MERGEABLE:
            reason = f"GitHub refused: {result.message or 'not mergeable'}"
            return StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.GATE, M, "mergeable"), reason=reason)
        case MergeStatus.REFUSED:
            text = f"merge PR #{pr.number} in GitHub: {result.message or result.refusal}"
            return engine.pending(Waiting.OWNER_ACTION, text, None, who="you")
        case _:
            return _readback(ctx, c, req, result)


def run(ctx: Ctx, c: Change) -> tuple[Change, StepResult]:  # noqa: PLR0911 - each read may end the step
    """Gate the head, then hold the target's merge lock, re-read everything, gate again and merge that head."""
    number, target = c.names.pr or 0, c.names.target
    pr = ctx.gh.read_pull_request(ctx.repository, number)
    if pr.merged:
        return c, engine.landed(ctx, c, pr) or StepResult(
            exit=Exit.DONE, reason=f"PR #{pr.number} was merged in GitHub"
        )
    asked, rules = engine.rules_changed(ctx, c)
    if asked is not None:
        queued = c.queue is not None or rules.queue_required or profile.value(ctx.profile, profile.QUEUE) == "yes"
        if queued:
            return queue.hold(ctx, c, asked)  # a queued PR is taken out before the owner confirms the rules
        return c, asked
    if rules.queue_required:
        return queue.run(ctx, c, pr, rules, gate)
    c, held = gate(ctx, c, pr, rules)
    if held is not None:
        return c, held
    with ctx.store.merge_lock(target) as locked:
        if not locked:
            return c, engine.pending(
                Waiting.GITHUB, f"another Change is merging into {target}", ctx.poll(), who="delivery"
            )
        pr = ctx.gh.read_pull_request(ctx.repository, number)  # everything is read again under the lock
        if pr.merged:
            return c, engine.landed(ctx, c, pr) or StepResult(
                exit=Exit.DONE, reason=f"PR #{pr.number} was merged in GitHub"
            )
        c, held = gate(ctx, c, pr, rules)
        if held is not None:
            return c, held
        return c, submit(ctx, c, pr)
