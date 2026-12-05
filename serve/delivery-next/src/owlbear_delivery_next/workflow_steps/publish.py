"""Publish: integrate check, push the Change branch with hooks, create or reuse the PR and mark it ready (D3)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.evidence import criteria, review_valid, waived
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import Episode, ErrorKind, Exit, StepKind, Waiting
from owlbear_delivery_next.change_contracts.round_records import FINAL
from owlbear_delivery_next.change_flow import round_marks, worktree
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.remote_git import (
    RemoteGitWriteUnknown,
    classify_write_readback,
    read_remote_ref,
    run_remote_git,
)
from owlbear_delivery_next.github.provider import ProviderError
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.workflow_steps import curation_build, engine

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.git.access import Access
    from owlbear_delivery_next.github.provider import PullRequest
    from owlbear_delivery_next.runtimes.readiness import Check
    from owlbear_delivery_next.workflow_steps.engine import Ctx

P = StepKind.PUBLISH
LAG = timedelta(minutes=10)  # GitHub's PR head may trail a confirmed push this long before the owner is asked
_PUSH_FAILED = 1  # git push exits 1 when a hook or the remote refuses; transport and auth failures exit 128


def hook_rejected(returncode: int | None, stderr: bytes, *, hook: bool) -> bool:
    """Whether a push that read back as not applied was refused by the local pre-push hook, even a silent one."""
    return hook and returncode == _PUSH_FAILED and b"rejected]" not in stderr


def push(path: Path, c: Change, head: str, access: Access) -> StepResult | None:  # noqa: PLR0911 - one per readback
    """Push HEAD to the Change branch, never forced and with hooks; an unknown result is read back first.

    Only a readback that confirms absence replays the push, once, or names a rejecting pre-push hook;
    a moved remote branch is integrated.
    """
    ref = f"refs/heads/{c.names.branch}"
    before = read_remote_ref(path, "origin", ref, access=access)
    if before == head:
        return None
    if before and not engine.contains(path, before, head):
        engine.fetch(path, c.names.branch, access)
        return engine.integrate(c, P, f"origin/{c.names.branch}")
    for _ in range(2):
        try:
            run_remote_git(path, ("push", "--quiet", "origin", f"{head}:{ref}"), kind="write", access=access)
        except RemoteGitWriteUnknown as exc:
            seen = read_remote_ref(path, "origin", ref, access=access)
            match classify_write_readback(seen, intended=head, expected_old=before):
                case "applied":
                    return None
                case "conflict":
                    engine.fetch(path, c.names.branch, access)
                    return engine.integrate(c, P, f"origin/{c.names.branch}")
                case "not-applied" if exc.result and hook_rejected(
                    exc.result.returncode, exc.result.stderr, hook=profile.pre_push_hook(path)[0]
                ):
                    out = exc.result.stderr.decode(errors="replace").strip()
                    detail = f"{out}\nRun the hook without pushing: git push --dry-run origin HEAD:{ref}"
                    fix = engine.task(c, "Make the pre-push hook pass, then commit", "review", detail)
                    return engine.back(ErrorKind.COMMIT_POLICY, P, "pre-push", "pre-push hook rejected the push", fix)
                case "not-applied":
                    continue
        else:
            return None
    reason = "the push did not reach GitHub"
    return StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.NETWORK, P, "push"), reason=reason)


def _body(c: Change, *, marker: bool) -> str:
    criteria = "\n".join(f"- {k.id}: {k.text}{waived(c, k)}" for k in c.brief.criteria)
    said = f"\n\nOpened by OwlBear Delivery for `{c.slug}`." if marker else ""
    review = f"\n\n{tests}" if (tests := curation_build.body(c)) else ""  # a test review's table (TD-339)
    left = f"\n\n{listed}" if (listed := section(c)) else ""
    return f"{c.brief.outcome}\n\n## Acceptance criteria\n{criteria}{review}{left}{said}"


OPEN, CLOSE = "<!-- owlbear:findings-left-open -->", "<!-- /owlbear:findings-left-open -->"
SECTION = re.compile(rf"^{re.escape(OPEN)}\r?\n.*?^{re.escape(CLOSE)}(?=\r?$)", re.MULTILINE | re.DOTALL)
LEFT = "Rejected by the builder or planner and upheld by the next reviewer or challenger. Nothing was changed for them."


def section(c: Change) -> str:
    """Delivery's findings left open and review notes, in their own sections."""
    found = round_marks.left(c)
    if not (found or c.review_notes):
        return ""
    lines = [OPEN]
    if found:
        lines += ["## Findings left open", LEFT]
        for f in found:
            lines += [f"- **{f['where']} {f['id']}:** {' '.join(f['text'].split())}"]
            said = (("worker", "reason"), ("judge", "judgement"))
            lines += [f"  - {f[who]}: {' '.join(f[why].split())}" for who, why in said if f[why]]
    if c.review_notes:
        if found:
            lines.append("")
        lines += ["## Review notes", *(f"- {' '.join(note.text.split())}" for note in c.review_notes)]
    return "\n".join([*lines, CLOSE])


def relisted(c: Change, body: str) -> str:
    """*body* with Delivery's own section as it is now: replaced between its markers, else appended; the rest stays.

    A marker counts only as a whole line: a finding or the owner's text that quotes one is on a longer line.
    """
    now = section(c)
    spliced, found = SECTION.subn(lambda _: now, body, count=1)
    return spliced if found or not now else f"{body.rstrip()}\n\n{now}"


def labelled(ctx: Ctx, c: Change, pr: PullRequest, labels: list[str]) -> None:
    """Add the project's labels once per PR (TD-308), so the owner's later edits stay; a failure never holds it."""
    if c.names.labelled == pr.number:
        return
    if labels:
        try:
            ctx.gh.add_labels(pr.repository, pr.number, labels)
            ctx.log(c.slug, "labels", pr=pr.number, labels=labels)
        except ProviderError as exc:
            ctx.log(c.slug, "labels-failed", pr=pr.number, labels=labels, reason=failure(exc))
    c.names.labelled = pr.number
    ctx.store.write(ctx.lock, c)  # before anything else can fail: a recovering runner never labels it again


def pull_request(ctx: Ctx, c: Change, head: str) -> PullRequest | None:
    """Find the open PR of the branch or create a draft; an unknown create is read back, never repeated blindly."""
    repo, branch, target = ctx.repository, c.names.branch, c.names.target
    settings = ctx.store.settings()
    pr = ctx.gh.find_pull_request(repo, branch, target)
    if pr is None:
        settings.need("pr_marker")  # each setting is needed only where it is used: a PR found again has its body
        title = c.brief.title or (c.plan.tasks[0].title if c.plan and c.plan.tasks else c.slug)
        try:
            pr = ctx.gh.create_pull_request(repo, branch, target, title[:200], _body(c, marker=settings.pr_marker))
        except ProviderError as exc:
            if exc.retry_safe:
                raise
            pr = ctx.gh.find_pull_request(repo, branch, target)
    if pr and (body := relisted(c, pr.body)) != pr.body:  # a finding left open since the PR was opened (#1173)
        ctx.gh.set_pull_request_body(repo, pr.number, body)
        ctx.log(c.slug, "pr-body", pr=pr.number, left=len(c.left))
    if pr and c.names.labelled != pr.number:
        settings.need("pr_labels")
        labelled(ctx, c, pr, settings.pr_labels)
    if pr and pr.draft and pr.head_sha == head:
        try:
            ctx.gh.mark_ready(pr)
        except ProviderError as exc:
            if exc.retry_safe:
                raise
        pr = ctx.gh.read_pull_request(repo, pr.number)
    return pr


def reviewed(c: Change, path: Path, head: str) -> bool:
    """Whether the last final review passed and still holds for *head* (P5, F3), or the final loop's completion does.

    A review holds on its own commit, on an identical tree, or when every path that differs between the reviewed
    tree and *head*'s tree, a target merge's included, is one the review covered with unchanged fingerprints.
    """
    if not worktree.known(path, head):
        return False  # a head someone else pushed and nobody fetched was never reviewed (live G2)
    if _completed(c, path, head):
        return True
    final = next((v for v in reversed(c.reviews) if v.task is None), None)
    if final is None:
        return False
    candidate = worktree.tree(path, head)
    if final.tree == candidate:
        return review_valid(c, final, final.inputs.paths)  # identical content: only the criteria can have moved
    changed = worktree.between(path, final.tree, candidate)
    return review_valid(c, final, worktree.fingerprints(path, list(final.inputs.paths), head), changed=changed)


def _completed(c: Change, path: Path, head: str) -> bool:
    """The final loop ended without a pass (TD-208): its completion stands for its own content and criteria only."""
    lp = c.loops.get(FINAL)
    done = lp.completion if lp and lp.ended in {"count", "max", "accepted"} else None
    if done is None or done.criteria != criteria(c) or not worktree.known(path, done.head):
        return False
    return worktree.tree(path, done.head) == worktree.tree(path, head)


def gate(checks: Sequence[Check], now: datetime) -> StepResult | None:
    """DR2 before publishing: the first failed readiness fact becomes its exit, carrying its one fix."""
    first = next((c for c in checks if not c.ok), None)
    if first is None:
        return None
    reason = f"{first.name}: {first.detail} · {first.fix}"
    if first.name == "network":  # an environment episode like any other offline retry: asks only after a day
        cause = cause_key(ErrorKind.NETWORK, P, "readiness")
        return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, wake_at=now + timedelta(minutes=1))
    kind = {"github sign-in": ErrorKind.AUTH, "repository": ErrorKind.POLICY}.get(first.name, ErrorKind.TOOLING)
    said = f"Delivery cannot publish this Change yet ({first.name}). {first.fix}; then run the step again"
    return engine.blocked(cause_key(kind, P, first.name), said, first.detail, now)


def lagging(ctx: Ctx, c: Change, pr: PullRequest, head: str) -> StepResult:
    """The PR shows another head: re-publish when the branch itself differs, else wait, then ask after ``LAG``."""
    path, access = Path(c.names.worktree), ctx.writer.access()
    if read_remote_ref(path, "origin", f"refs/heads/{c.names.branch}", access=access) != head:
        c.lag = None
        reason = f"the branch no longer holds {head[:7]}; published again"
        return push(path, c, head, access) or engine.pending(Waiting.NETWORK, reason, ctx.poll())
    if c.lag is None or (c.lag.head, c.lag.pr) != (head, pr.number):
        c.lag = Episode(head=head, pr=pr.number, since=ctx.now)
    if ctx.now - c.lag.since < LAG:  # GitHub reads lag a push just made: observed again shortly, never budgeted
        reason = f"GitHub still shows the PR at {pr.head_sha[:7]} after publishing {head[:7]}"
        return engine.pending(Waiting.NETWORK, reason, ctx.poll())
    said = (
        f"GitHub still shows this Change's pull request in an older state {LAG.seconds // 60} min after Delivery "
        "published it. Check the pull request on GitHub, then run the step again"
    )
    detail = f"{pr.url} shows {pr.head_sha}; its branch holds {head}"
    c.lag = None  # the rerun starts a new window
    return engine.blocked(cause_key(ErrorKind.NETWORK, P, "pr-head"), said, detail, ctx.now)


def run(ctx: Ctx, c: Change) -> tuple[Change, StepResult]:  # noqa: PLR0911 - one exit per observation
    """Publish the final-reviewed head; a moved target first gets an integration Builder task."""
    path, target = Path(c.names.worktree), c.names.target
    if (asked := engine.rules_changed(ctx, c)[0]) is not None:
        return c, asked
    engine.fetch(path, target, ctx.writer.access())
    if not engine.contains(path, f"origin/{target}"):
        return c, engine.integrate(c, P, f"origin/{target}")
    head = engine.head(path)
    if not reviewed(c, path, head):
        cause, reason = cause_key(ErrorKind.GATE, P, "unreviewed"), f"no valid final review of {head[:7]}"
        return c, StepResult(exit=Exit.BACK, back_to=StepKind.REVIEW, cause=cause, reason=reason)
    if (r := push(path, c, head, ctx.writer.access())) is not None:
        return c, r
    pr = pull_request(ctx, c, head)
    if pr and pr.head_sha != head:
        return c, lagging(ctx, c, pr, head)
    c.lag = None
    if pr is None or pr.draft:
        state = "absent" if pr is None else "a draft"
        reason = f"the PR is {state} after publishing {head[:7]}"
        return c, StepResult(exit=Exit.RETRY, cause=cause_key(ErrorKind.NETWORK, P, "pr"), reason=reason)
    c.names.pr = pr.number
    ctx.log(c.slug, "publish", pr=pr.number, head=head, url=pr.url)
    return c, StepResult(exit=Exit.DONE, reason=f"PR #{pr.number} ready at {head[:7]}")
