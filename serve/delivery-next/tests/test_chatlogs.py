"""The SDK session register records ownership, replacements and endings."""

import asyncio
import json
from pathlib import Path

import pytest

from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.runtimes import session_register
from owlbear_delivery_next.runtimes.session_result import Run


def _manifest() -> list[dict]:
    return [json.loads(x) for x in (session_register.root() / "manifest.jsonl").read_text().splitlines()]


def _run(ending: str = "finished", *, confirmed: bool = True) -> Run:
    return Run("s3", ending, termination=Termination(confirmed=confirmed))


def test_a_session_runs_between_its_manifest_lines():

    async def step():
        return _run(confirmed=False)

    who = session_register.owner("build", "builder", "", Path("/w/shop/c1"))
    done = asyncio.run(session_register.around("s3", who, step(), lambda: "s3"))
    events = _manifest()
    assert (done.ending, events[-1]["provisional"]) == ("finished", True)
    assert [(e["event"], e["session"]) for e in events] == [("started", "s3"), ("ended", "s3")]
    assert (events[0]["worktree"], events[0]["role"], events[1]["ending"]) == ("/w/shop/c1", "builder", "finished")
    assert session_register.own() == {"s3"}


def test_a_replacement_session_gets_its_own_owner_line():

    async def step():
        return Run("s3-new", "finished", termination=Termination(confirmed=True))

    who = session_register.owner("build", "builder", "", Path("/w"))
    asyncio.run(session_register.around("s3", who, step(), lambda: "s3"))
    started = [e for e in _manifest() if e["event"] == "started"]
    assert [(e["session"], e.get("replaces")) for e in started] == [("s3", None), ("s3-new", "s3")]


@pytest.mark.parametrize("raised", [RuntimeError("runtime gone"), asyncio.CancelledError()])
def test_an_interrupted_session_gets_its_line_and_its_error_goes_on(raised):

    async def step():
        raise raised

    who = session_register.owner("review", "", "", Path("/w"))
    with pytest.raises(type(raised)):
        asyncio.run(session_register.around("s4", who, step(), lambda: "s4"))
    assert [(e["event"], e.get("ending")) for e in _manifest()] == [("started", None), ("ended", "interrupted")]


def test_an_interrupted_replacement_gets_its_owner_line_and_the_interruption():

    async def step():
        raise asyncio.CancelledError

    who = session_register.owner("build", "builder", "", Path("/w"))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(session_register.around("s4", who, step(), lambda: "s4-new"))
    assert [(e["event"], e["session"], e.get("replaces")) for e in _manifest()] == [
        ("started", "s4", None), ("started", "s4-new", "s4"), ("ended", "s4-new", None)]  # fmt: skip
