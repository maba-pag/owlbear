"""SDK permission denial, teardown and the judge worktree."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from copilot.session_events import PermissionRequestWrite

from owlbear_delivery_next.change_contracts.models import Change, StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.tools import Worktree
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.runtimes import sdk_adapter, sdk_teardown, sdk_usage
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import sessions


@pytest.fixture
def place(tmp_path) -> SimpleNamespace:
    own, elsewhere = tmp_path / "worktrees" / "c1", tmp_path / "elsewhere"
    own.mkdir(parents=True)
    elsewhere.mkdir()
    store = Store(tmp_path / "store")
    store.db.check()
    store.write(Lock("c1"), Change(slug="c1"))
    return SimpleNamespace(own=own, elsewhere=elsewhere.resolve(), store=store)


def config(place, **kw: Any) -> sdk_adapter.Session:
    made = sdk_adapter.Session(
        StepKind.BUILD, place.own, "s1", "m", resume=False, policy=Policy(place.own),
        observe=lambda: Worktree("a", "a"), checks=(), subagents=True, model="gpt-6-luna",
        journal=sdk_adapter.Journal(lambda event: place.store.log(Lock("c1"), "c1", event)),
    )  # fmt: skip
    return dataclasses.replace(made, **kw)


def test_a_run_denies_a_write_in_a_read_only_session_and_tears_down_at_the_deadline(place, monkeypatch) -> None:
    outside = str(place.elsewhere / "secret.txt")

    class Session:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts
            self.rpc = SimpleNamespace(usage=SimpleNamespace(get_metrics=self.metrics))

        async def metrics(self) -> None:
            raise RuntimeError

        async def send(self, *_a, **_k) -> None:
            request = PermissionRequestWrite.from_dict({
                "kind": "write", "toolCallId": "c1", "canOfferSessionApproval": False, "diff": "",
                "fileName": outside, "intention": "edit",
            })  # fmt: skip
            Client.decided.append(type(self.opts["permissions"]["on_request"](request, None)).__name__)

    class Client:
        decided: ClassVar[list[str]] = []
        sessions: ClassVar[list[Session]] = []

        def __init__(self, **_k) -> None:
            pass

        async def start(self) -> None:
            pass

        async def create_session(self, **opts) -> Session:
            Client.sessions.append(Session(opts))
            return Client.sessions[-1]

    async def teardown(_client, _session, _st) -> Termination:
        return Termination(confirmed=True)

    monkeypatch.setattr(sdk_adapter, "CopilotClient", Client)
    monkeypatch.setattr(sdk_adapter, "cli_path", lambda: "copilot")
    monkeypatch.setattr(sdk_teardown, "teardown", teardown)
    monkeypatch.setattr(sdk_usage, "USAGE_PAUSE", 0)
    read_only = Policy(place.own, write=False)
    ran = asyncio.run(sdk_adapter.run(config(place, limit=0.2, policy=read_only)))
    assert ran.ending == "deadline"
    assert ran.denials
    assert ran.termination == Termination(confirmed=True)
    assert Client.decided == ["PermissionDecisionReject"]
    refused = asyncio.run(sdk_adapter.run(dataclasses.replace(config(place), model=None)))
    assert refused.ending == "error"


class _MadeError(Exception):
    pass


def test_a_judges_session_uses_the_folder_it_runs_in(place, tmp_path, monkeypatch) -> None:
    built: list[sdk_adapter.Session] = []

    def isolated(_store, _lock, _change, _source, make, _go, **_kw):
        built.extend(make(tmp_path / "read-only"))
        raise _MadeError

    monkeypatch.setattr(sessions, "isolated", isolated)
    with pytest.raises(_MadeError):
        sessions.judges(
            place.store,
            Lock("c1"),
            SimpleNamespace(brief=SimpleNamespace(ui=False)),
            place.own,
            lambda _at: [("review", config(place))],
        )
    (cfg,) = built
    assert cfg.worktree == tmp_path / "read-only"
