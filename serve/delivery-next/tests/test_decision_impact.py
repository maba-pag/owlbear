"""A replacement records the owner's mark without scheduling fixes."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Origin, Scope, State, new_id, write
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store import decision_store
from owlbear_delivery_next.state_store.store import Store

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"
AUTH = {"authorization": "Bearer t"}


def git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def publish(shared: DataRepo, *decisions: Decision) -> None:
    for d in decisions:
        write(d, shared.root if d.scope is Scope.GLOBAL else shared.root / d.project)
    git(shared.root, "add", "-A")
    git(shared.root, "commit", "-qm", "seed")
    git(shared.root, "push", "-q", "origin", "HEAD")


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    repo = DataRepo(shared_repo[0])
    repo.claim(PROJECT, "github.com/acme/shop-site")
    return repo


@pytest.fixture
def store(tmp_path, shared) -> Store:
    return Store(tmp_path / "store", shared, PROJECT)


def client(store: Store) -> TestClient:
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106
    host = SimpleNamespace(wake=SimpleNamespace(set=lambda: None), record=record, maintenance=None)
    return TestClient(api.create_app(store, "t", host), base_url="http://127.0.0.1", headers=AUTH)


def successor(shared: DataRepo, old_id: str) -> Decision:
    view = decision_store.load(shared, PROJECT).snapshot
    return next(e.decision for e in view.entries if any(link.target == old_id for link in e.decision.links))


@pytest.mark.parametrize(
    ("effect", "mark"),
    [("wording", "Effect on existing work: wording only"),
     ("forbids", "Effect on existing work: it forbids existing behaviour"), ("", "")],
)  # fmt: skip
def test_the_owner_marks_a_replacement_and_its_successor_records_it(shared, store, github, effect, mark):
    old = make(rationale="Effect on existing work: wording only")  # an inherited mark never counts
    publish(shared, old)
    body = {"revision": old.revision, "statement": "Notes live in Postgres.", "reason": "Scale.", "effect": effect,
            "confirmed": True}  # fmt: skip
    assert client(store).post(f"/api/next/decisions/{old.id}/replace", json=body).json()["saved"]
    new = successor(shared, old.id)
    marks = [line for line in new.rationale.split("\n\n") if line.startswith("Effect on existing work:")]
    assert marks == ([mark] if mark else [])
    assert github.issues == {}  # activating or replacing schedules nothing
