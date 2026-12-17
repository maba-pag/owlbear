"""One bounded worker session on the installed Copilot CLI; it ends at a result-tool call or deadline (D4 §3.2, P4).

Session lifecycle, events, permissions and teardown live here; Delivery tool handlers live in ``runtimes.step_tools``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import psutil
from copilot import CopilotClient, RuntimeConnection
from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.permissions import decide, view
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import data_repo, pds_skill, preload, processes
from owlbear_delivery_next.local_system.mask import redact
from owlbear_delivery_next.local_system.processes import Termination, verdict
from owlbear_delivery_next.runtimes import (
    lessons,
    sdk_spend,
    sdk_teardown,
    session_config,
    session_register,
    shell_waits,
    step_budget,
    step_decisions,
    step_input,
    subagents,
    tool_workers,
)
from owlbear_delivery_next.runtimes.command_marks import opened as session_options
from owlbear_delivery_next.runtimes.copilot_cli import cli_path
from owlbear_delivery_next.runtimes.model_choices import takes_effort
from owlbear_delivery_next.runtimes.results import Gate
from owlbear_delivery_next.runtimes.sdk_teardown import CALL
from owlbear_delivery_next.runtimes.sdk_teardown import call as _call
from owlbear_delivery_next.runtimes.sdk_usage import USAGE_PAUSE, unexpected_models, unproven, unread, usage_read
from owlbear_delivery_next.runtimes.session_result import PROVEN, Run, limit_reached, note_quota
from owlbear_delivery_next.runtimes.step_tools import StepTools

if TYPE_CHECKING:
    from copilot import CopilotSession, PermissionRequest, PreToolUseHookInput, PreToolUseHookOutput
    from copilot.session_events import SessionEvent, ToolExecutionCompleteData, ToolExecutionStartData

    from owlbear_delivery_next.runtimes.session_result import Ending

Journal = session_config.Journal
Session = session_config.Session

DEADLINES = {StepKind.PLAN: 1800.0, StepKind.BUILD: 2400.0, StepKind.REVIEW: 1200.0, StepKind.CHECK: 1800.0}  # TD-286
ROLES = {StepKind.PLAN: "planner", StepKind.BUILD: "builder", StepKind.REVIEW: "reviewer", StepKind.CHECK: "preparer"}
POLL = 5.0
START = 60.0  # runtime start, session create or resume
NOW_EVERY = 1.0  # seconds between now-line writes


def runtime_env() -> dict[str, str]:
    """Keep the runner's shared data view out of the step's runtime."""
    return {key: value for key, value in os.environ.items() if key != data_repo.VIEW}


def agent(kind: StepKind, *, ui: bool = False, role: str = "", judging: bool = False, job: str = "") -> dict[str, Any]:
    """Return the role's custom agent from the package's ``agents/`` prose, with its tools and preloaded skills."""
    role = role or ROLES[kind]
    meta, body = preload.agent_file(role, job)
    return {
        "name": meta["name"],
        "description": meta["description"],
        "prompt": body.strip(),
        "tools": [*preload.tools(role, job), *tools.results(role, ui=ui, judging=judging)],
        "skills": list(preload.required(role, ui=ui, job=job)),
    }


def role_of(cfg: Session) -> str:
    """The session's agent role: its own, else its step kind's."""
    return cfg.role or ROLES[cfg.kind]


class _Step(StepTools):
    def __init__(self, cfg: Session, loop: asyncio.AbstractEventLoop) -> None:
        self.cfg, self.loop, self.run, self.proc = cfg, loop, Run(cfg.session_id, checks=cfg.checks), None
        self.session_errors: list[str] = []
        self.client: CopilotClient | None = None
        self.turn = self.idle = False
        self.memory_calls: set[str] = set()  # the Memory server's calls in flight, which a result's teardown awaits
        self.billed: dict[str, Any] = {"error": "not read"}  # usage before this invocation's first send
        self.session: CopilotSession | None = None  # kept as soon as it opens, even if the first send fails
        self.sending = False  # a first message was sent or attempted, so a model may have run
        self.gate = Gate(cfg, self.run, self.log, self._wake)
        self.changed = asyncio.Event()
        self.shown = float("-inf")  # monotonic time of the last now-line write
        self.created = False  # this invocation created its session, so the runtime preloads the role's skills
        self.preloaded: set[str] = set()  # skills the runtime loaded from Delivery's folder before the first turn
        self.checked = False  # the preload was checked at the first turn
        self.skills = preload.directory()  # the folder its skills load from
        wanted = pds_skill.wanted(role_of(cfg), ui=cfg.ui)
        self.pds = pds_skill.choose(cfg.worktree) if wanted else None  # the project's PDS skill (#777)
        self.watch = subagents.Watch(allowed=cfg.subagents)
        self.launch = dict[str, str]()  # a subagent's agent id -> the call that launched it
        self.requests: set[asyncio.Task[None]] = set()
        self.workers = tool_workers.Workers()
        self.metered = ""  # this run's id in the spend ledger once its session opened (``sdk_spend``)
        self.spent: dict[str, Any] = {}  # its usage read after its tasks settled, for the spend ledger

    @property
    def done(self) -> bool:
        return self.gate.done

    def _wake(self) -> None:
        self.loop.call_soon_threadsafe(self.changed.set)

    def log(self, **event: object) -> None:
        """Journal *event*; once the session opened it names that session and its role, so its stage can be told."""
        who = {"session": self.run.session_id, "role": role_of(self.cfg)} if self.session is not None else {}
        self.cfg.journal.event({"at": datetime.now(UTC).isoformat(timespec="seconds"), **who, **event})

    def finish(self, ending: Ending, payload: tools.Args | None = None, detail: str = "", classified: str = "") -> None:
        self.gate.finish(ending, payload, detail, classified)

    def parent(self, ev: SessionEvent) -> str | None:
        """Return the subagent's launching call, or None for the step's own agent.

        An agent id no start announced stands for itself so the gate can reject its events.
        """
        aid = getattr(ev, "agent_id", None)
        return self.launch.get(aid, aid) if aid else None

    def on_event(self, ev: SessionEvent) -> None:  # noqa: C901 - one branch per family
        kind = getattr(ev.type, "value", str(ev.type))
        if kind == "assistant.turn_start":
            self.turn = True
            self.preload_checked()
            self.model_seen(getattr(ev.data, "model", None), self.parent(ev))
        elif kind == "skill.invoked":
            self.skill_seen(ev.data)
        elif kind == "session.idle" and self.turn:
            self.turn = False
            step_budget.idled(self)
        elif kind == "tool.execution_start":
            data = cast("ToolExecutionStartData", ev.data)
            if getattr(data, "mcp_server_name", None) == preload.MEMORY:
                self.memory_calls.add(data.tool_call_id)
            self.now(getattr(ev.data, "tool_name", "") or "tool", getattr(ev.data, "arguments", None))
        elif (
            kind == "tool.execution_complete"
            and (call_id := cast("ToolExecutionCompleteData", ev.data).tool_call_id) in self.memory_calls
        ):
            self.memory_calls.remove(call_id)
            self._wake()
        elif kind in {"session.quota_observation", "session.error"}:
            note_quota(self.run, kind, ev.data)
            if kind == "session.error":
                message = getattr(ev.data, "message", "") or ""
                stack = getattr(ev.data, "stack", "") or ""
                self.session_errors.extend(filter(None, (message, stack if stack not in message else "")))
        elif kind == "session.auto_mode_resolved":
            self.gate.wrong_model("the runtime resolved auto")
        elif kind == "assistant.message":
            self.model_seen(getattr(ev.data, "model", None), self.parent(ev))
        elif kind == "assistant.usage":
            self.call_seen(ev.data, self.parent(ev))
        elif kind.startswith("subagent."):
            self.subagent_seen(kind, ev)

    def subagent_seen(self, kind: str, ev: SessionEvent) -> None:
        """Any built-in may run when the role allows it (TD-374); any other start voids the step; Auto is a wrong model.

        Each end is journaled as it arrives, so a runner killed later keeps what its subagents did.
        """
        data = ev.data
        if kind == "subagent.started":
            if (aid := getattr(ev, "agent_id", None)) and (call := getattr(data, "tool_call_id", None)):
                self.launch[aid] = call
            why = self.watch.started(data)
            self.log(event="subagent-started", agent=getattr(data, "agent_name", ""), allowed=not why)
            if why == "auto":
                self.gate.wrong_model("a subagent ran on auto")
            elif why:
                self.gate.revoke(why)
        elif (
            kind in {"subagent.completed", "subagent.failed"}
            and (ended := self.watch.ended(data, kind.removeprefix("subagent."))) is not None
        ):
            self.log(event="subagent", **ended)

    def call_seen(self, data: object, parent: str | None) -> None:
        """One billed call: Auto voids the step for anyone (TD-53); an allowed subagent's is counted as its own."""
        if getattr(data, "is_auto", None):
            self.gate.wrong_model(f"a {'subagent ' if parent else ''}call ran on auto")
            return
        if not self.watch.call(data, parent):
            self.model_seen(getattr(data, "model", None), parent)

    def skill_seen(self, data: object) -> None:
        """Note a skill the runtime loaded; a preload from Delivery's folder counts toward the role's skills."""
        trigger = getattr(getattr(data, "trigger", None), "value", getattr(data, "trigger", None))
        name, path = getattr(data, "name", "") or "", getattr(data, "path", "") or ""
        if trigger == "context-load" and path and preload.loaded(path, self.skills, self.pds):
            self.preloaded.add(name)
        self.log(event="skill", name=name, trigger=trigger)

    def _required(self) -> tuple[str, ...]:
        return preload.required(role_of(self.cfg), ui=self.cfg.ui, job=self.cfg.job, pds=self.pds)

    def preload_checked(self) -> None:
        """At a created session's first turn, every skill of the role is loaded, or the step ends (item 6)."""
        if self.checked or not self.created:
            return
        self.checked = True
        if absent := [s for s in self._required() if s not in self.preloaded]:
            self.gate.revoke(f"skills not preloaded: {', '.join(absent)}")

    def model_seen(self, model: str | None, parent: str | None) -> None:
        """Void the step when its own agent runs on another model (TD-94) or a subagent runs that may not (TD-374)."""
        if model and parent and model.lower() == "auto":
            self.gate.wrong_model("a subagent ran on auto")
        elif model and parent:
            if not self.watch.owns(parent):  # an allowed subagent's own turns are its model's, not the step's
                why = "no allowed start announced it" if self.watch.allowed else "no subagent may run"
                self.gate.revoke(f"a subagent ran; {why}")
        elif model and self.cfg.model and model != self.cfg.model:
            self.gate.wrong_model(f"a turn ran on {model}, the step needs {self.cfg.model}")

    def now(self, tool: str, arguments: object) -> None:
        """Overwrite the now line with this tool call, at most once per ``NOW_EVERY`` seconds."""
        if (t := time.monotonic()) - self.shown < NOW_EVERY:
            return
        self.shown = t
        at = datetime.now(UTC).isoformat(timespec="seconds")
        with contextlib.suppress(OSError):  # the now line is a hint; a failed write never ends the step
            self.cfg.journal.now({"tool": tool, "summary": summary(tool, arguments), "at": at})

    def pre_tool(self, data: PreToolUseHookInput, _invocation: object) -> PreToolUseHookOutput | None:
        return shell_waits.capped(data)

    def permission(
        self, request: PermissionRequest, _invocation: object
    ) -> PermissionDecisionApproveOnce | PermissionDecisionReject:
        req = view(request)
        user = self.cfg.user
        offered = frozenset(preload.tools(role_of(self.cfg), self.cfg.job))
        reason = decide(self.cfg.policy, req, offered, memory=user.memory)
        name = (req.tool or req.kind).lower()
        if reason is None:
            self.run.denied.pop(name, None)
            return PermissionDecisionApproveOnce()
        reason = redact(reason)
        self.run.deny(name, reason)
        denied = [redact(str(p)) for p in req.paths]
        self.log(event="denied", kind=req.kind, request=denied, reason=reason)
        return PermissionDecisionReject(feedback=f"Denied: {reason}")

    def record(self, *pids: int | None, keep: bool = False) -> None:
        """Keep each new PID with its start time, None when unreadable, and persist it at once (F4)."""
        new: dict[int, float | None] = {}
        for pid in (p for p in pids if p and p not in self.run.pids):
            try:
                new[pid] = processes.started(pid)
            except psutil.NoSuchProcess:
                new.update({pid: None} if keep else {})
            except psutil.Error, OSError:
                new[pid] = None
        self.run.pids.update(new)
        if new:
            self.log(event="pids", session=self.run.session_id, pids={str(p): c for p, c in new.items()})

    def runtime(self, client: CopilotClient) -> None:
        self.proc = self.proc or getattr(client, "_cli_process", None)  # The SDK exposes no public runtime PID.
        self.run.runtime_pid = self.run.runtime_pid or getattr(self.proc, "pid", None)
        self.record(self.run.runtime_pid, keep=True)

    def record_tree(self) -> None:
        with contextlib.suppress(psutil.Error, OSError, ValueError):
            self.record(*(k.pid for k in psutil.Process(self.run.runtime_pid or -1).children(recursive=True)))

    async def snapshot(self, session: CopilotSession, budget: step_budget.Budget) -> None:
        await step_budget.snapshot(self, session, budget, POLL)

    def options(self) -> dict[str, Any]:
        cfg = self.cfg
        role = agent(self.cfg.kind, ui=self.cfg.ui, role=self.cfg.role, judging=self.cfg.judging, job=self.cfg.job)
        role["skills"] = list(self._required())  # with the project's PDS skill, if any
        if self.watch.allowed:
            role["tools"].append(subagents.LAUNCHER)
            role["prompt"] += (
                "\n\nDelegation: task may start only these built-in agent_type values: "
                f"{', '.join(subagents.BUILTINS)}. "
                f"You are {role['name']}, the current session's custom role, not a subagent type. "
                "Never pass your own role name or another custom role to task. "
                "Give each built-in worker a bounded brief with the evidence it needs and your permission boundaries."
            )
        memory = preload.memory(cfg.memory, cfg.memory_voter)
        return {
            "permissions": {"on_request": self.permission},
            "hooks": {
                "handlers": {
                    # the cap on shell waits
                    "on_pre_tool_use": self.pre_tool,
                },
                "enable_repository_hooks": False,  # a project's agent hooks never run in a step (TD-142)
                "enable_host_hooks": False,  # nor the owner's own Copilot-folder hooks or a plugin's hooks
            },
            "tools": {
                "definitions": self.tools(),
                "excluded_tools": ["ask_user"],  # autopilot: the owner is asked only through ask_question (N4, N10)
            },
            "agents": {
                "definitions": [role | {"infer": False}],  # the role never starts itself as a subagent
                "selected": role["name"],
                "excluded_builtin_agents": [] if self.watch.allowed else list(subagents.BUILTINS),
            },
            "skills": {
                "directories": preload.folders(  # plus the owner's own when on (D-01M5YE505DY18G63VH483CNZZ4)
                    role_of(cfg), ui=cfg.ui, job=cfg.job, user=cfg.user.skills, pds=self.pds
                ),
                "included_builtin_skills": [],  # nor the runtime's bundled skills: only the role's own (TD-134)
            },
            "mcp": {"servers": {preload.MEMORY: {"type": "local", **memory}} if memory else {}},
            # D-01M69EBRBBW97001KZ43C0BJM1: never the runtime's default
            "state": {"memory": {"enabled": self.cfg.user.memory}},
            "inference": {
                "reasoning_effort": self.cfg.effort,
                "context_tier": "long_context" if self.cfg.context == "long" else None,
            },
            "execution": {"limits": {"max_ai_credits": self.cfg.credit_limit}} if self.cfg.credit_limit else None,
            "events": {"on_event": self.on_event},
            "enable_config_discovery": False,  # nor its or the user's agents and skills (TD-167, TD-274)
            "working_directory": str(self.cfg.worktree),
            "model": self.cfg.model,
        }

    def replace(self) -> str | None:
        """The resumed session is absent: replace it only once every earlier recorded process is observed gone."""
        current = self.run.pids
        self.run.pids = dict(self.cfg.previous) | current
        prior = verdict(self.cfg.previous, processes.alive)
        self.log(event="session-missing", previous=sorted(self.cfg.previous), gone=prior.confirmed)
        if not prior.confirmed:
            states = ((prior.survivors, "still present"), (prior.unknown, "in an unknown state"))
            seen = "; ".join(f"{', '.join(map(str, pids))} {state}" for pids, state in states if pids)
            self.finish("missing", detail=f"session missing; earlier processes are not observed gone: {seen}")
            return None
        self.run.pids = current
        if (sid := self.cfg.journal.replaced()) is None:
            self.finish("missing", detail="session missing again")
        else:
            return sid
        return None

    async def wait(self, session: CopilotSession) -> None:
        await step_budget.wait(
            self, session, self.cfg.limit or DEADLINES.get(self.cfg.kind, 2400.0), time.monotonic, POLL
        )


NOW_LIMIT = 80  # characters of the now line's summary


def summary(tool: str, arguments: object) -> str:
    """One short, redacted line for a tool call: ``ran <command>`` or ``<tool> <target>``."""
    args = arguments if isinstance(arguments, dict) else {}
    target = next((args[k] for k in ("path", "file_path", "pattern", "query", "url") if args.get(k)), "")
    text = f"ran {args['command']}" if args.get("command") else f"{tool} {target}"
    text = " ".join(redact(str(text)).split())
    return text if len(text) <= NOW_LIMIT else text[: NOW_LIMIT - 1] + "…"


async def _open(client: CopilotClient, st: _Step) -> CopilotSession | None:
    """Resume or create the session and send the first message; the answer counts as delivered once acknowledged.

    A resumed session's transcript is read before its pending answer is sent, whatever was recorded locally;
    an unread transcript sends nothing.
    """
    cfg, opts = st.cfg, st.options()
    if cfg.effort and not await takes_effort(client, cfg.model):
        opts["inference"].pop("reasoning_effort")  # the runtime refuses any effort for such a model
        st.log(event="effort-omitted", model=cfg.model, effort=cfg.effort)
    sid, message, resumed, resent, exposure = cfg.session_id, cfg.message, False, True, None
    if cfg.resume and await _call(client.get_session_metadata(sid), "session lookup") is not None:
        session = await _call(client.resume_session(sid, **opts), "session resume", START)
        st.session, resumed = session, True
        try:
            events = await _call(session.get_events(), "transcript read")
        except Exception as exc:  # noqa: BLE001 - an unobserved transcript never authorizes a resend
            said = "transcript read failed ({}); the answer was not resent"
            st.finish("unread", detail=said.format(sdk_spend.failed(exc)), classified=said.format(type(exc).__name__))
            return session
        if lessons.sent(events, message):
            message, resent = step_decisions.resumed(step_input.CONTINUE, cfg.kind), False
    else:
        if cfg.resume:
            if (new := st.replace()) is None:
                return None
            sid, message = new, cfg.fresh
        who = session_register.owner(cfg.kind.value, cfg.role, cfg.job, cfg.worktree)  # noted before it exists
        st.run.session_id = sid = await asyncio.to_thread(session_register.claimed, sid, who, cfg.session_id)
        session = await _call(client.create_session(session_id=sid, **opts), "session create", START)
        st.session, st.created = session, True
        message, exposure = lessons.opening(role_of(cfg), cfg.memory, pds_skill.noted(message, st.pds), st.log)
    await session_options(session, cfg.worktree, cfg.user, st.log)  # D-01M5YE55W7P4A6PS8YZV8K7J6A
    st.log(event="session", id=sid, resumed=resumed, resent=resent, runtime=st.run.runtime_pid)
    st.billed = await usage_read(session, cfg.model) if resumed else {}
    await sdk_spend.meter(client, st, sid, role_of(cfg))
    extra = {"attachments": list(cfg.attachments)} if cfg.attachments else {}  # e.g. visual screenshots
    st.sending = True
    await _call(session.send(message, **extra), "send")
    lessons.shown(exposure, sid, st.log)
    cfg.journal.delivered()
    return session


def _refused(cfg: Session) -> str:
    """Why the step cannot start: it names no model (TD-32), or Delivery's skills for its role are missing."""
    if not cfg.model:
        return "wrong model: the step names no model (TD-32)"
    if gaps := preload.missing(role_of(cfg), ui=cfg.ui, job=cfg.job):
        return f"Delivery's worker skills are missing: {', '.join(gaps)}"
    return ""


async def run(cfg: Session) -> Run:
    """Open or resume the session, send the message, await its result and tear down within bounds."""
    st = _Step(cfg, asyncio.get_running_loop())
    who = session_register.owner(cfg.kind.value, cfg.role, cfg.job, cfg.worktree)
    return await session_register.around(cfg.session_id, who, _run(st), lambda: st.run.session_id)


async def _run(st: _Step) -> Run:
    cfg = st.cfg
    if refused := _refused(cfg):
        st.finish("error", detail=refused)
        st.run.termination = Termination(confirmed=True)
        return st.run
    interrupted = True
    try:
        async with sdk_teardown.managed(st):  # its teardown reads a cut-short run's usage
            try:
                async with asyncio.timeout((cfg.limit or DEADLINES.get(cfg.kind, 2400.0)) + START + CALL):
                    client = st.client = CopilotClient(
                        mode="coding-agent",
                        runtime=RuntimeConnection.for_spawned_stdio(path=cli_path(), env=runtime_env()),
                        observability={"log_level": "info"},
                    )
                    await _call(client.start(), "runtime start", START)
                    st.runtime(client)
                    session = await _open(client, st)
                    if session is not None:
                        await st.wait(session)
            except TimeoutError as exc:  # retries classify its message alone, as before (R7)
                st.finish("deadline", detail=failure(exc) if str(exc) else "step deadline", classified=str(exc))
            except Exception as exc:  # noqa: BLE001 - any SDK failure ends the step with retry after teardown
                st.finish("error", detail=sdk_spend.failed(exc), classified=f"{type(exc).__name__}: {exc}")
            session = st.session
            st.run.usage = await usage_read(session, cfg.model) if session else {}
            limit_reached(st.run, cfg.credit_limit)
            st.run.subagents = st.watch.report()
            await _proven(st, session)
        if st.session_errors:
            # An event need not end the turn. Retain its text without changing how the ending is classified.
            st.run.classified = st.run.classified or st.run.detail or "session error"
            st.run.detail = "\n".join(filter(None, [st.run.detail, *st.session_errors]))
        interrupted = False
    finally:
        sdk_spend.metered(st, interrupted=interrupted)
    return st.run


async def _proven(st: _Step, session: CopilotSession | None) -> None:
    """Settle the model check from the usage alone: verified, mismatch or unknown (TD-94).

    Every usage read is checked for models nobody may use. A processed ending needs its own model's tokens to have
    grown; the usage is read once more before it counts as unknown, since one read may come before the runtime's
    metrics catch up. A mismatch, found here or by an event meanwhile, is final.
    """
    if not st.sending:
        return
    for again in (False, True):
        if wrong := sorted(set(unexpected_models(st.billed, st.run.usage, st.cfg.model)) - st.watch.child_models()):
            st.gate.wrong_model(f"the usage names {', '.join(wrong)}, the step needs {st.cfg.model}")
        if st.run.model_check == "mismatch":
            return
        why, proof = unread(st.billed, st.run.usage), unproven(st.billed, st.run.usage, st.cfg.model)
        if again or why or not proof or st.run.ending not in PROVEN:
            break
        await asyncio.sleep(USAGE_PAUSE)
        # _open sets sending only after storing the opened session on st.
        st.run.usage = await usage_read(cast("CopilotSession", session), st.cfg.model)
    st.run.usage_unread = why or (proof if st.run.ending in PROVEN else "")
    st.run.model_check = "unknown" if why or proof else "verified"
    if st.run.usage_unread:
        st.log(event="usage-unread", reason=st.run.usage_unread)
