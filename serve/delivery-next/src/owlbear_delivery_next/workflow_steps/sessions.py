"""One runner's agent sessions: run them in the profile's runtime, log their usage, and run fresh read-only judges."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind, Stop
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.runtimes import loop_owner, ref_writes, sdk_adapter, session_result
from owlbear_delivery_next.settings import roles
from owlbear_delivery_next.workflow_steps import disposable, lookup, ro_installs, watched

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.state_store.store import Lock, Store
    from owlbear_delivery_next.state_store.update_source import UpdateSource

type Result = loop.StepResult
type Keep = Callable[[list[session_result.Run]], None]  # takes runs once their checks pass, before the cleanup
GRANT: int | None = None  # the agent sessions this runner may run at once; set from --sessions (TD-336)
NOT_RUN = "not run: a judge of an earlier wave may still run"


class SessionGrantError(Exception):
    """A session asked for under a grant of 0: a scheduling bug, refused before any adapter starts (TD-336)."""

    def __init__(self, label: str) -> None:
        super().__init__(f"Delivery started {label} with no session slot granted to its step")

    def result(self, now: datetime) -> Result:
        """The stop that hands the bug to the owner."""
        stop = Stop(
            kind=ErrorKind.STATE,
            reason=str(self),
            explanation=f"{self}.",
            action='Report this scheduling bug; "Done: run the step again" on the Changes page runs the step again '
            "with a new grant",
            resume='You pressed "Done: run the step again"',
            at=now,
        )
        return loop.StepResult(exit=Exit.STOP, reason=stop.reason, stop=stop)


def granted(label: str) -> int:
    """How many sessions may run at once; none under a grant of 0."""
    if GRANT == 0:
        raise SessionGrantError(label)
    return GRANT or sys.maxsize


class UsageUnreadError(session_result.ReturnedRunError):
    """A session whose model check could not run; its run is never processed unless the owner accepts it."""

    def __init__(self, run: session_result.Run, label: str = "") -> None:
        super().__init__(run.usage_unread)
        self.run = run
        self.label = label  # a judge's session label, such as brief-challenge; empty for the step's own session
        self.worktree: Path | None = None  # set for an agent step's own session, whose result may be held (TD-56)
        self.runs: list[session_result.Run] = [run]  # a judges' round: every run, in order, for what the caller keeps


def out(text: str) -> None:
    """One line on the runner's output."""
    sys.stdout.write(text + "\n")


def memory(store: Store | UpdateSource) -> Path | None:
    """The project's memory folder in the shared repository (TD-72); none without one, so the clone stays clean."""
    if store.shared is None:
        return None
    folder = store.shared.memory_path(store.name)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def previous(store: Store, slug: str, session: str | None) -> dict[int, float | None]:
    """PIDs earlier runners persisted for *session*; they remain in the activity log when a runner is killed."""
    pids = [e.get("pids", {}) for e in store.events(slug) if e.get("event") == "pids" and e.get("session") == session]
    return {int(p): c for found in pids for p, c in found.items()}


def run(_store: Store | UpdateSource, cfg: sdk_adapter.Session, *, hold: bool = False) -> session_result.Run:
    """Run one agent session through the SDK, screenshots included (C7).

    The unknown model stops the Change for the owner (TD-94), unless the caller *holds* the run to decide it with
    others, as a visual round does. The store is not used here; the pack runs inject this function with it.
    """
    granted(cfg.job or str(cfg.kind))
    done = loop_owner.run(sdk_adapter.run(cfg))
    if unread(done) and not (hold and held(done)):
        raise UsageUnreadError(done, cfg.job)
    return done


def held(done: session_result.Run) -> bool:
    """A judge's verdict whose model is unknown, which its round decides with the owner; any other ending gates."""
    return unread(done) and done.ending == "result" and done.payload is not None


def log_held(store: Store, lock: Lock, labels: list[str], runs: list[session_result.Run]) -> None:
    """Log the held verdicts once their round and its question are saved, so a failed log never loses the gate."""
    for label, done in zip(labels, runs, strict=True):
        if held(done):
            logged(store, lock, store.read(lock.slug), done, {"kind": label, "exit": "held"})


def unread(done: session_result.Run) -> bool:
    """Its model is unknown while its processes are confirmed gone; else the termination stop wins.

    A voided read-only run is not: its violation or unread inspection decides the step, its usage is logged as it is.
    A known wrong model is not either: it reruns once after a wait (TD-94).
    """
    confirmed = done.termination and done.termination.confirmed
    voided = (
        done.ending in {"read-only-write", "shared-git-changed", "read-only-unread"} or done.model_check == "mismatch"
    )
    return bool(done.usage_unread and confirmed and not voided)


def logged(store: Store, lock: Lock, change: Change, done: session_result.Run, fields: dict[str, object]) -> None:
    """Log one session's step event and add its usage and tool calls to the Change, whose log may later drop them.

    A held run's usage and tool calls were added when its gate logged it.
    """
    step = account(change, done, fields)
    store.write(lock, change)
    announce(store, lock, change.slug, step)


def announce(store: Store, lock: Lock, slug: str, step: dict[str, object]) -> None:
    """Log a step event and print it; called only once the Change that step settled is durable."""
    store.log(lock, slug, step)
    out(json.dumps(step, default=str))


def announce_all(store: Store, lock: Lock, slug: str, steps: list[dict[str, object]]) -> None:
    """Announce the step events a settled result left behind, in order."""
    for step in steps:
        announce(store, lock, slug, step)


def deferrable(done: session_result.Run) -> bool:
    """A run confirmed gone with its usage read: a child may keep it to count it with its settlement (pending_child)."""
    return bool(done.termination and done.termination.confirmed) and not unread(done)


def first_failure(failed: Sequence[tuple[Result, session_result.Run]]) -> Result:
    """The failure a round of several judges ends on: an unconfirmed end first, then another stop, else the first."""
    left = [r for r, run in failed if not (run.termination and run.termination.confirmed)]
    return (left or [r for r, _ in failed if r.exit == Exit.STOP] or [r for r, _ in failed])[0]


def count_unread(store: Store, lock: Lock, change: Change, runs: Sequence[session_result.Run], label: str) -> None:
    """Count those of a round's *runs* that are unread and that no gate counts (TD-54); none is kept as a verdict."""
    fields = {"kind": change.step.kind, "exit": Exit.ASK, "label": label}
    if steps := [account(change, run, fields) for run in runs if unread(run)]:
        store.write(lock, change)
        announce_all(store, lock, change.slug, steps)


def account(change: Change, done: session_result.Run, fields: dict[str, object]) -> dict[str, object]:
    """Add one session's usage and tool calls to the Change in memory and return its step event; nothing is written."""
    step = {"event": "step", "at": datetime.now(UTC).isoformat(timespec="seconds"), "session": done.session_id}
    step |= fields | {"ending": done.ending, "head": done.head, "usage": done.usage, "model": done.model_check}
    step |= {"detail": done.detail} if done.ending != "result" and done.detail else {}  # #894: the whole error
    step |= {"usage_unread": done.usage_unread} if done.usage_unread else {}
    step |= {"subagents": done.subagents} if done.subagents else {}  # within the usage, never added to the spend
    step["termination"] = dataclasses.asdict(done.termination) if done.termination else None
    if not (done.termination and done.termination.confirmed):  # #951: Recent activity shows why, whole
        step.setdefault("reason", session_result.unverified(done.termination))
    if done.usage.get("error") != "held":
        change.spend = change.spend.plus(done.usage, done.session_id)
        change.tool_use = change.tool_use.plus(done.tool_calls, done.wrong)
    return step


def reviewer(  # noqa: PLR0913, PLR0917 - the session is made in the read-only worktree of the source
    store: Store, lock: Lock, change: Change, source: Path, made: Callable[[Path], sdk_adapter.Session], label: str
) -> Result:
    """One fresh read-only reviewer session over the message *made* gives; its verdict as a step result."""
    return review_run(store, lock, change, source, made, label)[0]


def review_run(  # noqa: PLR0913, PLR0917 - the visual review has its own result schema
    store: Store,
    lock: Lock,
    change: Change,
    source: Path,
    made: Callable[[Path], sdk_adapter.Session],
    label: str,
    *,
    submit: tools.Spec = tools.REVIEW,
    settings: Settings | None = None,
    keep: Keep | None = None,
) -> tuple[Result, session_result.Run]:
    """The reviewer session's verdict and its run, whose payload is the submitted review; *settings* a snapshot.

    *keep* takes the run once its read-only checks pass, before the cleanup after it can fail, and settles its
    accounting with its Change instead (see pending_child).
    """

    def one(at: Path) -> list[tuple[str, sdk_adapter.Session]]:
        return [(label, dataclasses.replace(made(at), submit=submit))]

    return judges(store, lock, change, source, one, settings, keep=keep)[0]


def judges(  # noqa: PLR0913, PLR0917 - the round's settings snapshot
    store: Store,
    lock: Lock,
    change: Change,
    source: Path,
    made: Callable[[Path], list[tuple[str, sdk_adapter.Session]]],
    settings: Settings | None = None,
    *,
    hold: bool = False,
    keep: Keep | None = None,
) -> list[tuple[Result, session_result.Run]]:
    """Fresh read-only judges in the read-only worktree of *source*, together.

    *made* builds the judges' sessions in that worktree. *settings* is the round's snapshot, so what is recorded is what
    ran. A judge left running stops the Change ahead of another's unread usage; otherwise an unread run is gated and
    nothing is processed (TD-54), unless *hold* keeps it for the round's own decision (TD-94). Each judge's Spotter
    checks a state change through the round's own lookup, settled with the runs before their cleanup, its picker
    counted on the Change (#925).
    """
    settings = settings or store.settings()
    look_limit = watched.needed(
        settings
    )  # each judge is watched: an unset Spotter setting asks before any judge starts
    labels: list[str] = []
    asked = lookup.Asked(store, lock, lambda: change)

    def fresh(at: Path) -> list[sdk_adapter.Session]:
        cfgs = []
        for label, cfg in made(at):
            role = roles.chosen(settings, label)
            session_id, model, effort = f"{lock.slug}-{label}-{uuid.uuid4().hex[:8]}", role.model, role.effort
            journal = sdk_adapter.Journal(event=cfg.journal.event, now=cfg.journal.now)  # never the judged step's
            labels.append(label)
            cfgs.append(
                dataclasses.replace(
                    cfg, role=cfg.role or roles.SESSIONS[label], kind=StepKind.REVIEW, session_id=session_id,
                    resume=False, checks=(), model=model, effort=effort, context=role.context, fresh=cfg.message,
                    limit=roles.limit(settings, label), subagents=roles.subagents(settings, label),
                    user=roles.user_config(settings), previous={}, journal=journal, worktree=at,
                    policy=Policy(at, write=False), judging=label in tools.VERDICTS, job=label,
                    watch=watched.watching(store, lock, label, settings, at, out, look_limit, asked),
                )
            )  # fmt: skip
        return cfgs

    def ran(cfgs: list[sdk_adapter.Session]) -> list[session_result.Run]:
        if len(cfgs) == 1:
            return [run(store, cfgs[0], hold=hold)]
        return _waves(cfgs, lambda left: store.log(lock, change.slug, {"event": "wave", "at": _at(), "left": left}))

    runs = isolated(store, lock, change, source, fresh, lambda cfgs: asked.settled(lambda: ran(cfgs)), keep=keep)
    judged = []
    for label, done in zip(labels, runs, strict=True):  # state writes one at a time, under the lock
        verdict = session_result.to_result(done, StepKind.REVIEW, datetime.now(UTC), change.step.kind)
        if not unread(done) and not (keep is not None and deferrable(done)):
            logged(store, lock, change, done, {"kind": label, "exit": verdict.exit})
        judged.append((verdict, done))
    left = any(not (r.termination and r.termination.confirmed) for r in runs)
    if (first := next((r for r in runs if unread(r) and not (hold and held(r))), None)) and not left:
        gate = UsageUnreadError(first, labels[runs.index(first)])
        gate.runs = runs
        raise gate
    return judged


def isolated(  # noqa: PLR0913, PLR0917 - the sessions are made for, and run in, the worktree it prepares
    store: Store,
    lock: Lock,
    change: Change,
    source: Path,
    make: Callable[[Path], list[sdk_adapter.Session]],
    go: Callable[[list[sdk_adapter.Session]], list[session_result.Run]],
    *,
    keep: Keep | None = None,
) -> list[session_result.Run]:
    """Run read-only sessions in the Change's read-only worktree at *source*'s HEAD; refs they change void their runs.

    It stays for the next session. When Delivery may not reset it, or its last sessions' processes are not confirmed
    gone, no session runs: every run is refused. *keep* takes each run once its checks pass, before the cleanup after
    it.
    """
    copy = disposable.prepare(source, store, change.slug)
    if isinstance(copy, str):
        return _refused(store, lock, change, copy, make(source))
    note = ro_installs.ready(store, lock, change, copy.path)
    return _within(store, lock, change, copy, _noted(make(copy.path), note), go, keep=keep)


def _noted(cfgs: list[sdk_adapter.Session], note: str) -> list[sdk_adapter.Session]:
    """The sessions told which dependencies could not be installed, so a failing check is not taken for the code's."""
    if not note:
        return cfgs
    return [
        dataclasses.replace(c, message=f"{c.message}\n\n{note}", fresh=f"{c.fresh}\n\n{note}" if c.fresh else "")
        for c in cfgs
    ]


def _refused(
    store: Store, lock: Lock, change: Change, why: str, cfgs: list[sdk_adapter.Session]
) -> list[session_result.Run]:
    at = datetime.now(UTC).isoformat(timespec="seconds")
    store.log(lock, change.slug, {"event": "read-only-refused", "at": at, "why": why})
    done = Termination(confirmed=True)  # no session started
    return [session_result.Run(c.session_id, "read-only-refused", detail=why, termination=done) for c in cfgs]


def _within(  # noqa: PLR0913, PLR0917 - the sessions run in the prepared copy
    store: Store,
    lock: Lock,
    change: Change,
    copy: disposable.Copy,
    cfgs: list[sdk_adapter.Session],
    go: Callable[[list[sdk_adapter.Session]], list[session_result.Run]],
    *,
    keep: Keep | None = None,
) -> list[session_result.Run]:
    with ref_writes.watching(copy.watch):
        disposable.begin(store.root / "changes" / change.slug, copy.path)
        try:
            runs = go(cfgs)
        except UsageUnreadError as exc:
            _closed(store, lock, change, copy, [exc.run], keep)
            if len(cfgs) > 1 or unread(exc.run):
                raise
            return [exc.run]  # voided: the violation, not the unread usage, decides the step
        _closed(store, lock, change, copy, runs, keep)
        return runs


def _closed(  # noqa: PLR0913, PLR0917 - the copy its runs ran in, and who keeps them before the cleanup
    store: Store, lock: Lock, change: Change, copy: disposable.Copy, runs: list[session_result.Run], keep: Keep | None
) -> None:
    """Void runs whose inspection failed or changed the repository or its shared Git settings, then clean up.

    The runs as checked go to *keep* first, so a log or cleanup that fails afterwards never loses a paid run; that
    failure is raised as it is.
    """
    at, ids = datetime.now(UTC).isoformat(timespec="seconds"), [r.session_id for r in runs]
    ending, reason, event = _inspection(copy)
    if ending is not None:
        for r in runs:
            r.ending, r.payload, r.first, r.head, r.detail = ending, None, None, None, reason
    try:
        if keep is not None:
            keep(runs)
    finally:
        if event:
            store.log(lock, change.slug, event | {"at": at, "sessions": ids})
        if all(r.termination and r.termination.confirmed for r in runs):
            disposable.settled(store.root / "changes" / change.slug)


def _inspection(copy: disposable.Copy) -> tuple[session_result.Ending | None, str, dict[str, object]]:
    try:
        changes = disposable.tampered(copy)
        moved = [] if changes else disposable.changed(copy)
    except ref_writes.RefWatchError as exc:
        reason = f"the read-only Git ref writes could not be read: {failure(exc)}"
        return "read-only-unread", reason, {"event": "read-only-unread", "reason": reason}
    except (OSError, subprocess.SubprocessError) as exc:
        reason = f"the shared Git config and hooks could not be read: {failure(exc)}"
        return "read-only-unread", reason, {"event": "read-only-unread", "reason": reason}
    if changes:
        reason = f"a read-only step changed shared Git settings: {'; '.join(changes)}"
        return "shared-git-changed", reason, {"event": "read-only-tampered", "changes": changes}
    if moved:
        reason = f"a read-only step changed the repository: {', '.join(moved)}"
        return "read-only-write", reason, {"event": "read-only-violation", "refs": moved}
    return None, "", {}


def _at() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _waves(cfgs: list[sdk_adapter.Session], told: Callable[[int], None]) -> list[session_result.Run]:
    """Judges together in plan order, at most the grant at once (TD-336); *told* gets how many are left per wave.

    After a wave whose session is not confirmed gone no further wave starts: the rest are not run, so the round
    stops on that session and never reaches a verdict.
    """
    size, runs = granted(cfgs[0].job or str(cfgs[0].kind)), list[session_result.Run]()
    for first in range(0, len(cfgs), size):
        if any(not (r.termination and r.termination.confirmed) for r in runs):
            break
        if size < len(cfgs):
            told(len(cfgs) - first)
        runs += loop_owner.run(_together(cfgs[first : first + size]))
    done = Termination(confirmed=True)  # never started
    rest = [session_result.Run(c.session_id, "error", detail=NOT_RUN, termination=done) for c in cfgs[len(runs) :]]
    return runs + rest


async def _together(cfgs: list[sdk_adapter.Session]) -> list[session_result.Run]:
    """Every judge runs to its own end, teardown included, before any error of one goes on."""
    done = await asyncio.gather(*(sdk_adapter.run(cfg) for cfg in cfgs), return_exceptions=True)
    if error := next((d for d in done if isinstance(d, BaseException)), None):
        raise error
    return [d for d in done if not isinstance(d, BaseException)]
