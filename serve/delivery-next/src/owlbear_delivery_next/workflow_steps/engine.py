"""Engine steps' shared context and exits: Git in the worktree, GitHub through the provider (D3 §3.2, §3.3)."""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple, cast

from owlbear_delivery_next.change_contracts import failures
from owlbear_delivery_next.change_contracts.merge_records import CiBasis
from owlbear_delivery_next.change_contracts.models import (
    ErrorKind,
    Exit,
    Option,
    Part,
    Question,
    StepKind,
    Stop,
    Task,
    Waiting,
)
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_flow import asking, delivery_target, loop, worktree
from owlbear_delivery_next.change_flow.loop import StepResult
from owlbear_delivery_next.git.access import PushRefused
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.remote_git import RemoteGitError, RemoteGitFailed, RemoteGitTimeout, run_remote_git
from owlbear_delivery_next.github.account import AccountMissing
from owlbear_delivery_next.github.provider import FailureCode, ProviderError
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.settings.config import SettingsUnset, pref
from owlbear_delivery_next.state_store import github_writer
from owlbear_delivery_next.state_store.profile_errors import SharedSyncError, TargetChangedError
from owlbear_delivery_next.workflow_steps import check, ci_basis, conversation, project_ci

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Actor, Change
    from owlbear_delivery_next.change_flow.loop import PrState, Seen
    from owlbear_delivery_next.git.access import Access
    from owlbear_delivery_next.github.account import Writer
    from owlbear_delivery_next.github.provider import Provider, PullRequest, Rules
    from owlbear_delivery_next.state_store.store import Lock, Store

type Step = Callable[[Ctx, Change], tuple[Change, StepResult]]
type Origin = Literal["review", "ci", "pr-feedback", "integration"]


@dataclass
class Ctx:
    """What an engine step reads and writes besides the Change: store, repository, profile, provider and writer.

    ``writer`` is the account the project's GitHub writes are made by (TD-402); unset, it is the project's setting.
    """

    store: Store
    lock: Lock
    repo: Path
    profile: Profile
    gh: Provider
    now: datetime
    writer: Writer | None = None

    def __post_init__(self) -> None:
        if self.writer is None:
            self.writer = github_writer.of(self.store, self.repo)

    @property
    def repository(self) -> str:
        """``owner/name`` of the profile's repository."""
        return profile.value(self.profile, profile.REPO)

    def poll(self) -> datetime:
        """When a pending condition is observed again."""
        return self.now + timedelta(seconds=pref(self.store.settings(), "ci_poll_seconds"))

    def log(self, slug: str, event: str, **fields: object) -> None:
        """Append one activity event."""
        at = datetime.now(UTC).isoformat(timespec="seconds")
        self.store.log(self.lock, slug, {"event": event, "at": at, **fields})

    def events(self, slug: str, event: str) -> list[dict[str, object]]:
        """Return the retained activity events of one kind, oldest first."""
        return [e for e in self.store.events(slug) if e.get("event") == event]


def git_ok(path: Path, *args: str) -> bool:
    """Run one local Git query and return whether it exited 0."""
    return (
        subprocess.run(  # noqa: S603 - fixed Git executable and argument vector
            [worktree.GIT, *args], cwd=path, capture_output=True, check=False, timeout=60
        ).returncode
        == 0
    )


def head(path: Path) -> str:
    """The worktree's HEAD commit."""
    return worktree.git(path, "rev-parse", "HEAD").strip()


def fetch(path: Path, branch: str, access: Access) -> None:
    """Update ``origin/<branch>`` with a bounded remote read.

    Raises:
        RemoteGitFailed: The fetch did not succeed.
    """
    spec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
    done = run_remote_git(path, ("fetch", "--quiet", "--no-tags", "origin", spec), kind="read", access=access)
    if done.returncode != 0:
        msg = f"fetch of {branch} failed: {done.stderr.decode(errors='replace').strip()}"
        raise RemoteGitFailed(msg, retry_safe=True, result=done)


def contains(path: Path, ancestor: str, ref: str = "HEAD") -> bool:
    """Whether *ancestor* is already in *ref*."""
    return git_ok(path, "merge-base", "--is-ancestor", ancestor, ref)


def task(c: Change, title: str, origin: Origin, detail: str = "", tid: str | None = None) -> Task:
    """A fix task over the brief's scope and the plan's package checks; appended without a new plan version.

    After a replan the plan holds only what was left to do, while a failed check, a review of the pull request or a
    merge of the target can need any path of the Change (#1436).
    """
    tasks = c.plan.tasks if c.plan else []
    scope = list(c.brief.scope)
    checks = list(dict.fromkeys(check for task in tasks for check in task.checks))
    tid = tid or f"t{len(tasks) + 1}"
    return Task(id=tid, title=title, scope=scope, checks=checks, origin=origin, detail=detail[-4000:])


def back(kind: ErrorKind, step: StepKind, subject: str, reason: str, fix: Task) -> StepResult:
    """Back to build with one appended task; counted per cause."""
    cause = failures.cause_key(kind, step, subject)
    return StepResult(exit=Exit.BACK, back_to=StepKind.BUILD, cause=cause, reason=reason, fix_task=fix)


def integrate(c: Change, _step: StepKind, ref: str, detail: str = "") -> StepResult:
    """Queue an integration task for *ref* before publishing or merging."""
    title = f"Merge {ref} into this branch with `git merge {ref}`, resolve any conflicts, run the checks, commit"
    return StepResult(
        exit=Exit.BACK,
        back_to=StepKind.BUILD,
        reason=f"updating with {ref}",
        fix_task=task(c, title, "integration", detail),
    )


def completed_integration(c: Change, path: Path, log: Callable[[dict[str, object]], None]) -> StepResult | None:
    """Finish a clean integration without a session when the ref is present or the target merges and passes checks."""
    if c.step.kind != StepKind.BUILD or c.plan is None or c.step.session or c.step.started_at:
        return None
    task = next((t for t in c.plan.tasks if t.id == c.step.task), None)
    if task is None or task.origin != "integration" or task.done:
        return None
    ref = task.title.partition(" into this branch ")[0].removeprefix("Merge ")
    expected = f"Merge {ref} into this branch with `git merge {ref}`, resolve any conflicts, run the checks, commit"
    if task.title != expected or (task.base is not None and task.base != head(path)):
        # only the engine's merge instruction binds the ref, including persisted pre-fix tasks; a commit made since
        # the task began is its own session's merge, whose report still has to be judged
        return None
    target = worktree.git(path, "rev-parse", f"{ref}^{{commit}}").strip()
    if worktree.git(path, "status", "--porcelain", "--untracked-files=all").strip() or git_ok(
        path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD"
    ):
        return None
    reason = f"The clean branch already contains {ref} ({target})"
    if not contains(path, target):
        if ref != f"origin/{c.names.target}" or not _merge_target(c, task, path, target, log):
            return None
        reason = f"Delivery merged {ref} ({target}); the task's checks passed"
    return StepResult(exit=Exit.DONE, head=head(path), reason=reason)


def _merge_target(c: Change, task: Task, path: Path, target: str, log: Callable[[dict[str, object]], None]) -> bool:
    if task.base is None:
        # Bind checks to the same starting commit a builder session would record.
        task = task.model_copy(update={"base": head(path)})
    if not git_ok(path, "merge", "--no-commit", "--no-ff", target):
        if git_ok(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD"):
            worktree.git(path, "merge", "--abort")
        return False
    for command in worktree.task_checks(task, path, c.names.target):
        if check.run(["/bin/sh", "-c", command], path, log, env=sdk_adapter.runtime_env()):
            worktree.git(path, "merge", "--abort")
            return False
    left = worktree.git(path, "status", "--porcelain", "--untracked-files=all").splitlines()
    if all(line[1] == " " for line in left) and git_ok(path, "commit", "--no-edit"):  # only the staged merge
        return True
    worktree.git(path, "merge", "--abort")
    return False


def needs_target(c: Change, path: Path, reason: str, now: datetime, writer: Writer) -> StepResult:
    """I6: the task needs a target commit or API this branch lacks; integrate during build, then resume the task."""
    try:
        fetch(path, c.names.target, writer.access())
    except (RemoteGitError, ProviderError) as exc:
        return failed(c, exc, now)
    ref = f"origin/{c.names.target}"
    if contains(path, ref):
        return StepResult(
            exit=Exit.RETRY,
            cause=failures.cause_key(ErrorKind.CONFLICT, StepKind.BUILD, ref),
            reason=f"The branch already contains {ref}, but the Builder of {c.step.task} needs: {reason}",
            classified=f"target premise remains unsatisfied with {ref} already integrated",
        )
    return integrate(c, StepKind.BUILD, ref, f"The Builder of {c.step.task} needs: {reason}")


def pending(waiting: Waiting, reason: str, wake: datetime | None, who: Actor = "github") -> StepResult:
    """Pending on an observed condition; none consumes budget."""
    return StepResult(exit=Exit.PENDING, waiting=waiting, reason=reason, who=who, wake_at=wake)


class Wording(NamedTuple):
    """How a question reads, every field required.

    *text* is its whole wording, which the answer console prints; the owner reads its *headline* (what is to be
    decided and why now), labelled *parts* with the facts needed, and complete *details*.
    """

    text: str
    headline: str
    parts: list[Part]
    details: str


def ask(
    step: StepKind,
    said: Wording,
    cause: str | None,
    options: list[Option] | None = None,
    *,
    subject: Literal["product", "reserved"] | None = None,
) -> StepResult:
    """Ask the owner; the answer's option names the step that follows. After approval *subject* says why it is his."""
    question = Question(
        step=step,
        text=said.text,
        headline=said.headline,
        parts=said.parts,
        details=said.details,
        cause=cause,
        options=options or [],
        subject=subject,
    )
    return StepResult(exit=Exit.ASK, reason=said.text, cause=cause, question=question)


def blocked(cause: str, said: str, detail: str, now: datetime | None = None, why: str = "") -> StepResult:
    """Delivery's own problem that only an action outside the Change ends: never a question (#1168).

    The step stops with the plain reason first and the whole evidence after it; "Run the step again" clears it.
    *why* explains it where *said* repeats what *detail* holds.
    """
    reason = f"{said}.\n\nDetails: {detail}" if detail else said
    kind = ErrorKind(failures.kind_of(cause))
    at = now or datetime.now(UTC)
    stop = Stop(
        kind=kind,
        reason=reason,
        explanation=why or asking.sentence(said),
        evidence=detail,
        action=asking.RERUN,
        resume="the step runs again",
        at=at,
    )
    return StepResult(exit=Exit.STOP, cause=cause, reason=reason, stop=stop)


def profile_failed(exc: Exception, now: datetime) -> StepResult:
    """The shared profile could not be synced, or changed after the owner confirmed: nothing was saved."""
    why = "Delivery could not save this project's shared profile, so it saved nothing."
    return blocked("state:follow:profile", str(exc), failure(exc), now, why)


PAUSE = Option(
    id="pause",
    label="No: pause this Change",
    next="pause",
    short="No: pause this Change",
    effect="The Change pauses until you resume it.",
)
_RULES = {  # the profile's rule entries in the owner's words
    profile.RULES: "kinds of rules on the branch",
    profile.REQUIRED: "checks GitHub requires before merging",
    profile.QUEUE: "merging only through the merge queue",
    profile.STRICT: "the branch must be up to date before merging",
    profile.RESOLUTION: "review conversations must be resolved before merging",
}


def _was(old: ProfileEntry | None) -> str:
    if old is None:
        return "not recorded"
    return old.value if old.state == "known" else "not readable"


def required_only(q: Question, target: str) -> bool:
    """Whether a saved rules proposal showed only requirements covered by project CI consent."""
    if not ci_basis.requirements(q) or q.ci_basis is None or q.ci_basis.declared not in {None, ()}:
        return False
    if ":rules-ci-" in (q.cause or "") and q.ci_basis.required is not None:
        return True
    prefix = (
        f"The merge rules of {target} on GitHub differ from what Delivery recorded for this project: "
        f"{_RULES[profile.REQUIRED]}:"
    )
    return q.text.startswith(prefix) and not any(
        words in q.text for key, words in _RULES.items() if key != profile.REQUIRED
    )


def rules_changed(ctx: Ctx, c: Change) -> tuple[StepResult | None, Rules]:
    """Re-read effective rules and required checks against the profile.

    Rules GitHub would not show stop the step. A difference is the owner's yes or no on the rules as they are now;
    his yes to exactly these differences records them in the profile, and the step goes on.
    """
    rules = ctx.gh.read_rules(ctx.repository, c.names.target)
    try:
        ctx.profile = ci_basis.acquire(ctx.store, ctx.lock, c, ctx.profile)
        renewed = project_ci.renew(ctx, c, rules)
    except (SharedSyncError, TargetChangedError) as exc:
        renewed = profile_failed(exc, ctx.now)
    if renewed:
        return renewed, rules
    diffs = profile.differences(ctx.profile, rules)
    kind, target = c.step.kind, c.names.target
    if not diffs:
        return None, rules  # rules recorded as unreadable stay so: the merge gate handles them as before
    if rules.state == "unknown":
        cause = failures.cause_key(ErrorKind.GATE, kind, "rules-unread")
        said = f"Delivery could not read the merge rules of {target} on GitHub, so it cannot tell what a merge needs"
        return blocked(cause, said, rules.evidence, ctx.now), rules
    shown = hashlib.sha256("\n".join(diffs).encode()).hexdigest()[:12]
    cause = failures.cause_key(ErrorKind.GATE, kind, f"rules-{shown}")
    agreed = (q for q in c.questions if q.cause == cause and q.answer and not q.effect_observed_at)
    if (q := next(agreed, None)) is not None and q.answer and q.answer.option == "yes":
        latest = ctx.store.read_profile() or ctx.profile  # entries another Change confirmed meanwhile stay
        if profile.differences(latest, rules) != diffs:  # his yes covers only the differences he was shown
            ctx.profile = latest
            return rules_changed(ctx, c)
        ctx.profile = profile.adopt(latest, rules, ctx.now)
        ctx.profile = ci_basis.save(ctx.store, ctx.lock, c, latest, ctx.profile)
        q.effect_observed_at = ctx.now
        ctx.log(c.slug, "profile-confirmed", key="branch rules", value="; ".join(diffs))
        return None, rules
    read = profile.rule_entries(rules)
    lines = [
        f"{words}: was {_was(ctx.profile.entries.get(key))}, now {read[key].value}"
        for key, words in _RULES.items()
        if any(d.startswith(f"{key}:") for d in diffs)
    ]
    text = (
        f"The merge rules of {target} on GitHub differ from what Delivery recorded for this project: "
        f"{'; '.join(lines)}. Go on under the rules as they are now?"
    )
    yes = Option(
        id="yes",
        label="Yes: record them and go on",
        next=kind,
        short="Yes: record them and go on",
        effect="Delivery records the rules as they are now for this project, and the step goes on.",
    )
    options = [yes, PAUSE]
    required_shown = any(d.startswith(f"{profile.REQUIRED}:") for d in diffs)
    basis = CiBasis(required=tuple(sorted(rules.required_checks))) if required_shown else None
    headline = (  # the branch, whatever its length, is named in a part
        "Go on under the target branch's merge rules as they are now on GitHub? They differ from what Delivery "
        f"recorded for this project, and the {kind} step waits on your answer."
    )
    parts = [Part(label="Target branch", text=target), Part(label="What changed", text="; ".join(lines))]
    result = ask(kind, Wording(text, headline, parts, ""), cause, options, subject="reserved")
    cast("Question", result.question).ci_basis = basis
    return result, rules


# The remedies the account and push failures name, as github/account.py and git/access.py word them.
_SIGN_IN = re.compile(
    r"gh holds no account (.+?) on .*(\s+Sign it in with: (gh auth login --hostname \S+), or name [^\n]*)", re.DOTALL
)
_PUSH_URL = re.compile(r"'s remote (\S+) .*(\s+Give it (.+?): (git -C .+?))\s*$", re.DOTALL)
_NO_GH = "; install the GitHub CLI and sign in"


def _remedy(exc: AccountMissing | PushRefused) -> tuple[str, str]:
    """What *exc* names to do before the rerun, in the stop notice's words, and the text of *exc* naming it.

    Both are empty where it names nothing to do.
    """
    said = str(exc)
    if isinstance(exc, PushRefused):
        if not (found := _PUSH_URL.search(said)):
            return "", ""
        remote, cut, url, command = found.groups()
        url = "a push URL without a password or token" if url == "one without" else url
        return f"Give the remote {remote} {url} (`{command}`)", cut
    if found := _SIGN_IN.search(said):
        login, cut, command = found.groups()
        first = (
            f"Sign {login} in to gh in a terminal (`{command}`), or name another account in the project's GitHub "
            "account setting"
        )
        return first, cut
    if "gh is not installed" in said:
        cut = _NO_GH if _NO_GH in said else ""
        return "Install the GitHub CLI (gh) and sign in to it in a terminal (`gh auth login`)", cut
    return "", ""


def failed(c: Change, exc: Exception, now: datetime) -> StepResult:
    """Map provider and remote Git failures: a refused sign-in or push stops with what to do; the rest retry."""
    kind = c.step.kind
    if isinstance(exc, AccountMissing | PushRefused):  # its text names the account, the cause and the fix (TD-402)
        error, subject = (ErrorKind.AUTH, "gh") if isinstance(exc, AccountMissing) else (ErrorKind.GATE, "ssh")
        why = "Delivery cannot reach GitHub as this project's account."
        said = f"{why} Once it can, run the step again"
        whole = failure(exc)
        result = blocked(failures.cause_key(error, kind, subject), said, whole, now, why)
        stop, (first, cut) = cast("Stop", result.stop), _remedy(exc)
        stop.first = first  # read before the rerun; the reason and its log keep the whole failure
        stop.evidence = whole.replace(cut, "", 1) if cut else whole  # the remedy shows once, as what to do first
        return result
    if isinstance(exc, ProviderError) and exc.code == FailureCode.AUTHENTICATION_REQUIRED:
        first = "Sign in again in a terminal (`gh auth login`, or `gh auth refresh`)"  # read before the rerun
        said = f"GitHub refused Delivery's sign-in. {first}, then run the step again"
        why = "GitHub refused Delivery's sign-in."
        result = blocked(failures.cause_key(ErrorKind.AUTH, kind, "gh"), said, failure(exc), now, why)
        cast("Stop", result.stop).first = first
        return result
    if isinstance(exc, ProviderError) and exc.code == FailureCode.CONFLICT and not exc.retry_safe:
        reason = failure(exc)
        said = "GitHub refused Delivery's change with a conflict that trying again cannot resolve."
        stop = Stop(
            kind=ErrorKind.GATE,
            reason=reason,
            explanation=said,
            evidence=reason,
            action="Resolve it in GitHub",
            resume="GitHub agrees",
            at=now,
        )
        return StepResult(exit=Exit.STOP, reason=reason, stop=stop)
    cause = failures.cause_key(classify(exc), kind, "github" if isinstance(exc, ProviderError) else "git")
    reason = failure(exc)  # the classification above reads str(exc): the notes and streams never change it
    said = f"{type(exc).__name__}: {exc}"  # retries sign it without the notes, whose partial output varies
    return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, classified=said, wake_at=now + timedelta(minutes=1))


def classify(exc: Exception) -> ErrorKind:
    """A typed transport failure is the environment's episode; any other provider or Git failure is a defect."""
    if isinstance(exc, ProviderError):
        if exc.code == FailureCode.RATE_LIMITED:
            return ErrorKind.CAPACITY
        return ErrorKind.NETWORK if exc.code in _TRANSPORT else ErrorKind.TOOLING
    if isinstance(exc, RemoteGitTimeout) or getattr(exc, "timed_out", False):
        return ErrorKind.NETWORK
    return failures.transient(str(exc)) or ErrorKind.TOOLING


_TRANSPORT = frozenset({FailureCode.UNAVAILABLE, FailureCode.TIMEOUT, FailureCode.RESPONSE_UNKNOWN})


def run(step: Step, ctx: Ctx, c: Change) -> tuple[Change, StepResult]:
    """Run one engine step; a typed provider or remote Git failure becomes its exit."""
    try:
        return step(ctx, c)
    except (ProviderError, RemoteGitError) as exc:
        return c, failed(c, exc, ctx.now)


def landed(ctx: Ctx, c: Change, pr: PullRequest) -> StepResult | None:
    """Validate a terminal merge before releasing its queue claim; otherwise ask or keep waiting."""
    if not pr.merged:
        return pending(Waiting.GITHUB, f"PR #{pr.number} is not confirmed merged", ctx.poll())
    if why := delivery_target.mismatch(c, pr, ctx.repository):
        c.stop = delivery_target.stop(c, why, ctx.now)
        return StepResult(exit=Exit.ASK, question=delivery_target.question(c, why))
    c.queue = None
    return None


def pr_state(gh: Provider, repository: str, c: Change, offered: str | None = None) -> Seen:
    """The PR's terminal state for the scheduler, None when unreadable; reads the conversation only for consent."""
    if c.names.pr is None or not repository or c.finished_at:
        return None, False
    try:
        pr = gh.read_pull_request(repository, c.names.pr)
        if pr.merged and delivery_target.mismatch(c, pr, repository):
            return "misdelivered", False
        state: PrState = "merged" if pr.merged else pr.state
        if state != "open" or not loop.waiting_consent(c):
            return state, False
        items = gh.read_conversation(repository, pr.number)
        opened = [s.item.id for s in conversation.open_items(c, items, gh.viewer)]
    except ProviderError, SettingsUnset:  # an unset account observes nothing, as unreachable GitHub does
        return None, False
    return state, loop.consent_moved(c, offered, pr.head_sha, opened)


def observe(store: Store, repo: Path, slug: str) -> Seen:
    """The PR's terminal state of one Change, read from GitHub with the profile's provider."""
    c = store.read(slug)
    if c.names.pr is None:
        return None, False
    prof = store.read_profile() or Profile()
    offered = next((e.get("head") for e in reversed(store.events(slug)) if e.get("event") == "merge-offer"), None)
    gh = profile.provider(prof, repo, github_writer.of(store, repo))
    return pr_state(gh, profile.value(prof, profile.REPO), c, offered)
