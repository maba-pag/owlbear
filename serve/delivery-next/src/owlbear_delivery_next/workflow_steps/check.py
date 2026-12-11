"""Person-only check environments: the host launches the Builder's recipe, verifies readiness and disposes of it."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psutil

from owlbear_delivery_next.change_contracts import evidence, failures
from owlbear_delivery_next.change_contracts.models import VISUAL, ErrorKind, Exit, StepKind, Task, Waiting, free_id
from owlbear_delivery_next.change_flow import asking, loop, worktree
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import processes

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from owlbear_delivery_next.change_contracts.models import Change, Environment, PersonCheck

READY_WITHIN = 60.0
GRACE = 5.0
WITHIN = 600.0  # seconds per install or preparation command
PIDFILE = "env.pid"  # the launched recipe's pid, written by its wrapper before the recipe runs
PORT = "{port}"  # a recipe's placeholder for the port Delivery picks per launch (TD-40)
type Action = Literal["launch", "keep", "dispose", "settle"]
type Pids = dict[int, float | None]
type Found = dict[int, str]
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback never goes through a proxy


class PrepareError(Exception):
    """A check cannot start on its test copy; its result says why."""

    def __init__(self, result: loop.StepResult) -> None:
        super().__init__(result.reason)
        self.result = result


def free_port() -> int:
    """A port no local listener holds now, as the kernel hands it out; the launch takes it right away (TD-40)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def url(e: Environment) -> str:
    """The launch's readiness URL: the recipe's ``ready_url`` with its picked port."""
    return e.ready_url.replace(PORT, str(e.port)) if e.port is not None else e.ready_url


def unanswered(e: Environment, proc: subprocess.Popen[bytes] | None, log: Path, since: int) -> str:
    """Why a launch failed when nothing answered at its URL, with all it wrote to *log* past its size *since*.

    One that exited says so with its status; one still running may ignore its assigned port.
    """
    try:
        said = log.read_bytes()[since:].decode(errors="replace").strip() or "nothing"
    except FileNotFoundError:
        said = "nothing"
    if proc is not None and proc.returncode is not None:
        return f"the preview exited with status {proc.returncode} before it answered at {url(e)}; it printed: {said}"
    why = f"the preview did not answer on its assigned port {e.port} at {url(e)}; it may use a fixed port"
    return f"{why}; it printed: {said}"


def size(log: Path) -> int:
    """The bytes *log* holds before a launch appends to it."""
    return log.stat().st_size if log.is_file() else 0


def journal(log: Callable[[dict[str, Any]], None], pids: Pids) -> None:
    """Persist started PIDs first, so the host finds them if this runner dies."""
    log({"event": "pids", "at": datetime.now(UTC).isoformat(), "pids": {str(p): t for p, t in pids.items()}})


@dataclass(frozen=True)
class Ran:
    """One command's end: its exit status (None when it did not finish in time or did not start), time, output."""

    exit: int | None
    seconds: float
    output: str  # whole: stdout and stderr together
    why: str = ""  # why it has no exit: it did not start, or did not finish in time


@dataclass(frozen=True)
class CommandResult:
    """The observed result of one journaled command, including successful trial evidence."""

    reason: str
    output: str
    exit_code: int | None
    elapsed_seconds: float


def run(argv: list[str], cwd: Path, log: Callable[[dict[str, Any]], None], env: Mapping[str, str] | None = None) -> str:
    """Run one command the owner made known in its own group, within ``WITHIN``; a note if it failed, else empty."""
    done, cmd = execute(argv, cwd, log, WITHIN, env), shlex.join(argv)
    if done.exit is None:
        return done.why
    return f"`{cmd}` failed: {done.output.strip()}" if done.exit else ""


def measured(
    argv: list[str], cwd: Path, log: Callable[[dict[str, Any]], None], env: Mapping[str, str] | None = None
) -> CommandResult:
    """Keep trial evidence from the same journaled executor used by checks and repairs."""
    done, cmd = execute(argv, cwd, log, WITHIN, env), shlex.join(argv)
    output = done.output.strip()
    if done.exit is None:
        reason = f"{done.why} in {cwd}; it printed: {output or 'nothing'}"
    else:
        reason = f"`{cmd}` failed: {output}" if done.exit else ""
    return CommandResult(reason, output, done.exit, done.seconds)


def execute(
    argv: list[str],
    cwd: Path,
    log: Callable[[dict[str, Any]], None],
    within: float,
    env: Mapping[str, str] | None = None,
) -> Ran:
    """Run one command the owner made known in its own group, within *within* seconds, keeping all it printed.

    Its leader waits on its stdin until the journal holds it; a runner that dies first closes the pipe, and the command
    never runs.
    """
    cmd, start = shlex.join(argv), time.monotonic()
    try:
        proc = subprocess.Popen(  # noqa: S603 - argument vector of a command the owner made known
            ("/bin/sh", "-c", 'read -r _ && exec "$@" </dev/null', "sh", *argv), cwd=cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, env=env,
        )  # fmt: skip
    except OSError as exc:
        _diagnostic(log, "check-command-failed", f"`{cmd}` in {cwd}", exc)
        return Ran(None, 0.0, "", f"`{cmd}` did not start: {failure(exc)}")
    born = created(proc.pid)
    try:
        journal(log, {proc.pid: born})
        release(proc)
        out, _ = proc.communicate(timeout=within)
    except subprocess.TimeoutExpired as exc:
        _diagnostic(log, "check-command-failed", f"`{cmd}` in {cwd}", exc)
        said = (exc.output or b"").decode(errors="replace")
        return Ran(None, time.monotonic() - start, said, f"`{cmd}` took over {within:.0f} s")
    finally:  # timed out, interrupted or done: nothing of its group outlives the command
        _end(proc, born, log, f"`{cmd}` in {cwd}")
    return Ran(proc.returncode, time.monotonic() - start, out.decode(errors="replace"))


def _diagnostic(log: Callable[[dict[str, Any]], None], kind: str, where: str, exc: Exception) -> None:
    log(
        {
            "event": kind,
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "reason": f"{where}: {failure(exc)}",
        }
    )


def _end(proc: subprocess.Popen[bytes], born: float | None, log: Callable[[dict[str, Any]], None], where: str) -> None:
    """Kill the command's group unless its id may name a newer one, then collect its output.

    An unreaped leader still holds its id, so a command over time or interrupted is killed without a lookup. Once it is
    reaped, a member of the group must be found; an unlisted table leaves the members to the step's leftover lookup.
    """
    ours = proc.returncode is None
    if not ours:
        try:
            ours = bool(members(proc.pid, born))
        except processes.UnlistedError as exc:
            _diagnostic(log, "check-observation-failed", f"looking for processes of {where}", exc)
    if ours:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.communicate(timeout=5)  # an escaped child may hold the pipe open


def action(c: Change, *, live: bool, paths: Mapping[str, str]) -> Action | None:
    """What the host does with the Change's environment; dispose and settle come before any other writer."""
    e = c.env
    if e is None:
        return None
    person = next((p for p in c.checks if p.id == e.check), None)
    known = (person is not None and person.served) or e.check == VISUAL  # a not-served check has no environment
    stale = (c.step.kind, c.step.task) != (StepKind.CHECK, e.check)
    if c.finished_at or not known or stale or loop.owner_gated(c) or c.amending is not None:  # rerun relaunches
        return "dispose"
    if person is None:
        if c.intent.abandoned_at or c.stop is not None:
            return "dispose"  # a terminal exit of the visual task; done moves the step on
        return "keep" if live and e.ready_at else "launch"  # the runner captures and settles the visual check
    a = person.answer
    if a and a.inputs and evidence.check_valid(a.inputs, evidence.check_inputs(c, person, paths)):
        return "settle"  # by the result's recorded inputs (P5), whichever launch it was given for
    return "keep" if live and e.ready_at else "launch"


def owned(e: Environment, pid: int) -> bool:
    """The process belongs to the host-started check environment, which the host disposes of itself."""
    if pid in e.pids:
        return True
    try:
        return e.pgid is not None and e.pgid in {os.getpgid(pid), os.getsid(pid)}
    except OSError:
        return False


def capturing(c: Change) -> bool:
    """The visual check's environment answers and the runner captures and judges it."""
    e = c.env
    return bool(e and e.check == VISUAL and e.ready_at) and (c.step.kind, c.step.task) == (StepKind.CHECK, VISUAL)


def fingerprints(c: Change, person: PersonCheck) -> dict[str, str]:
    """Current fingerprints of the paths one person-only check depends on; the tree id when it declares none."""
    root = Path(c.names.worktree)
    if not (c.names.worktree and root.is_dir()):
        return {}
    return worktree.fingerprints(root, person.paths) if person.paths else {evidence.TREE: worktree.tree(root)}


def declared(c: Change) -> dict[str, str]:
    """Current fingerprints of every declared check's paths, against which a recorded answer stays valid."""
    return {k: v for p in c.checks for k, v in fingerprints(c, p).items()}


def answers(url: str) -> bool:
    """Whether the local readiness URL answers without an error status."""
    try:
        with _LOCAL.open(url, timeout=2) as response:
            return response.status < 400  # noqa: PLR2004 - HTTP error range
    except OSError, ValueError:
        return False


def created(pid: int) -> float | None:
    """Start time of a live process, None when unreadable; an unknown start is never signalled."""
    with contextlib.suppress(psutil.Error):
        return psutil.Process(pid).create_time()
    return None


def members(pgid: int, leader: float | None = None) -> Found:
    """Live members of a recorded leader's group and session; none once its id names a newer process.

    The leader starts its own session, so a job-control job in another group of it is a member too.
    """
    return processes.members({pgid: leader})


def remaining(
    e: Environment, alive: processes.Observe = processes.alive, group: Callable[..., Found] = members
) -> Found:
    """Recorded PIDs alive or unobservable, and every live member of the recorded group and session."""
    found: Found = {p: "" for p, t in e.pids.items() if alive(p, t) is not False}
    return found | (group(e.pgid, e.pids.get(e.pgid)) if e.pgid else {})


def taken(e: Environment, leader: int) -> Pids:
    """The recorded PIDs and every live member of the leader's group and session, each with its start time."""
    return e.pids | {p: created(p) for p in members(leader, e.pids.get(leader))}


def unready(
    e: Environment, proc: subprocess.Popen[bytes] | None, *, log: Callable[[dict[str, Any]], None]
) -> Environment:
    """A launch that never answered, with its group's members recorded for disposal to prove them its own.

    Its leader is gone at most a moment ago, too soon for the group's or session's id to be another's.
    """
    if proc is not None and e.pgid:
        try:
            return e.model_copy(update={"pids": taken(e, e.pgid)})
        except processes.UnlistedError as exc:
            _diagnostic(log, "check-observation-failed", f"check {e.check} after {url(e)}, group {e.pgid}", exc)
    return e


def _proven(e: Environment, found: Found) -> bool:
    """Whether the members are still the launch's: a process recorded with its start time is one, started by then.

    The leader's recorded time bounds its start. Without such a member, or with its start unreadable, the group's or
    session's id may have ended and been taken by another's leader since.
    """

    def started_by(pid: int, bound: float) -> bool:
        with contextlib.suppress(psutil.Error, OSError):
            return processes.started(pid) <= bound + 1.0
        return False

    return any(p in found and t is not None and started_by(p, t) for p, t in e.pids.items())


def dispose(e: Environment) -> Found:
    """Signal the group, its session's other members and the recorded PIDs, TERM then KILL; return what remains.

    A group and session whose members are not proven the launch's are never signalled; they remain.
    """
    left: Found = {}
    proven = False
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, 2.0)):
        if not (left := remaining(e)):
            return {}
        found = members(e.pgid, e.pids.get(e.pgid)) if e.pgid and e.pgid not in {os.getpgrp(), os.getsid(0)} else {}
        proven = proven or _proven(e, found)  # read before any signal; once proven, the id is the launch's
        processes.kill(e.pids, sig)
        for send, target in [(os.killpg, e.pgid), *((os.kill, p) for p in found)] if found and proven else []:
            with contextlib.suppress(OSError):
                send(target, sig)
        end = time.monotonic() + wait
        while (left := remaining(e)) and time.monotonic() < end:
            time.sleep(0.2)
    return left


def start(
    e: Environment, root: Path, log: Path, env: Mapping[str, str] | None = None, pidfile: Path | None = None
) -> subprocess.Popen[bytes] | None:
    """Spawn the recipe as leader of its own session and group; *env* is a test copy's isolated environment.

    Its leader, a shell, waits on its stdin: it becomes the recipe only once ``release`` says the group is recorded, so
    a host or runner that stops in between leaves no recipe. With *pidfile*, the shell first writes its pid there. The
    recipe's ``{port}`` becomes the launch's picked port.
    """
    try:
        argv = [a.replace(PORT, str(e.port)) if e.port is not None else a for a in shlex.split(e.command)]
        if pidfile is not None:
            pidfile.unlink(missing_ok=True)
        record = 'echo $$ > "$0" && ' if pidfile is not None else ""
        argv = ["/bin/sh", "-c", f'{record}read -r _ && exec "$@" </dev/null', str(pidfile or "sh"), *argv]
        with log.open("ab") as out:
            proc = subprocess.Popen(  # noqa: S603 - argument vector of the Builder's launch recipe
                argv,
                cwd=root / e.directory,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
    except OSError, ValueError:
        return None
    threading.Thread(target=proc.wait, daemon=True).start()  # reaps the leader whenever it ends
    return proc


def release(proc: subprocess.Popen[bytes]) -> None:
    """Let a wrapped launch become its recipe; call only once its group is recorded."""
    if proc.stdin is not None:
        with contextlib.suppress(OSError), proc.stdin:
            proc.stdin.write(b"go\n")


def recovered(e: Environment, pidfile: Path) -> Environment:
    """A launch whose group was never recorded, with its leader's pid from *pidfile* and the file's time as its start.

    No file, or one older than the launch, leaves *e* unchanged. The time bounds the leader's start, so disposal never
    signals a pid that a newer process took over.
    """
    try:
        st = pidfile.stat()
    except FileNotFoundError:
        return e
    if e.launched_at is None or st.st_mtime < e.launched_at.timestamp() - 1:
        return e
    text = pidfile.read_text().strip()
    if not (text.isascii() and text.isdigit()) or int(text) <= 0:
        msg = f"{pidfile} holds {text!r}, not a process id"
        raise ValueError(msg)
    pid = int(text)
    return e.model_copy(update={"pgid": pid, "pids": e.pids | {pid: st.st_mtime}})


def ready(e: Environment, proc: subprocess.Popen[bytes], *, log: Callable[[dict[str, Any]], None]) -> Pids | None:
    """Wait for the readiness URL; return the group's PIDs once it answers, else None."""
    end = time.monotonic() + READY_WITHIN
    while time.monotonic() < end and proc.returncode is None:
        if answers(url(e)):
            try:
                return taken(e, proc.pid)
            except processes.UnlistedError as exc:
                _diagnostic(log, "check-observation-failed", f"check {e.check} at {url(e)}, group {proc.pid}", exc)
        time.sleep(0.5)
    return None


def pending(c: Change, e: Environment) -> loop.StepResult:
    """The check waits on the owner once its environment answers; the visual check waits on its capture."""
    if e.check == VISUAL:
        reason = f"capturing {len(c.brief.visual)} visual states at {url(e)}"
        return loop.StepResult(exit=Exit.PENDING, waiting=Waiting.REVIEWER, reason=reason)
    person = next(p for p in c.checks if p.id == e.check)
    reason = f"{'; '.join(person.steps) or person.id} · {url(e)}{again(c, person)}"
    return loop.StepResult(exit=Exit.PENDING, waiting=Waiting.PERSON_CHECK, who="you", reason=reason)


def again(c: Change, person: PersonCheck) -> str:
    """What changed since the check's earlier answer, which it asks again for; empty when nothing did."""
    a = person.answer
    if a and a.inputs and (what := evidence.changed(a.inputs, evidence.check_inputs(c, person, declared(c)))):
        return f" · asked again: changed {', '.join(what)}"
    return ""


def failed(reason: str) -> loop.StepResult:
    """Preparation or readiness failed: the check is prepared again."""
    cause = failures.cause_key(ErrorKind.PROJECT_ENV, StepKind.CHECK, "environment")
    return loop.StepResult(exit=Exit.RETRY, cause=cause, reason=reason)


def failed_cleanup(result: loop.StepResult, reason: str) -> loop.StepResult:
    """Show cleanup failure without discarding an existing stop's remediation gate."""
    if result.exit != Exit.STOP:
        return failed(reason)
    result.reason = f"{result.reason}\n{reason}"
    if result.stop is not None:
        result.stop.reason = result.reason
        if result.stop.explanation:  # the cleanup's failure is more evidence for the stop that holds it apart
            result.stop.evidence = "\n".join(filter(None, [result.stop.evidence, reason]))
            asking.shows(result.stop, reason)  # logged whole as its own entry (`runner`)
    return result


def settle(c: Change, now: datetime, paths: Mapping[str, str]) -> Change:
    """A pass moves on, judged against the current *paths*; a fail goes back to build with the owner's note (H2)."""
    person = next(p for p in c.checks if p.id == c.step.task)
    answer = person.answer
    if answer is None or answer.passed:
        reason = f"{person.id} passed for you at {now:%H:%M}"
        return loop.apply(c, loop.StepResult(exit=Exit.DONE, reason=reason, paths=dict(paths)), now)
    tasks = c.plan.tasks if c.plan else []
    last = tasks[-1] if tasks else Task(id="t0", title="")
    fix = Task(
        id=free_id(tasks),
        title=f"Fix: the check {person.id} failed for the owner",
        scope=list(c.brief.scope),
        checks=last.checks,
        origin="person-check",
        detail=answer.text,
    )
    cause = failures.cause_key(ErrorKind.CHECKS, StepKind.CHECK, person.id)
    result = loop.StepResult(
        exit=Exit.BACK, back_to=StepKind.BUILD, cause=cause, reason=f"{person.id} failed for you", fix_task=fix
    )
    after = loop.apply(c, result, now)
    for p in after.checks:
        if p.id == person.id and p.answer:
            p.answer.inputs = None  # a settled failure settles no later round
    return after
