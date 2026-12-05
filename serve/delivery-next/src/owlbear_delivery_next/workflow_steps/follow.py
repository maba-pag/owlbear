"""Follow: CI and review comments on the PR's current head against the profile's declared and required checks."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

from owlbear_delivery_next.change_contracts import failures
from owlbear_delivery_next.change_contracts.models import (
    Episode,
    ErrorKind,
    Exit,
    Option,
    Part,
    Response,
    Score,
    StepKind,
    Stop,
    Waiting,
)
from owlbear_delivery_next.change_flow import budgets, loop
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.remote_git import RemoteGitError
from owlbear_delivery_next.github.provider import ProviderError, classify_checks
from owlbear_delivery_next.settings import ci_consent, profile
from owlbear_delivery_next.settings.config import pref
from owlbear_delivery_next.workflow_steps import check, ci_basis, engine, project_ci
from owlbear_delivery_next.workflow_steps import conversation as conv

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.models import Change, Question, Task
    from owlbear_delivery_next.github.account import Writer
    from owlbear_delivery_next.github.provider import Check, CiState, ConversationItem, Provider, PullRequest
    from owlbear_delivery_next.workflow_steps.engine import Ctx

F = StepKind.FOLLOW
MISSING = "gate:follow:missing:"
REPOSTS = 3


def ci(ctx: Ctx, pr: PullRequest, declared: tuple[str, ...]) -> CiState:
    """Classify the checks at the PR head against the declared CI and the required checks."""
    checks = ctx.gh.observe_checks(ctx.repository, pr.number, pr.head_sha)
    return classify_checks(checks, declared, profile.names(ctx.profile, profile.REQUIRED))


def _flows_at(c: Change, pr: PullRequest, writer: Writer) -> dict[str, str] | None:
    """The PR head's workflow files, fetching its branch once when the head is not here; None when unreadable."""
    if not c.names.worktree:
        return None
    path = Path(c.names.worktree)
    if not engine.git_ok(path, "cat-file", "-e", f"{pr.head_sha}^{{commit}}"):
        try:
            engine.fetch(path, pr.head_branch, writer.access())
        except RemoteGitError:
            return None
    return profile.workflow_texts_at(path, pr.head_sha)


def declared(ctx: Ctx, c: Change, pr: PullRequest, step: StepKind) -> tuple[tuple[str, ...], StepResult | None]:
    """The checks that must pass at the PR head; an unchanged empty inventory retains its approved basis.

    The profile's entry holds while its workflow evidence matches the head; else they are detected from the head.
    Known detection cannot bypass renewed approval of a changed basis. All inventory questions share one allowance.
    """
    entry = ctx.profile.entries.get(profile.DECLARED)
    confirmed = profile.listed(entry) if entry and profile.is_confirmed(entry) else ()
    texts = _flows_at(c, pr, ctx.writer)
    if texts is None:  # never trust the profile for a head whose workflows were not read
        return (), engine.pending(Waiting.NETWORK, f"reading the workflow files at {pr.head_sha[:7]}", ctx.poll())
    bound, digest = profile.digest_of(entry), profile.flows_digest(texts)
    observed = profile.ci_entries({n: profile.workflow(t) for n, t in texts.items()}, digest)[profile.DECLARED]
    if (shared := project_ci.admit(ctx, c, observed, step)) is not None:
        return shared
    entry = ctx.profile.entries.get(profile.DECLARED)
    confirmed = profile.listed(entry) if entry and profile.is_confirmed(entry) else confirmed
    consent = entry.ci_consent if entry else None
    basis, previous = ci_basis.current(ctx.profile, observed), ci_basis.latest(c)
    if digest != bound or (consent and consent.basis and consent.repository != ctx.repository):
        entry = observed
    cause = failures.cause_key(ErrorKind.GATE, F, f"declared-{digest}")  # the same inventory gates Follow and Merge
    delta = ci_basis.delta(c, previous, basis) or ci_basis.project_delta(ctx.profile, c, basis, observed)
    covered = bool(previous and previous.cause != cause and ci_basis.covers(c, previous, basis))
    answer = previous.answer if previous else None
    declined = answer is not None and (answer.option == "pause" or answer.superseded_at is not None)
    recorded = ctx.profile.entries.get(profile.DECLARED)
    pinned = recorded.ci_named if recorded else ()
    named = (
        confirmed
        if consent
        and consent.basis
        and consent.repository == ctx.repository
        and not basis.declared
        and recorded
        and profile.holds(recorded, observed)
        else ci_basis.named_after(c, ctx.profile.entries.get(profile.DECLARED))
    )
    extra = tuple(dict.fromkeys((*pinned, *named)))
    if covered or (entry and entry.state == "known" and not delta and not declined):
        chosen = (basis.declared or ()) if covered else profile.listed(entry)
        return tuple(dict.fromkeys((*extra, *chosen))), None
    if not previous or previous.cause != cause or delta or (answer and answer.superseded_at is not None):
        answer = None
    names = ci_consent.format_names(ci_consent.parse_names(answer.text)) if answer and answer.text else ""
    read = entry.value if entry and entry.value else "none"  # what the workflow files name, as far as they say
    said = answer.option if answer else None
    value = "none" if said == "none" else read if said == "yes" else names
    held = (
        project_ci.confirm_value(ctx, c, value, explicit=said not in {"yes", "none"})
        if value and digest == bound
        else None
    )
    if held is not None:
        return (), held
    if value:
        chosen = ci_consent.parse_names(value)
        return tuple(dict.fromkeys((*extra, *chosen))), None
    yes = Option(
        id="yes",
        label="Yes: merge once those pass",
        next=step,
        short="Yes: merge once those pass",
        effect="Delivery merges once the checks GitHub requires, every check that starts on the pull request and "
        "those it read have passed.",
    )
    options = [yes, engine.PAUSE]
    changed = " (the CI check-detection evidence changed)" if digest != bound else ""
    detection = (
        "Delivery read the names of the checks this project's CI runs before a merge"
        if observed.state == "known"
        else "Delivery could not read the names of every check this project's CI runs before a merge"
    )
    scope = (
        "With no detected names, this yes covers all Changes of this project into that target until its required "
        "check names change; Delivery then asks once with the difference."
        if basis.required is not None
        else "The required check names are unreadable, so this yes does not establish project-wide consent. "
        "Delivery must read GitHub's requirements before merging."
    )
    required = ", ".join(basis.required) or "none" if basis.required is not None else "unreadable checks"
    could = read if read != "none" else "none it could read"
    text = (
        f"GitHub requires {required} on {ctx.repository}/{c.names.target}. "
        f"{scope} No pauses or named checks are waived.\n\n"
        f"{delta + ' ' if delta else ''}{detection}{changed}. "
        "It waits for the checks GitHub requires, for every check that starts on the pull request, and for those it "
        f"could read: {could}. Merge on that basis?"
    )
    headline = (
        "Merge on the checks GitHub requires, every check that starts on the pull request and those Delivery read? "
        "The merge waits on your consent to that basis."
    )
    parts = [
        Part(label="GitHub requires", text=f"{required} on {ctx.repository}/{c.names.target}"),
        Part(label="What this yes covers", text=f"{scope} No pauses or named checks are waived."),
        Part(label="Checks Delivery read", text=f"{detection}{changed}: {could}."),
        *([Part(label="What changed", text=delta)] if delta else []),
    ]
    result = engine.ask(step, engine.Wording(text, headline, parts, ""), cause, options, subject="reserved")
    cast("Question", result.question).ci_basis = basis
    return (), result


def ci_task(gh: Provider, repository: str, failed: Check) -> tuple[str, str]:
    """The fix task's title and its detail: the failing check, its link and its job log's tail."""
    log = gh.job_log(repository, failed.job_id) if failed.job_id else ""
    return (
        f"Fix the failing CI check {failed.name}",
        f"CI check `{failed.name}` failed ({failed.conclusion}); {failed.url or ''}\n{log}",
    )


def fix_ci(ctx: Ctx, c: Change, state: CiState, step: StepKind) -> StepResult:
    """Fix the earliest current failure, before later aggregate checks; counted per check (bounded)."""
    failed = min(state.failed, key=lambda c: c.completed_at or datetime.max.replace(tzinfo=UTC))
    title, detail = ci_task(ctx.gh, ctx.repository, failed)
    fix = engine.task(c, title, "ci", detail)
    result = engine.back(ErrorKind.CHECKS, step, failed.name, f"fixing {failed.name}: CI failed", fix)
    score = Score(failing=len(state.failed), findings=sorted(f.name for f in state.failed))
    return result.model_copy(update={"score": score})  # fewer failing checks is progress; a new commit is not


def waiting(state: CiState, ctx: Ctx) -> StepResult:
    """Pending while expected checks run; the status shows the count and when it was observed."""
    reason = f"{len(state.running) + len(state.missing)} of {state.expected} checks running"
    return engine.pending(Waiting.CI, reason, ctx.poll())


def episode(ctx: Ctx, c: Change, head: str, state: CiState) -> Change:
    """P10: keep when checks were first seen missing at *head*; once none is missing, an owner action took effect."""
    if state.missing:
        if c.missing is None or c.missing.head != head:
            c.missing = Episode(head=head, since=ctx.now)
        return c
    c.missing = None
    return c


def missing(ctx: Ctx, c: Change, pr: PullRequest, state: CiState) -> tuple[Change, StepResult]:
    """P10: a declared or required check that never starts is pending, then stops the step; never passed."""
    names = ", ".join(state.missing)
    cause = MISSING + names
    window = timedelta(seconds=pref(ctx.store.settings(), "ci_start_window_seconds"))
    since = c.missing.since if c.missing and c.missing.head == pr.head_sha else ctx.now
    if ctx.now - since < window:
        return c, engine.pending(Waiting.CHECK_START, f"waiting for {names} to start", ctx.poll())
    c.missing = None  # the rerun waits a new window for the run the owner started
    said = (
        f"{names} never started on this Change's pull request. Start or approve the run on GitHub, "
        "then run the step again"
    )
    return c, engine.blocked(cause, said, f"PR #{pr.number} at {pr.head_sha[:7]}", ctx.now)


def _published(c: Change, pr: PullRequest, writer: Writer) -> conv.Published:
    """Whether a fix commit is an ancestor of the PR head; the head branch is fetched at most once."""
    path, fetched = Path(c.names.worktree), []

    def check(commit: str) -> bool:
        if commit == pr.head_sha:
            return True
        if not fetched:
            engine.fetch(path, pr.head_branch, writer.access())
            fetched.append(pr.head_branch)
        return engine.contains(path, commit, pr.head_sha)

    return check


def _post(  # noqa: PLR0913 - one reply names the PR, its item, its response and its task
    ctx: Ctx, c: Change, pr: PullRequest, item: ConversationItem, *, r: Response, task: str
) -> str:
    """Post one reply for *task*; the caller looked for an earlier one carrying the same marker first."""
    body = conv.reply_body(r, pr.head_sha, conv.marker(c.slug, item.id, task))
    reply_id = ctx.gh.post_reply(ctx.repository, pr.number, item, body)
    ctx.log(c.slug, "reply", item=item.id, task=task, reply=reply_id)
    return reply_id


def _reply(  # noqa: PLR0913 - one reply needs the PR, the task, its response and the conversation read
    ctx: Ctx,
    c: Change,
    pr: PullRequest,
    task: Task,
    r: Response,
    *,
    items: tuple[ConversationItem, ...],
    step: StepKind,
) -> tuple[Change, StepResult | None]:
    """P12: post one handled item's reply once; a fix not in the PR head is published first, or reopens the item."""
    ref = task.item
    assert ref  # noqa: S101 - only pending conversation tasks reach here
    item = next((i for i in items if i.id == ref.id), None)
    if item is None or r.how == "no-action":
        return conv.record(c, task, r, ctx.now), None
    if r.how == "fixed" and r.commit and not _published(c, pr, ctx.writer)(r.commit):
        if not engine.contains(Path(c.names.worktree), r.commit):
            return conv.record(c, task, r, ctx.now), None  # the fix is gone: the item opens again with a new task
        cause = failures.cause_key(ErrorKind.GATE, step, "unpublished")
        reason = f"publishing the fix {r.commit[:7]} for {ref.url or ref.id}"
        return c, StepResult(exit=Exit.BACK, back_to=StepKind.PUBLISH, cause=cause, reason=reason)
    reply_id = conv.posted(items, ref.id, conv.marker(c.slug, ref.id, task.id), ctx.gh.viewer)
    return conv.record(c, task, r, ctx.now, reply_id or _post(ctx, c, pr, item, r=r, task=task.id)), None


def _repost(  # noqa: PLR0913 - one repost needs the PR, the item's state and the conversation read
    ctx: Ctx, c: Change, pr: PullRequest, s: conv.State, *, items: tuple[ConversationItem, ...], step: StepKind
) -> tuple[Change, StepResult | None]:
    """P13: adopt a replay of a deleted reply, else repost it; after ``REPOSTS`` reposts the step stops."""
    assert s.rec  # noqa: S101 - only handled items reach here
    task = s.rec.task
    mark = conv.marker(c.slug, s.item.id, task)
    rec = next(h for h in c.handled if h.task == task)
    if replay := conv.posted(items, s.item.id, mark, ctx.gh.viewer):
        rec.reply_id = replay
        return c, None
    if rec.reposts >= REPOSTS:
        cause = failures.cause_key(ErrorKind.GATE, step, f"repost:{s.item.id}")
        where = s.item.url or s.item.id
        said = (
            f"Delivery's reply on {where} was deleted {rec.reposts} times. "
            "Run the step again and Delivery posts its saved reply once more"
        )
        rec.reposts = 0  # the rerun posts again
        return c, engine.blocked(cause, said, f"The saved reply: {rec.text}", ctx.now)
    rec.reposts += 1
    rec.reply_id = _post(ctx, c, pr, s.item, r=Response(how=rec.how, text=rec.text, commit=rec.commit), task=task)
    return c, None


def _settle(
    ctx: Ctx, c: Change, s: conv.State, *, items: tuple[ConversationItem, ...], step: StepKind
) -> tuple[Change, StepResult | None]:
    """P13: observe a resolution, retry an unfinished one within budget; a reply not yet visible holds the merge."""
    assert s.rec  # noqa: S101 - only handled items reach here
    rec = next(h for h in c.handled if h.task == s.rec.task)  # an earlier charge copied the Change
    s = replace(s, rec=rec)
    where = s.item.url or s.item.id
    if conv.reply_missing(s, items):
        return c, engine.pending(Waiting.GITHUB, f"waiting for Delivery's reply on {where}", ctx.poll())
    if s.item.kind == "thread" and s.item.resolved:
        rec.resolved = True
    if not conv.unresolved(s):
        return c, None
    cause = failures.cause_key(ErrorKind.GATE, step, f"resolve:{s.item.id}")
    c, within = budgets.charge(c, cause, ctx.now)
    if within:
        if ctx.gh.resolve_thread(s.item.id):
            next(h for h in c.handled if h.task == rec.task).resolved = True
            return c, None
        return c, engine.pending(Waiting.GITHUB, f"waiting for GitHub to show {where} resolved", ctx.poll())
    c.budgets.causes.pop(cause, None)  # the rerun tries again
    said = f"Delivery could not mark the review thread {where} as resolved. Resolve it on GitHub, then run it again"
    return c, engine.blocked(cause, said, "GitHub accepted no resolution within the tries allowed", ctx.now)


def _open(c: Change, s: conv.State, step: StepKind) -> StepResult:
    """Back to build with the item version's unfinished task, or a new one."""
    reason = f"responding to {s.item.url or s.item.id}"
    todo = next((t for t in conv.group(c, s.task) if not t.done), None)
    if todo is None:
        todo = engine.task(c, conv.summary(s.item), "pr-feedback", f"{s.item.body}\n\n{s.item.url}", s.task)
        todo.item = conv.ref(s)
    return engine.back(ErrorKind.REVIEW, step, s.item.id, reason, todo)


def conversation(ctx: Ctx, c: Change, pr: PullRequest, step: StepKind) -> tuple[Change, StepResult | None]:
    """P3: pending replies, reposts of deleted ones, then resolutions and the first open item.

    Every post is followed by a fresh read: resolutions and the result use only the latest one.
    """
    items = ctx.gh.read_conversation(ctx.repository, pr.number)
    for task, r in conv.pending(c):
        c, held = _reply(ctx, c, pr, task, r, items=items, step=step)
        if held is not None:
            return c, held
        items = ctx.gh.read_conversation(ctx.repository, pr.number)
    published = _published(c, pr, ctx.writer)
    found = conv.states(c, items, ctx.gh.viewer, published)
    missing = [s for s in found if conv.reply_missing(s, items)]
    for s in missing:
        c, held = _repost(ctx, c, pr, s, items=items, step=step)
        if held is not None:
            return c, held
    if missing:
        items = ctx.gh.read_conversation(ctx.repository, pr.number)
        found = conv.states(c, items, ctx.gh.viewer, published)
    for s in found:
        if s.rec is not None:
            c, held = _settle(ctx, c, s, items=items, step=step)
            if held is not None:
                return c, held
    opened = next((s for s in found if s.rec is None), None)
    return c, None if opened is None else _open(c, opened, step)


def can_push(ctx: Ctx) -> bool:
    """Whether the project's account can push: a detected yes holds, a no is asked again of that account.

    The setting may name another account than the one detection ran as (TD-402).
    """
    return profile.value(ctx.profile, profile.PUSH) == "yes" or ctx.gh.read_repository().can_push


def _reopening(c: Change) -> Question | None:
    return next(
        (
            q
            for q in c.questions
            if q.cause == loop.PR_CLOSED and q.answer and q.answer.option == "reopen" and not q.effect_observed_at
        ),
        None,
    )


def reopen(ctx: Ctx, c: Change, pr: PullRequest) -> tuple[Change, PullRequest, StepResult | None]:
    """M4 reopen: reopen the closed PR when the project's account can push, else stop; go on once it's open."""
    q, refused = _reopening(c), "this project's GitHub account may not push to the repository"
    if q and pr.state != "open" and not pr.merged and can_push(ctx):
        refused = ""
        try:
            ctx.gh.reopen_pull_request(ctx.repository, pr.number)
        except ProviderError as exc:  # GitHub refuses, e.g. a deleted branch: the step stops with its reason
            refused = failure(exc)
            ctx.log(c.slug, "reopen", pr=pr.number, error=refused)
        pr = ctx.gh.read_pull_request(ctx.repository, pr.number)
    if pr.state == "open":
        return (budgets.effect_observed(c, q.id, ctx.now) if q else c), pr, None
    if q is None or pr.merged:
        reason = f"PR #{pr.number} is {'merged' if pr.merged else 'closed'}"
        return c, pr, engine.pending(Waiting.CI, reason, ctx.poll())
    said = f"Delivery could not reopen pull request #{pr.number}. Reopen it on GitHub, then run the step again"
    return c, pr, engine.blocked(failures.cause_key(ErrorKind.GATE, F, "reopen"), said, refused or pr.url, ctx.now)


def run(ctx: Ctx, c: Change) -> tuple[Change, StepResult]:  # noqa: PLR0911 - one exit per observation
    """Observe the PR's checks and review threads and route each to its exit."""
    if c.names.pr is None:
        reason = "no pull request is recorded for this Change"
        stop = Stop(
            kind=ErrorKind.STATE, reason=reason, explanation="No pull request is recorded for this Change.",
            action="Restore the previous state", resume="State loads", at=ctx.now,
        )  # fmt: skip
        return c, StepResult(exit=Exit.STOP, reason=reason, stop=stop)
    pr = ctx.gh.read_pull_request(ctx.repository, c.names.pr)
    c, pr, held = reopen(ctx, c, pr)
    if held is not None:
        return c, held
    held, _ = engine.rules_changed(ctx, c)
    if held is not None:
        return c, held
    names, held = declared(ctx, c, pr, F)
    if held is not None:
        return c, held
    state = ci(ctx, pr, names)
    c = episode(ctx, c, pr.head_sha, state)
    if state.failed:
        return c, fix_ci(ctx, c, state, F)
    c, held = conversation(ctx, c, pr, F)
    if held is not None:
        return c, held
    if state.missing and not state.running:
        return missing(ctx, c, pr, state)
    if state.running or state.missing:
        return c, waiting(state, ctx)
    paths = check.declared(c)
    ctx.log(c.slug, "ci", head=pr.head_sha, passed=list(state.passed))
    reason = f"CI passed: {', '.join(state.passed)}"
    return c, StepResult(exit=Exit.DONE, reason=reason, paths=paths, head=pr.head_sha)
