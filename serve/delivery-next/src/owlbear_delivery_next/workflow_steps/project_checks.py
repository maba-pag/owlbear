"""Prove a project's first check command and settle it with the owner."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import check_hint
from owlbear_delivery_next.change_contracts.failures import cause_key
from owlbear_delivery_next.change_contracts.models import Answer, ErrorKind, Option, Part, StepKind
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_flow import loop, worktree
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.workflow_steps import check, engine

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import Any

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.state_store.store import Lock, Store

ROOT = "."
PREFIX = cause_key(ErrorKind.GATE, StepKind.PLAN, "checks-")
RETRY_FAILED = (
    "The check command this Change's first task set up did not pass when Delivery ran it again in a clean copy"
)


@dataclass(frozen=True)
class Trial:
    """One install or check run in the detached worktree."""

    package: str
    command: str
    result: check.CommandResult

    def status(self) -> str:
        """The exit and duration, or the executor's diagnosis when no exit was observed."""
        if self.result.exit_code is None:
            return self.result.reason.partition("; it printed: ")[0]
        return f"exit {self.result.exit_code} after {self.result.elapsed_seconds:.0f} s"

    def line(self) -> str:
        """Identify this command and what happened when it ran."""
        return f"`{self.command}` in {self.package}: {self.status()}"


@dataclass(frozen=True)
class Proof:
    """The candidate and every command actually run, including an install that prevented the check."""

    commit: str
    command: str
    installs: tuple[Trial, ...]
    checked: Trial | None

    @property
    def last(self) -> Trial:
        """The last run, which is the check unless installation failed first."""
        return self.checked or self.installs[-1]

    @property
    def passed(self) -> bool:
        """The check ran and exited successfully."""
        return self.checked is not None and self.checked.result.exit_code == 0

    def output(self) -> str:
        """All the output, with the command identified when more than one ran."""
        if not self.installs:
            return self.last.result.output
        runs = (*self.installs, self.checked) if self.checked is not None else self.installs
        return "\n\n".join(f"{run.line()}\n{run.result.output}" for run in runs)

    def rejection(self) -> str:
        """Return the builder's field error for a failed proof."""
        why = self.last.status() if self.checked is not None else f"install {self.last.line()}"
        return (
            f"checks[0]: Delivery ran it in a clean copy of your commit: {why} - make it pass there: "
            f"it must install what it needs beyond the detected install commands\n{self.output()}"
        ).rstrip()


def prove(repo: Path, commit: str, package: str, command: str, log: Callable[[dict[str, Any]], None]) -> Proof:
    """Run a check and its detected installs in a fresh detached copy of one commit."""
    with TemporaryDirectory(prefix="owlbear-check-") as root:
        at = Path(root) / "repo"
        worktree.git(repo, "worktree", "add", "--quiet", "--detach", str(at), commit)
        try:
            return _prove(at, commit, package, command, log)
        finally:
            worktree.git(repo, "worktree", "remove", "--force", str(at))
            worktree.git(repo, "worktree", "prune")


def _prove(at: Path, commit: str, package: str, command: str, log: Callable[[dict[str, Any]], None]) -> Proof:
    def run(home: str, cmd: str) -> Trial:
        result = check.measured(["/bin/sh", "-c", check_hint.qualified(home, cmd)], at, log)
        log({
            "event": "project-check-proof", "head": commit, "package": home, "command": cmd,
            "exit_code": result.exit_code, "elapsed_seconds": result.elapsed_seconds,
        })  # fmt: skip
        return Trial(home, cmd, result)

    detected = Profile(entries=profile.package_entries(at))
    installed: list[Trial] = []
    for home, install in worktree.installs(detected, [package]):
        tried = run(home, install)
        installed.append(tried)
        if tried.result.exit_code != 0:
            return Proof(commit, command, tuple(installed), None)
    return Proof(commit, command, tuple(installed), run(package, command))


def gates(cause: str | None) -> bool:
    """Whether *cause* is this gate's: no check command is confirmed for the Change's scope."""
    kind, _, rest = (cause or "").partition(":")
    return kind == ErrorKind.GATE and rest.partition(":")[2].startswith("checks-")


def profile_for(store: Store, lock: Lock, change: Change, repo: Path) -> Profile | None:
    """Provide confirmed checks when covered; otherwise apply the latest check answer, if any."""
    prof = store.read_profile() or Profile()
    if not _uncovered(prof, change.brief.scope):
        return _covered(change, prof)
    latest = next((q for q in reversed(change.questions) if gates(q.cause)), None)
    command = next((p.text for p in latest.parts if p.label == "Command"), "") if latest else ""
    option = latest.answer.option if latest and latest.answer else None
    if command and option == "yes":
        return _covered(change, _confirm(store, lock, change, prof, command))
    if command and option == "no":
        path = Path(change.names.worktree)
        proof = prove(repo, worktree.head(path), ROOT, command, lambda e: store.log(lock, change.slug, e))
        now = datetime.now(UTC)
        store.write(lock, loop.apply(change, decision(change.step.kind, proof, now), now))
        return None
    if change.step.kind == StepKind.PLAN:
        entries = {k: e for k, e in prof.entries.items() if not k.startswith("check:")}
        return prof.model_copy(update={"entries": entries})
    return prof


def settle(store: Store, change: Change, now: datetime) -> None:
    """Close a Change's checks question another Change's answer made needless."""
    q = loop.open_question(change)
    if q is None or not gates(q.cause):
        return
    if (prof := store.read_profile()) is not None and not _uncovered(prof, change.brief.scope):
        why = "the project's check commands were confirmed on another Change"
        q.answer = Answer(option="settled", text=why, at=now)
        q.effect_observed_at, change.outcome = now, None


def _packages(prof: Profile) -> set[str]:
    return {key.removeprefix("check:") for key in prof.entries if key.startswith("check:")}


def _homes(prof: Profile, scope: Sequence[str]) -> set[str]:
    """The packages whose checks the scope's tasks run: per path its deepest holding package and those inside it."""
    packages = _packages(prof)
    if not scope:
        return packages or {ROOT}
    homes: set[str] = set()
    for path in scope:
        holding = [d for d in packages if PurePosixPath(path).is_relative_to(d)]
        inside = {d for d in packages if PurePosixPath(d).is_relative_to(path)}
        deepest = {max(holding, key=lambda d: len(PurePosixPath(d).parts))} if holding else set()
        homes |= deepest | inside or {ROOT}
    return homes


def _uncovered(prof: Profile, scope: Sequence[str]) -> list[str]:
    """Every unconfirmed package of the project once the scope touches one, with the root when the scope needs it."""
    homes, covered = _homes(prof, scope), {p for p, _ in worktree.checks(profile.vouched(prof))}
    if ROOT in covered or homes <= covered:
        return []
    return sorted((_packages(prof) | (homes & {ROOT})) - covered)


def _covered(change: Change, prof: Profile) -> Profile:
    vouched = profile.vouched(prof)
    checks = dict(worktree.checks(vouched))
    for task in change.plan.tasks if change.plan else []:
        if not task.checks:
            homes = {ROOT} if ROOT in checks else _homes(prof, task.scope or change.brief.scope)
            if homes <= checks.keys():
                task.checks = [check_hint.qualified(home, checks[home]) for home in sorted(homes)]
    return vouched if change.step.kind == StepKind.PLAN else prof


def _confirm(store: Store, lock: Lock, change: Change, prof: Profile, command: str) -> Profile:
    def observed(key: str) -> bool:
        return key == "check:." or key.startswith("install:")

    entries = {k: e for k, e in prof.entries.items() if not observed(k) or profile.is_confirmed(e)}
    detected = profile.package_entries(Path(change.names.worktree))
    entries.update({k: e for k, e in detected.items() if observed(k) and k not in entries})
    saved = profile.confirm(prof.model_copy(update={"entries": entries}), "check:.", command, datetime.now(UTC))
    _save(store, lock, change.slug, saved)
    return saved


def _cause(command: str) -> str:
    """Bind the question's cause to the command it shows."""
    return PREFIX + hashlib.sha256(command.encode()).hexdigest()[:12]


def decision(kind: StepKind, proof: Proof, now: datetime) -> loop.StepResult:
    """Ask with a passing proof, or stop when a command that passed before no longer does."""
    cause = _cause(proof.command)
    if not proof.passed:
        detail = f"`{proof.command}` at {proof.commit}: {proof.last.status() if proof.checked else proof.last.line()}"
        return engine.blocked(cause, RETRY_FAILED, f"{detail}\n\n{proof.output()}".rstrip(), now)
    headline = (
        "Use the check command this Change set up for every task of this project's Changes? "
        "Delivery ran it once and it passed. Nothing more is built until you answer."
    )
    ran = "\n".join(
        [
            f"{proof.last.status()}, in a clean copy of this Change at {proof.commit}",
            *(f"Installed first: {trial.line()}" for trial in proof.installs),
        ]
    )
    output = "\n".join(proof.last.result.output.splitlines()[-20:]) or "It printed nothing."
    parts = [
        Part(label="Command", text=proof.command),
        Part(label="Delivery's run", text=ran),
        Part(label="End of its output", text=output),
        Part(
            label="Before a task counts as done",
            text="A builder runs this command on the task's commit, and every task of every Change of this project "
            "waits for it to pass. What it leaves out is tested only in CI before merge.",
        ),
    ]
    options = [
        Option(
            id="yes",
            label="Yes, use it: if it is wrong or slow, every task fails or slows with it",
            next="retry",
            short="Yes, use it",
            effect="Delivery saves it to the project profile and gives it to this Change's remaining tasks.",
        ),
        Option(
            id="no",
            label="No: pause this Change; nothing more is built until the project has a check command you confirm",
            next="pause",
            short="No: pause this Change",
            effect="The Change pauses. Resume asks again.",
        ),
    ]
    text = "\n\n".join([headline, *(f"{p.label}: {p.text}" for p in parts)])
    return engine.ask(kind, engine.Wording(text, headline, parts, proof.output()), cause, options, subject="reserved")


def _save(store: Store, lock: Lock, slug: str, prof: Profile) -> None:
    """Save the profile; if it fails, the next run applies the answer again."""
    notice = store.write_profile(prof)
    at = datetime.now(UTC).isoformat(timespec="seconds")
    store.log(lock, slug, {"event": "profile-confirmed", "at": at, "key": "check:."})
    if notice:
        store.log(lock, slug, {"event": "profile-unpublished", "at": at, "notice": notice})
