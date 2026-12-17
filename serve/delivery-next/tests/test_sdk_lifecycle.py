"""The real SDK step lifecycle with synthetic clients, journals and process identities; no signals are sent."""

import asyncio
import contextlib
import dataclasses
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import psutil
import pytest
import uvicorn
from copilot import JsonRpcError
from copilot.session_events import ToolExecutionCompleteData, ToolExecutionStartData
from playwright.sync_api import Error, sync_playwright

from owlbear_delivery_next.change_contracts.models import Brief, Change, Exit, Plan, Step, StepKind, Task
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.tools import BuildResult, Worktree
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.local_system import processes
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.preload import MEMORY
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import (
    loop_owner,
    sdk_adapter,
    sdk_spend,
    sdk_teardown,
    session_register,
    step_budget,
)
from owlbear_delivery_next.runtimes.session_result import to_result
from owlbear_delivery_next.state_store import spend_ledger
from owlbear_delivery_next.state_store.database import StoreError
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import sessions

ROOT, CHILD = 4242, 4243
NOW = datetime(2026, 10, 24, tzinfo=UTC)


class _World:
    def __init__(self):
        self.live = {}
        self.births = {ROOT: 111.0, CHILD: 112.0}
        self.signals = []
        self.events = []
        self.steps = []
        self.stop_calls = self.disconnects = self.cancels = 0
        self.hold_start = self.hold_stop = self.child = self.reuse = False
        self.stop_cancelled = False
        self.has_pid = True
        self.stop_error = self.usage_error = None
        self.fail_event = None
        self.status_error = None
        self.status_hang = False
        self.status_calls = 0
        self.journal_error = OSError("synthetic journal failure")
        self.entered_start = asyncio.Event()
        self.entered_stop = asyncio.Event()
        self.release_start = asyncio.Event()
        self.release_stop = asyncio.Event()
        self.proc_effects = []
        self.proc = SimpleNamespace(
            pid=ROOT,
            terminate=lambda: self.proc_effects.append("terminate"),
            kill=lambda: self.proc_effects.append("kill"),
        )
        self._cli_process = None
        self.session = SimpleNamespace(
            rpc=SimpleNamespace(tasks=SimpleNamespace(list=self.tasks, cancel=self.cancel)),
            disconnect=self.disconnect,
        )

    async def get_status(self):
        self.status_calls += 1
        if self.status_error:
            raise self.status_error
        if self.status_hang:
            await asyncio.Event().wait()
        return SimpleNamespace(version="1.0.105-test")

    async def start(self):
        if self.has_pid:
            self._cli_process = self.proc
            self.live[ROOT] = self.births[ROOT]
        if self.child:
            self.live[CHILD] = self.births[CHILD]
        self.entered_start.set()
        if self.hold_start:
            await self.release_start.wait()

    async def stop(self):
        self.stop_calls += 1
        self.entered_stop.set()
        if self.stop_error:
            raise self.stop_error
        if self.hold_stop:
            try:
                await self.release_stop.wait()
            except asyncio.CancelledError:
                self.stop_cancelled = True
                raise
        if self.live.get(ROOT) == self.births[ROOT]:
            self.live.pop(ROOT, None)

    async def tasks(self):
        task = SimpleNamespace(id="child", pid=CHILD, status=SimpleNamespace(value="running"))
        return SimpleNamespace(tasks=[task] if self.child else [])

    async def cancel(self, _request):
        self.cancels += 1

    async def disconnect(self):
        self.disconnects += 1

    def event(self, record):
        self.events.append(record)
        if record["event"] == self.fail_event:
            raise self.journal_error

    def alive(self, pid, created):
        if pid not in self.live:
            return False
        return None if created is None else self.live[pid] == created

    def kill(self, recorded, sig, *, seen=None):
        targets, _ = processes.targets(recorded, seen or self.alive, lambda _: -1, -2)
        self.signals.append((sig, targets))
        for pid in targets:
            self.live.pop(pid, None)
        return targets


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = _World()
    w.cfg = sdk_adapter.Session(
        kind=StepKind.BUILD,
        worktree=tmp_path,
        session_id="synthetic",
        message="build",
        resume=False,
        policy=Policy(tmp_path),
        observe=Worktree,
        checks=("true",),
        model="gpt-6-luna",
        journal=sdk_adapter.Journal(event=w.event),
    )

    async def opened(_client, st):
        w.steps.append(st)
        st.session = w.session
        if w.reuse:
            w.live[ROOT] = 222.0

    async def usage(_session, _model):
        if w.usage_error:
            raise w.usage_error
        return {}

    def forbidden(*_args):
        pytest.fail("A lifecycle test must never signal a real process")

    monkeypatch.setattr(sdk_adapter, "CopilotClient", lambda **_: w)
    monkeypatch.setattr(sdk_adapter, "RuntimeConnection", SimpleNamespace(for_spawned_stdio=lambda **_: None))
    monkeypatch.setattr(sdk_adapter, "cli_path", lambda: "fake-copilot")
    monkeypatch.setattr(sdk_adapter.preload, "missing", lambda *_a, **_k: [])
    monkeypatch.setattr(sdk_adapter, "_open", opened)
    monkeypatch.setattr(sdk_adapter, "usage_read", usage)
    monkeypatch.setattr(processes, "started", lambda pid: w.births[pid])
    monkeypatch.setattr(processes, "alive", w.alive)
    monkeypatch.setattr(processes, "kill", w.kill)
    monkeypatch.setattr(psutil, "Process", lambda _: SimpleNamespace(children=lambda **_: []))
    monkeypatch.setattr(os, "kill", forbidden)
    monkeypatch.setattr(os, "killpg", forbidden)
    monkeypatch.setattr(sdk_teardown, "GRACE", 0)
    monkeypatch.setattr(sdk_teardown, "SETTLE", 0)
    return w


def test_step_runtime_does_not_inherit_the_shared_data_view(world, monkeypatch):
    monkeypatch.setenv("OWLBEAR_DATA", "/scratch/data")
    seen = []
    monkeypatch.setattr(sdk_adapter.RuntimeConnection, "for_spawned_stdio", lambda **kwargs: seen.append(kwargs))

    asyncio.run(sdk_adapter.run(world.cfg))

    assert seen[0]["env"] == sdk_adapter.runtime_env()
    assert "OWLBEAR_DATA" not in seen[0]["env"]
    assert seen[0]["env"]["PATH"] == os.environ["PATH"]
    assert os.environ["OWLBEAR_DATA"] == "/scratch/data"


def test_cancellation_during_start_still_stops_the_owned_client(world):
    world.hold_start = True

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        async with asyncio.timeout(2):
            await world.entered_start.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert world.stop_calls == 1
    assert ROOT not in world.live
    assert any(str(ROOT) in event.get("pids", {}) for event in world.events)


def test_a_stop_during_a_result_check_waits_on_it_for_nothing_and_counts_no_wrong_choice(world, monkeypatch):
    data = SimpleNamespace(model="gpt-6-luna", parent_tool_call_id=None)
    held, release, released = threading.Event(), threading.Event(), []

    def observe():  # the submitted result's worktree read, under the gate's lock
        held.set()
        released.append(release.wait(5))
        return Worktree("a" * 40, "b" * 40)

    world.cfg = dataclasses.replace(world.cfg, observe=observe)

    async def opened(_client, st):
        world.steps.append(st)
        st.session = world.session
        return world.session

    async def disconnect():
        world.disconnects += 1
        world.steps[0].on_event(SimpleNamespace(type="session.idle", data=data))

    world.session.disconnect = disconnect
    monkeypatch.setattr(sdk_adapter, "_open", opened)

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        async with asyncio.timeout(2):
            while not world.steps:  # noqa: ASYNC110 - the open records its step; nothing signals it
                await asyncio.sleep(0.01)
        st = world.steps[0]
        st.on_event(SimpleNamespace(type="assistant.turn_start", data=data))
        result = BuildResult(summary="Done", checks=[{"command": "true", "exit_code": 0}])
        call = SimpleNamespace(tool_call_id="result", arguments=result.model_dump())
        submitted = asyncio.create_task(st._submitted(world.cfg.submit, call))  # noqa: SLF001 - the owned worker
        assert await asyncio.to_thread(held.wait, 2)
        task.cancel()
        async with asyncio.timeout(2):
            while not world.stop_calls:  # noqa: ASYNC110 - teardown signals nothing on its way
                await asyncio.sleep(0.01)
        stopped_while_checking = (world.disconnects, world.stop_calls, released) == (1, 1, [])
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return stopped_while_checking, (await submitted).result_type

    assert asyncio.run(scenario()) == (True, "rejected")  # the stop waited on no check, and the result came too late
    run = world.steps[0].run
    assert (run.wrong, run.payload, run.tool_calls[world.cfg.submit.name].get("late")) == ({}, None, 1)


def test_repeated_cancellation_during_stop_does_not_cancel_cleanup(world):
    world.hold_stop = True

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        async with asyncio.timeout(2):
            await world.entered_stop.wait()
        try:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            world.release_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert not world.stop_cancelled
    assert world.stop_calls == 1
    assert world.steps[0].run.termination.confirmed


def test_cleanup_cancellation_inside_a_callers_except_handler_still_propagates(world):
    world.hold_stop = True

    async def scenario():
        caller = asyncio.current_task()
        assert caller is not None

        async def cancel_after_stop_starts():
            await world.entered_stop.wait()
            caller.cancel()
            await asyncio.sleep(0)
            world.release_stop.set()

        canceller = asyncio.create_task(cancel_after_stop_starts())

        def caller_error():
            msg = "an already-handled caller error"
            raise LookupError(msg)

        try:
            try:
                caller_error()
            except LookupError:
                with pytest.raises(asyncio.CancelledError):
                    await sdk_adapter.run(world.cfg)
        finally:
            world.release_stop.set()
            await canceller

    asyncio.run(scenario())
    assert world.stop_calls == 1
    assert world.steps[0].run.termination.confirmed


def test_tasks_journal_failure_still_disconnects_and_stops_without_confirming(world, whole_error):
    world.fail_event, world.journal_error = "tasks", OSError(whole_error)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert (world.disconnects, world.stop_calls) == (1, 1)
    assert not run.termination.confirmed
    assert f"tasks log failed: OSError: {whole_error}" in run.termination.problems


@pytest.mark.parametrize("phase", ["usage", "proof"])
def test_usage_or_proof_error_is_preserved_when_force_journaling_also_fails(world, monkeypatch, phase):
    original = StoreError("synthetic usage storage failure")
    if phase == "usage":
        world.usage_error = original
    else:

        async def failed(*_args):
            raise original

        monkeypatch.setattr(sdk_adapter, "_proven", failed)
    world.stop_error = RuntimeError("synthetic stop failure")
    world.fail_event = "force-stop"
    with pytest.raises(StoreError) as caught:
        asyncio.run(sdk_adapter.run(world.cfg))
    assert caught.value is original
    assert world.stop_calls == 1
    assert world.proc_effects == ["terminate", "kill"]
    assert [sig for sig, _ in world.signals] == [signal.SIGTERM, signal.SIGKILL]


def test_a_known_orphan_remains_a_stop_and_cannot_start_the_successor(world):
    world.child = True
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert (world.cancels, world.disconnects, world.stop_calls) == (1, 1, 1)
    assert run.termination.survivors == (CHILD,)
    result = to_result(run, StepKind.BUILD, NOW)
    assert result.exit == Exit.STOP
    c = Change(
        slug="synthetic",
        brief=Brief(version=1, challenged=1, approved_version=1),
        plan=Plan(tasks=[Task(id="t1", title="first"), Task(id="t2", title="successor")]),
        step=Step(kind=StepKind.BUILD, task="t1"),
    )
    stopped = loop.apply(c, result, NOW)
    assert not any(task.done for task in stopped.plan.tasks)
    assert loop.next_step(stopped, NOW) is None


def test_forced_cleanup_never_signals_a_reused_pid(world, caplog, whole_error):
    """A failed runtime stop is forced, its whole error in the journal and the host's log (#951)."""
    world.reuse, world.stop_error = True, RuntimeError(whole_error)
    with caplog.at_level("WARNING", logger=sdk_teardown.__name__):
        run = asyncio.run(sdk_adapter.run(world.cfg))
    assert world.live[ROOT] == 222.0
    assert all(not targets for _, targets in world.signals)
    assert run.termination.confirmed
    why = f"runtime stop failed: RuntimeError: {whole_error}"
    assert [e["reason"] for e in world.events if e["event"] == "force-stop"] == [why]
    assert [r.getMessage() for r in caplog.records if r.name == sdk_teardown.__name__] == [
        f"SDK runtime force-stopped: {why}"
    ]


@pytest.mark.parametrize("stage", ["tasks list", "tasks cancel", "disconnect", "force fallback", "observation"])
def test_each_teardown_failure_keeps_its_whole_error(world, monkeypatch, whole_error, stage):
    """Each teardown stage that fails says so with its whole error, type included, in the termination (#951)."""

    async def failing(*_args, **_kwargs):
        raise RuntimeError(whole_error)

    said = f"RuntimeError: {whole_error}"
    if stage == "tasks list":
        world.session.rpc.tasks.list = failing
        problem = f"tasks.list failed: {said}"
    elif stage == "tasks cancel":
        world.child, world.session.rpc.tasks.cancel = True, failing
        problem = f"tasks.cancel child failed: {said}"
    elif stage == "disconnect":
        world.session.disconnect = failing
        problem = f"disconnect failed: {said}"
    else:

        async def escaped(*_args):
            msg = "synthetic teardown failure"
            raise RuntimeError(msg)

        monkeypatch.setattr(sdk_teardown, "teardown", escaped)
        if stage == "force fallback":
            monkeypatch.setattr(sdk_teardown, "force", failing)
            problem = f"force fallback failed: {said}"
        else:
            settle = sdk_teardown.settle

            async def observing(recorded, problems, limit=None):
                if problems:  # the observation after the fallback, not the fallback's own grace wait
                    raise RuntimeError(whole_error)
                return await settle(recorded, problems, limit)

            monkeypatch.setattr(sdk_teardown, "settle", observing)
            problem = f"termination observation failed: {said}"
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert not run.termination.confirmed
    assert problem in run.termination.problems


class _Issued(step_budget.Budget):
    """A teardown request's budget counted from the moment its request starts, frozen again once it answered (#943).

    The test's 10 ms budget stands for production's 10 s. Counted from its creation, a stall on a loaded machine ran it
    out before the request ran, or after it answered, so the request was skipped or its answer dropped; only the
    resistant request's refusal is under test.
    """

    def __init__(self, seconds: float, clock: Callable[[], float], st: object) -> None:
        self.real, self.made, self.since = clock, clock(), None
        super().__init__(seconds, self.now, st)

    def now(self) -> float:
        return self.made if self.since is None else self.made + self.real() - self.since

    async def run(self, operation, what, tick):
        async def issued():
            self.since = self.real()
            try:
                return await operation()
            finally:
                self.since = None  # an answered request is kept

        return await super().run(issued, what, tick)


@pytest.mark.parametrize("stage", ["list", "cancel", "disconnect", "stop"])
# The child keeps the default 30 s; the parent waits for a child that a loaded machine can take a minute to start.
@pytest.mark.timeout(30 if os.environ.get("OWLBEAR_TEST_OWNED_TEARDOWN") else 180)
def test_real_sdk_teardown_progresses_past_repeatedly_cancel_resistant_rpc(tmp_path, monkeypatch, stage, request):
    if os.environ.get("OWLBEAR_TEST_OWNED_TEARDOWN") != stage:
        try:
            result = subprocess.run(  # noqa: S603 - this exact synthetic fixture, never a real SDK client
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-n",
                    "0",
                    "--tb=short",
                    "-o",
                    "faulthandler_timeout=3",
                    f"--basetemp={tmp_path / 'child'}",
                    f"{__file__}::test_real_sdk_teardown_progresses_past_repeatedly_cancel_resistant_rpc[{stage}]",
                ],
                env=os.environ | {"OWLBEAR_TEST_OWNED_TEARDOWN": stage},
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            pytest.fail(f"synthetic caller did not terminate: {error.stdout!r}\n{error.stderr!r}")
        assert result.returncode == 0, result.stdout + result.stderr
        return

    world = request.getfixturevalue("world")  # the parent must retain normal cleanup of its owned test child
    world.child = True
    cancellations = []

    async def resistant(*_args):
        if stage == "stop":
            world.stop_calls += 1
        while True:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellations.append("cancel")

    target = (
        world.session.rpc.tasks if stage in {"list", "cancel"} else world.session if stage == "disconnect" else world
    )
    monkeypatch.setattr(target, stage, resistant)
    monkeypatch.setattr(sdk_teardown, "STOP_CALL", 0.01)
    monkeypatch.setattr(step_budget, "Budget", _Issued)
    # Two 50 ms shutdown windows leave scheduling headroom inside the unchanged 1 s bound.
    monkeypatch.setattr(loop_owner, "SHUTDOWN", 0.05)
    monkeypatch.setattr(loop_owner, "RETRY", 0.001)
    started = time.monotonic()
    run = loop_owner.run(sdk_adapter.run(world.cfg))
    assert time.monotonic() - started < 1
    assert world.stop_calls == 1
    assert not run.termination.confirmed
    assert len(cancellations) >= 2
    assert any("failed" in problem or "pending" in problem for problem in run.termination.problems)
    assert str(ROOT) in {pid for e in world.events for pid in e.get("pids", {})}


def test_unknown_runtime_identity_cannot_be_reported_confirmed(world):
    world.has_pid = False
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert not run.termination.confirmed
    assert "runtime PID unknown" in run.termination.problems


@pytest.mark.parametrize("error", ["error", "cancelled"])
def test_escaped_teardown_failure_still_forces_and_observes_unconfirmed(world, monkeypatch, whole_error, error):
    async def failed(*_args):
        raise RuntimeError(whole_error) if error == "error" else asyncio.CancelledError

    monkeypatch.setattr(sdk_teardown, "teardown", failed)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert not run.termination.confirmed
    assert world.proc_effects == ["terminate", "kill"]
    assert ROOT not in world.live
    why = f"teardown failed: {f'RuntimeError: {whole_error}' if error == 'error' else 'cancelled'}"
    assert run.termination.problems == (why,)
    assert [e["reason"] for e in world.events if e["event"] == "force-stop"] == [why]


def _metered(world, monkeypatch, *, hold=False, reports_usage=False):
    """The session opens and its run is metered, as ``_open`` does just before its first send; *hold* never sends."""

    async def opened(client, st):
        world.steps.append(st)
        st.session, st.billed = world.session, {}
        st.created = reports_usage
        await sdk_spend.meter(client, st, "synthetic", "builder")
        if reports_usage:
            st.on_event(SimpleNamespace(type="assistant.usage", data=SimpleNamespace(model=st.cfg.model)))
        if hold:
            await asyncio.Event().wait()

    monkeypatch.setattr(sdk_adapter, "_open", opened)


def _spend():
    assert spend_ledger.WRITER.settled(5)
    return spend_ledger.lines()


def test_a_finished_run_records_its_start_and_end_where_it_ran(world, monkeypatch):
    _metered(world, monkeypatch, reports_usage=True)
    used = {"credits": 1.25, "models": {"gpt-6-luna": {"credits": 1.25, "input": 9, "output": 1}}}

    async def usage(_session, _model):
        return used

    monkeypatch.setattr(sdk_adapter, "usage_read", usage)
    monkeypatch.setattr(sdk_teardown, "usage_once", usage)  # the same once its tasks settled
    place = spend_ledger.Where(project="owlbear", name="owlbear", clone="c1", change="fix-it", step="build")
    with spend_ledger.at(place):
        run = asyncio.run(sdk_adapter.run(world.cfg))
    lines = _spend()
    assert [line["type"] for line in lines] == ["start", "end"]
    start, end = lines
    assert (start["type"], start["agent"], start["model"], start["before"], start["change"]) == (
        "start", "builder", "gpt-6-luna", {}, "fix-it"
    )  # fmt: skip
    assert (end["run"], end["usage"], end["ending"], end["project"]) == (start["run"], used, run.ending, "owlbear")
    assert (end["tools"], end["wrong"]) == ({}, {})  # measured though nothing was called (C-28)
    assert (start["cli"], "cli_error" in start) == ("1.0.105-test", False)  # the CLI the runtime said it is (#849)
    assert run.termination.confirmed
    assert world.stop_calls == 1
    assert world.signals == []


@pytest.mark.parametrize("unread", ["error", "rpc", "hang"])
def test_an_unread_cli_version_is_recorded_whole_and_the_step_goes_on(world, monkeypatch, unread):
    """#849: the version read is a request of its own; its failure or silence is journalled and recorded whole."""
    _metered(world, monkeypatch)
    detail = "the runtime refused the status request: " + "x" * 400
    if unread == "error":
        world.status_error = RuntimeError(detail)
    elif unread == "rpc":
        world.status_error = JsonRpcError(-32603, "status failed", {"detail": detail})
    else:
        world.status_hang = True
        monkeypatch.setattr(sdk_teardown, "CALL", 0.05)
    asyncio.run(sdk_adapter.run(world.cfg))
    start = [line for line in _spend() if line["type"] == "start"][-1]
    want = {
        "error": f"RuntimeError: {detail}",
        "rpc": f"JsonRpcError: JSON-RPC Error -32603: status failed {{'detail': {detail!r}}}",
        "hang": "TimeoutError: CLI status read did not answer within 0 s",
    }[unread]
    assert (start["cli"], start["cli_error"]) == ("", want)
    assert {"event": "request-failed", "operation": "CLI status read", "error": want} in [
        {k: e.get(k) for k in ("event", "operation", "error")} for e in world.events
    ]  # fmt: skip


@pytest.mark.parametrize("read", ["read", "failed"])
def test_a_cancelled_run_reads_its_usage_before_the_disconnect_and_is_recorded(world, monkeypatch, read):
    _metered(world, monkeypatch, hold=True)
    order = []

    async def once(_session, _model):
        order.append("usage")
        if read == "failed":
            msg = "synthetic"
            raise RuntimeError(msg)
        return {"credits": 0.75, "models": {}}

    async def disconnect():
        order.append("disconnect")

    monkeypatch.setattr(sdk_teardown, "usage_once", once)
    world.session.disconnect = disconnect

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        async with asyncio.timeout(2):
            while not world.steps:  # noqa: ASYNC110 - the fixture's open records its step; nothing signals it
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert order == ["usage", "disconnect"]
    _, end = _spend()
    expected = (
        {"credits": 0.75, "models": {}, "incomplete": "interrupted"}
        if read == "read"
        else {"error": "RuntimeError: synthetic"}
    )
    assert (end["ending"], end["usage"]) == (
        "interrupted",
        expected,
    )  # a call may still have been billed: a lower bound


@pytest.mark.parametrize("earlier", [False, True])
def test_a_failed_final_usage_read_reaches_the_ledger_whole(world, monkeypatch, whole_error, earlier):
    """#971 P14: the ledger keeps the final read's whole error, with its notes and JSON-RPC data: as the run's unread
    usage, or as why the step's earlier read is only a lower bound."""
    _metered(world, monkeypatch)
    used = {"credits": 1.25, "models": {"gpt-6-luna": {"credits": 1.25, "input": 9, "output": 1}}}
    error = JsonRpcError(-32603, whole_error, {"marker": "DATA-MARK"})
    error.add_note("NOTE-MARK")

    async def usage(_session, _model):
        return used if earlier else {}

    async def once(_session, _model):
        raise error

    monkeypatch.setattr(sdk_adapter, "usage_read", usage)
    monkeypatch.setattr(sdk_teardown, "usage_once", once)
    asyncio.run(sdk_adapter.run(world.cfg))
    said = f"JsonRpcError: JSON-RPC Error -32603: {whole_error}\nNOTE-MARK {{'marker': 'DATA-MARK'}}"
    _, end = _spend()
    assert end["usage"] == (used | {"incomplete": said} if earlier else {"error": said})


def test_a_run_that_never_opened_a_session_records_nothing(world):
    asyncio.run(sdk_adapter.run(world.cfg))  # the fixture's session never sends: no spend is possible
    assert _spend() == []


def _used(credits_: float, model: str = "gpt-6-luna") -> dict:
    return {"credits": credits_, "models": {model: {"credits": credits_, "input": 1, "output": 1}}}


@pytest.mark.parametrize(("model", "check"), [("gpt-6-luna", "unknown"), ("other-model", "mismatch")])
def test_the_ledger_takes_the_usage_read_once_tasks_settled_before_the_disconnect(world, monkeypatch, model, check):
    """Sol's counterexample: the read came before task cancellation and was skipped once a usage existed (1, not 2).

    The step's own usage takes the later read too; another model that grew by then is a wrong model.
    """
    world.child = True  # a task still billing until it is cancelled
    _metered(world, monkeypatch)
    order = []

    async def usage(_session, _model):
        order.append("step usage")
        return _used(1.0)

    async def cancel(_request):
        order.append("cancel")

    async def once(_session, _model):
        order.append("final usage")
        return _used(2.0, model)

    async def disconnect():
        order.append("disconnect")

    monkeypatch.setattr(sdk_adapter, "usage_read", usage)
    monkeypatch.setattr(sdk_teardown, "usage_once", once)
    world.session.rpc.tasks.cancel, world.session.disconnect = cancel, disconnect
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert order == ["step usage", "cancel", "final usage", "disconnect"]
    _, end = _spend()
    assert (end["usage"]["credits"], run.usage["credits"], run.model_check) == (2.0, 2.0, check)


@pytest.mark.parametrize("stage", ["list", "cancel"])
def test_a_usage_read_after_an_unverified_task_cleanup_is_a_lower_bound(world, monkeypatch, stage):
    """Copilot's review: a failed task list or cancel still let the read stand as complete, so the log never added
    what a task billed after it."""
    world.child = True
    _metered(world, monkeypatch)

    async def failed(*_args):
        msg = "synthetic"
        raise RuntimeError(msg)

    async def once(_session, _model):
        return _used(2.0)

    monkeypatch.setattr(sdk_teardown, "usage_once", once)
    setattr(world.session.rpc.tasks, stage, failed)
    asyncio.run(sdk_adapter.run(world.cfg))
    _, end = _spend()
    assert (end["usage"]["credits"], end["usage"].get("incomplete")) == (2.0, "tasks unsettled")


_TURN = SimpleNamespace(model="gpt-6-luna", parent_tool_call_id=None)


def _waited(world, monkeypatch):
    """A metered session the real wait runs on, ended by the step itself; its worktree reads as one commit."""
    world.cfg = dataclasses.replace(world.cfg, observe=lambda: Worktree("a" * 40, "b" * 40))

    async def opened(client, st):
        world.steps.append(st)
        st.session, st.billed = world.session, {}
        await sdk_spend.meter(client, st, "synthetic", "builder")
        return world.session

    monkeypatch.setattr(sdk_adapter, "_open", opened)

    async def usage(_session, _model):
        return _used(1.0)

    monkeypatch.setattr(sdk_adapter, "usage_read", usage)


async def _turn_started(world):
    async with asyncio.timeout(2):
        while not world.steps:  # noqa: ASYNC110 - the open records its step; nothing signals it
            await asyncio.sleep(0.01)
    st = world.steps[0]
    st.on_event(SimpleNamespace(type="assistant.turn_start", data=_TURN))
    return st


async def _submit(world, st):
    result = BuildResult(summary="Done", checks=[{"command": "true", "exit_code": 0}])
    call = SimpleNamespace(tool_call_id="result", arguments=result.model_dump())
    return await st._submitted(world.cfg.submit, call)  # noqa: SLF001 - the owned worker


@pytest.mark.parametrize("memory", [False, True], ids=["result-only", "memory-beside-result"])
def test_a_run_ended_by_its_result_reads_its_final_usage_once_its_turn_went_idle(world, monkeypatch, memory):
    """#780: the runtime ends the submit tool's turn itself, milliseconds after the tool returns; a read before that
    left every such run a lower bound. Idle comes 50 ms after the task list, or as the final read starts."""
    _waited(world, monkeypatch)
    order = []
    if memory:
        monkeypatch.setattr(sdk_teardown, "IDLE", 0.0)

    def idle():
        if "idle" not in order:
            order.append("idle")
            world.steps[0].on_event(SimpleNamespace(type="session.idle", data=_TURN))

    def finish_turn():
        data = ToolExecutionCompleteData(success=True, tool_call_id="vote")
        world.steps[0].on_event(SimpleNamespace(type="tool.execution_complete", data=data))
        order.append("memory complete")
        idle()

    async def tasks():
        asyncio.get_running_loop().call_later(0.05, finish_turn if memory else idle)
        return SimpleNamespace(tasks=[])

    async def once(_session, _model):
        order.append("final usage")
        used = _used(2.0 if "idle" in order else 1.0)
        idle()
        return used

    async def disconnect():
        order.append("disconnect")

    monkeypatch.setattr(sdk_teardown, "usage_once", once)
    world.session.rpc.tasks.list, world.session.disconnect = tasks, disconnect

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        st = await _turn_started(world)
        if memory:
            data = ToolExecutionStartData(
                tool_call_id="vote", tool_name="owlbear-memory-assess_memories", mcp_server_name=MEMORY
            )
            st.on_event(SimpleNamespace(type="tool.execution_start", data=data))
        submitted = await _submit(world, st)
        async with asyncio.timeout(5):
            return submitted.result_type, await task

    accepted, run = asyncio.run(scenario())
    _, end = _spend()
    assert (accepted, run.ending) == ("success", "result")
    assert order == (["memory complete"] if memory else []) + ["idle", "final usage", "disconnect"]
    assert (end["usage"]["credits"], end["usage"].get("incomplete")) == (2.0, None)


@pytest.mark.parametrize("ending", ["result", "deadline"])
def test_a_turn_that_never_goes_idle_holds_a_result_run_once_for_the_bound_and_a_deadline_not_at_all(
    world, monkeypatch, ending
):
    """A wake-up only re-checks the turn: a result run holds one fixed bound to its end, a deadline run none.

    What the hold did is observed, not timed: the test's own clock read after ``_submit`` came back, which under load
    was after the hold had begun (#935).
    """
    _waited(world, monkeypatch)
    monkeypatch.setattr(sdk_teardown, "IDLE", 0.3)
    real_idle, real_call, real_timeout = sdk_teardown._idle, sdk_teardown.owned_call, asyncio.timeout  # noqa: SLF001
    bounds, seen = [], {}

    @contextlib.asynccontextmanager
    async def bound(delay: float):
        """The hold's ``asyncio.timeout``: its delay, its deadline as made, and whether anything waited around it."""
        cm = real_timeout(delay)
        bounds.append(made := SimpleNamespace(cm=cm, delay=delay, when=cm.when(), early=bool(seen["entered"]), left=[]))
        try:
            async with cm:
                yield cm
        finally:
            asyncio.get_running_loop().call_soon(made.left.append, None)

    async def idle(st):
        seen["entered"] = entered = []
        asyncio.get_running_loop().call_soon(entered.append, None)  # runs only once the hold yields
        st.changed.set()  # a wake-up the hold must take without renewing its bound
        with monkeypatch.context() as patch:
            patch.setattr(sdk_teardown, "asyncio", SimpleNamespace(**vars(asyncio) | {"timeout": bound}))
            await real_idle(st)
        seen.update(woken=st.changed.is_set(), since=bounds[-1].left if bounds else entered)

    async def call(st, operation, what):
        if what == "usage read":
            seen["late"] = bool(seen["since"])  # a wait since the bound's end (or since a deadline's entry)
        return await real_call(st, operation, what)

    monkeypatch.setattr(sdk_teardown, "_idle", idle)
    monkeypatch.setattr(sdk_teardown, "owned_call", call)
    monkeypatch.setattr(sdk_teardown, "usage_once", sdk_adapter.usage_read)  # ``_waited``'s stub

    async def scenario():
        task = asyncio.create_task(sdk_adapter.run(world.cfg))
        st = await _turn_started(world)
        if ending == "result":
            await _submit(world, st)
        else:
            st.finish("deadline", detail="step deadline")
        return await task  # a hang meets pytest's own timeout: a local one would fail a stalled loop

    run = asyncio.run(scenario())
    assert (run.ending, seen["late"]) == (ending, False)  # nothing waits between the hold and the final read
    if ending == "result":
        [made] = bounds  # one bound, not one per wake-up
        assert (made.delay, made.cm.when(), made.cm.expired()) == (sdk_teardown.IDLE, made.when, True)
        assert (made.early, seen["woken"]) == (False, False)  # no wait before it; the wake was taken
    else:
        assert bounds == []  # a deadline run never holds
    _, end = _spend()
    assert end["usage"].get("incomplete") == "turn running"


REAL_OPEN = sdk_adapter._open  # noqa: SLF001 - the real one, which the fixture replaces


@pytest.fixture
def _opening(world, monkeypatch):
    async def missing(_sid):
        return None

    async def stopped(*_args, **_kwargs):
        msg = "stop here"
        raise RuntimeError(msg)

    async def created(**_kwargs):
        return world.session

    world.get_session_metadata, world.create_session, world.session.send = missing, created, stopped
    monkeypatch.setattr(sdk_adapter, "_open", REAL_OPEN)


def test_a_session_failure_keeps_its_whole_error_in_the_journal_and_status(world, monkeypatch, tmp_path, whole_error):
    """#746/#894/#895: a failed session's step event keeps its whole error, and its retry carries it as the reason."""

    async def broken(*_args, **_kw):
        raise RuntimeError(whole_error)

    monkeypatch.setattr(sdk_adapter, "_open", broken)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    store, change = Store(tmp_path / "store"), Change(slug="c1", brief=Brief(version=1))
    store.write(Lock("c1"), change)
    sessions.logged(store, Lock("c1"), change, run, {"kind": StepKind.BUILD, "exit": "retry"})
    (step,) = [e for e in store.events("c1") if e.get("event") == "step"]
    assert (step["ending"], step["detail"]) == ("error", f"RuntimeError: {whole_error}")
    result = to_result(run, StepKind.BUILD, NOW)
    assert (result.exit, result.cause, result.wake_at) == (Exit.RETRY, "tooling:build:sdk", None)
    assert result.reason == f"RuntimeError: {whole_error}"


def test_a_session_error_event_keeps_its_whole_text_in_the_journal_and_status(world, monkeypatch, tmp_path):
    message, stack = "first line\n  second  line", "first frame\n  second frame"

    async def opened(_client, st):
        data = SimpleNamespace(message=message, stack=stack)
        st.on_event(SimpleNamespace(type="session.error", data=data))
        st.finish("no-result")

    monkeypatch.setattr(sdk_adapter, "_open", opened)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    store, change = Store(tmp_path / "store"), Change(slug="c1", brief=Brief(version=1))
    store.write(Lock("c1"), change)
    sessions.logged(store, Lock("c1"), change, run, {"kind": StepKind.BUILD, "exit": "retry"})
    (step,) = [e for e in store.events("c1") if e.get("event") == "step"]
    detail = f"{message}\n{stack}"
    assert (run.ending, run.detail, step["detail"]) == ("no-result", detail, detail)
    assert to_result(run, StepKind.BUILD, NOW).reason == f"no valid result: {detail}"


TRIGGER = "the connection timed out once the quota of credits was read"  # words the retry classifiers match (R7)


def _step_detail(run, tmp_path) -> str:
    """The ``detail`` of the step event the run's accounting writes (#894), which Recent activity shows."""
    store, change = Store(tmp_path / "store"), Change(slug="c1", brief=Brief(version=1))
    store.write(Lock("c1"), change)
    sessions.logged(store, Lock("c1"), change, run, {"kind": StepKind.BUILD, "exit": "retry"})
    (step,) = [e for e in store.events("c1") if e.get("event") == "step"]
    return step["detail"]


@pytest.mark.parametrize(
    "case",
    [({"marker": "DATA-MARK"}, " {'marker': 'DATA-MARK'}"), (0, " 0"), ("", " ''"), (None, "")],
    ids=["data", "zero", "empty", "none"],
)
def test_a_failed_sdk_request_keeps_its_notes_and_data_and_retries_as_before(world, monkeypatch, tmp_path, whole_error,
                                                                             case):  # fmt: skip
    """#971 R5/R7: the step's error keeps the request's notes and JSON-RPC data, falsy data too; retries classify
    what they did."""
    data, shown = case
    error = JsonRpcError(-32603, whole_error, data)
    error.add_note(TRIGGER)

    async def broken(*_args, **_kw):
        raise error

    monkeypatch.setattr(sdk_adapter, "_open", broken)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    want = f"JsonRpcError: JSON-RPC Error -32603: {whole_error}\n{TRIGGER}{shown}"  # falsy data is data too
    assert _step_detail(run, tmp_path) == want
    result = to_result(run, StepKind.BUILD, NOW)
    assert (result.reason, result.exit, result.cause, result.wake_at) == (want, Exit.RETRY, "tooling:build:sdk", None)


def test_two_sdk_failures_whose_data_and_notes_differ_stop_with_the_whole_error(world, monkeypatch, whole_error):
    """#971: retries sign an error without its JSON-RPC data or notes, but the stop shows the whole error."""
    c = Change(
        slug="c1",
        brief=Brief(version=1, approved_version=1),
        plan=Plan(tasks=[Task(id="t1", title="one", scope=["a"])]),
        step=Step(kind=StepKind.BUILD, task="t1", started_at=NOW),
    )
    signatures = set()
    for where in ("queue drained", "worker replaced"):
        error = JsonRpcError(-32603, whole_error, {"where": where})
        error.add_note(f"while the {where}")

        async def broken(*_args, error=error, **_kw):
            raise error

        monkeypatch.setattr(sdk_adapter, "_open", broken)
        c = loop.apply(c, to_result(asyncio.run(sdk_adapter.run(world.cfg)), StepKind.BUILD, NOW), NOW)
        signatures.add(c.budgets.causes["tooling:build:sdk"].signature)
    budget = c.budgets.causes["tooling:build:sdk"]
    assert (len(signatures), budget.count, c.outcome.exit) == (1, 2, Exit.STOP)
    said = f"JsonRpcError: JSON-RPC Error -32603: {whole_error}\nwhile the worker replaced"
    said += " {'where': 'worker replaced'}"
    assert (c.questions, c.stop.action) == ([], "Run the step again")
    assert said in c.stop.reason


@pytest.mark.parametrize(
    ("said", "cause"),
    [
        ("session create did not answer within 60 s", "liveness:build:deadline"),
        ("runtime start did not answer within 60 s", "network:build:sdk"),  # an unanswered start stays the network's
        ("", "liveness:build:deadline"),
    ],
)
def test_a_timed_out_session_keeps_its_whole_error_and_retries_as_before(world, monkeypatch, tmp_path, said, cause):
    """#971 R7: a timeout shows its type and notes, which never turn the step's own deadline into a network wait."""
    error = TimeoutError(said)
    error.add_note(TRIGGER)

    async def late(*_args, **_kw):
        raise error

    monkeypatch.setattr(sdk_adapter, "_open", late)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    want = f"TimeoutError: {said}\n{TRIGGER}" if said else "step deadline"
    assert (run.ending, _step_detail(run, tmp_path)) == ("deadline", want)
    result = to_result(run, StepKind.BUILD, NOW)
    assert (result.reason, result.exit, result.cause, result.wake_at) == (want, Exit.RETRY, cause, None)
    assert result.classified == said  # retries sign the message alone, as before (#971)


@pytest.mark.usefixtures("_opening")
def test_an_unread_transcript_keeps_its_whole_error(world, tmp_path, whole_error):
    """#971 R5: a resumed session's failed transcript read says the read's whole error, with its JSON-RPC data."""
    error = JsonRpcError(-32603, whole_error, {"marker": "DATA-MARK"})
    error.add_note(TRIGGER)

    async def known(_sid):
        return SimpleNamespace(session_id="synthetic")

    async def resumed(_sid, **_kw):
        return world.session

    async def events():
        raise error

    world.get_session_metadata, world.resume_session, world.session.get_events = known, resumed, events
    run = asyncio.run(sdk_adapter.run(dataclasses.replace(world.cfg, resume=True)))
    failed = f"JsonRpcError: JSON-RPC Error -32603: {whole_error}\n{TRIGGER} {{'marker': 'DATA-MARK'}}"
    want = f"transcript read failed ({failed}); the answer was not resent"
    assert (run.ending, _step_detail(run, tmp_path)) == ("unread", want)
    result = to_result(run, StepKind.BUILD, NOW)
    assert (result.reason, result.cause, result.wake_at) == (want, "liveness:build:transcript", None)
    assert result.classified == "transcript read failed (JsonRpcError); the answer was not resent"  # what retries sign


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.usefixtures("_opening")
def test_a_missing_session_names_the_earlier_processes_not_observed_gone(world, tmp_path, unknown):
    """#971: the step says which recorded processes are still present and which are in an unknown state; once its
    teardown confirmed them gone, the retry's reason is that detail (session_result's ``missing`` case)."""

    world.live[CHILD] = world.births[CHILD]
    previous = {ROOT: world.births[ROOT]} | ({CHILD: None} if unknown else {})
    run = asyncio.run(sdk_adapter.run(dataclasses.replace(world.cfg, resume=True, previous=previous)))
    seen = f"{ROOT} still present" + (f"; {CHILD} in an unknown state" if unknown else "")
    want = f"session missing; earlier processes are not observed gone: {seen}"
    assert (run.ending, _step_detail(run, tmp_path)) == ("missing", want)
    reason = f"termination unverified: processes {CHILD} still present" if unknown else want  # unknown stays unknown
    assert to_result(run, StepKind.BUILD, NOW).reason == reason


class Host:
    maintenance = None
    failed = ""
    wake = SimpleNamespace(set=lambda: None)
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106

    def activity(self, _slug: str) -> Activity:
        return Activity(host_up=True)


@pytest.mark.browser
def test_a_failed_sessions_retry_shows_its_last_try_whole_on_the_changes_page(world, monkeypatch, tmp_path, pds,
                                                                             whole_error):  # fmt: skip
    """#895 P3: the status line of a step waiting to start again says its last failed try after what happened, whole;
    a retry without a reason adds nothing."""

    async def broken(*_args, **_kw):
        raise RuntimeError(whole_error)

    monkeypatch.setattr(sdk_adapter, "_open", broken)
    result = to_result(asyncio.run(sdk_adapter.run(world.cfg)), StepKind.BUILD, NOW)
    store = Store(tmp_path / "store")

    def retrying(why: str) -> None:
        c = Change(slug="c1", brief=Brief(version=1), step=Step(kind=StepKind.BUILD))
        store.write(Lock("c1"), loop.apply(c, result.model_copy(update={"reason": why}), NOW))

    retrying(result.reason)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        app = api.create_app(store, "tok", Host())
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_keep_alive=60))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the owned page server stopped before startup"
                time.sleep(0.05)
            base = f"http://127.0.0.1:{sock.getsockname()[1]}"
            # Served by the machine host, which this project host runs without.
            machine_list = f"{base}/api/next/projects"
            errors: list[str] = []
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch()
                except Error as exc:
                    pytest.skip(f"no Playwright Chromium: {exc}")
                page = browser.new_page()
                page.on(
                    "console",
                    lambda m: m.type == "error" and m.location["url"] != machine_list and errors.append(m.text),
                )
                page.on("pageerror", lambda e: errors.append(str(e)))
                pds.only(page, base)
                page.add_init_script("sessionStorage.setItem('token', 'tok');")
                for reason, tried in [(result.reason, f"last try failed: RuntimeError: {whole_error}"), ("", "")]:
                    retrying(reason)
                    page.goto(f"{base}/?change=c1")
                    status = page.locator("#detail .row.status")
                    line = status.locator("p-text", has_text="not running: starting builder")
                    line.wait_for()
                    assert line.text_content().endswith("not running: starting builder")
                    why = status.locator("p-text.why")
                    assert [why.text_content()] == [tried] if tried else why.count() == 0
                    tag, said = status.locator("p-tag").bounding_box(), line.bounding_box()
                    assert abs(tag["y"] - said["y"]) < tag["height"]  # beside the first line, however long
                assert errors == []
                browser.close()
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "the owned page server did not stop"


@pytest.mark.usefixtures("_opening")
def test_a_session_that_cannot_be_noted_as_ours_is_never_created(world, monkeypatch):
    """Registration: the manifest still reads, but this session's line was not written."""
    created = []

    async def create_session(**kw):
        created.append(kw)

    world.create_session = create_session
    monkeypatch.setattr(session_register, "note", lambda _event: False)
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert created == []
    assert (run.ending, run.detail) == ("error", f"UnnotedError: {session_register.UNNOTED}")


@pytest.mark.parametrize("status", ["read", "error", "hang"])
@pytest.mark.usefixtures("_opening")
def test_the_real_open_records_the_cli_version_before_its_first_send(world, monkeypatch, status):
    """#849: the start line, with the CLI the runtime said it is, is written before the step's first send; an unread
    version is recorded as such and the send still happens."""
    seen = []

    async def send(*_args, **_kwargs):
        seen.append([line for line in _spend() if line["type"] == "start"])
        msg = "stop here"
        raise RuntimeError(msg)

    async def create_session(**kw):
        assert kw["session_id"] in (session_register.own() or set())
        world.session.send = send
        return world.session

    async def nothing(*_args):
        return None

    world.create_session = create_session
    world.status_error = RuntimeError("no status") if status == "error" else None
    world.status_hang = status == "hang"
    monkeypatch.setattr(sdk_teardown, "CALL", 0.05)
    monkeypatch.setattr(sdk_adapter, "session_options", nothing)
    asyncio.run(sdk_adapter.run(world.cfg))
    assert [[start["cli"] for start in starts] for starts in seen] == [["1.0.105-test" if status == "read" else ""]]
    assert ("cli_error" in seen[0][0]) == (status != "read")
    assert world.status_calls == 1


@pytest.mark.usefixtures("_opening")
def test_a_replacement_session_is_noted_as_ours_naming_the_one_it_replaces_before_it_is_created(world, monkeypatch):
    seen = []

    async def create_session(**kw):
        seen.append(kw["session_id"])
        msg = "stop here"
        raise RuntimeError(msg)

    world.create_session = create_session
    cfg = dataclasses.replace(world.cfg, resume=True, journal=sdk_adapter.Journal(event=world.event,
                              replaced=lambda: "synthetic-2"))  # fmt: skip
    noted = []
    real = session_register.note
    monkeypatch.setattr(session_register, "note", lambda e: noted.append(dict(e)) or real(e))

    run = asyncio.run(sdk_adapter.run(cfg))
    assert seen == ["synthetic-2"]
    assert run.session_id == "synthetic-2"
    first = next(e for e in noted if e["session"] == "synthetic-2")
    assert (first["event"], first["replaces"]) == ("started", "synthetic")
    monkeypatch.setattr(
        session_register, "note", lambda _e: False
    )  # a replacement that cannot be noted is never created
    seen.clear()
    cfg = dataclasses.replace(cfg, journal=sdk_adapter.Journal(event=world.event, replaced=lambda: "synthetic-3"))
    run = asyncio.run(sdk_adapter.run(cfg))
    assert seen == []
    assert (run.ending, run.detail) == ("error", f"UnnotedError: {session_register.UNNOTED}")


@pytest.mark.usefixtures("_opening")
def test_an_opened_sessions_events_name_it_and_its_role_and_its_run_ends_after_the_runtime_stopped(world, monkeypatch):
    """#718: a replacement's claimed id, not the configured one, and the role mark each event once the session opened;
    startup marks name no role; ``ended`` comes once the runtime is stopped, also when the session failed."""
    ended_after_stop = []

    async def nothing(*_args):
        return None

    def event(record):
        if record["event"] == "ended":
            ended_after_stop.append(world.stop_calls == 1 and ROOT not in world.live)
        world.event(record)

    monkeypatch.setattr(sdk_teardown, "CALL", 0.05)
    monkeypatch.setattr(sdk_adapter, "session_options", nothing)
    cfg = dataclasses.replace(world.cfg, resume=True, journal=sdk_adapter.Journal(event=event,
                              replaced=lambda: "synthetic-2"))  # fmt: skip
    run = asyncio.run(sdk_adapter.run(cfg))
    assert run.ending == "error"
    opened = next(i for i, e in enumerate(world.events) if e["event"] == "session")
    assert all("role" not in e for e in world.events[:opened])  # the runtime's startup marks
    assert {(e.get("session"), e.get("role")) for e in world.events[opened:]} == {("synthetic-2", "builder")}
    assert (world.events[-1]["event"], world.events[-1]["ending"]) == ("ended", "error")
    assert ended_after_stop == [True]


@pytest.mark.usefixtures("_opening")
def test_a_session_that_never_opened_logs_no_role_and_no_end(world):
    world.create_session = world.session.send
    run = asyncio.run(sdk_adapter.run(world.cfg))
    assert run.ending == "error"
    assert world.events
    assert [e for e in world.events if "role" in e or e["event"] == "ended"] == []
