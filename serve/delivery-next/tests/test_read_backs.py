"""Confirming decisions as they read and acting on OwlBear's own decisions."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Origin, Scope, State, new_id, write
from owlbear_delivery_next.change_contracts.models import Brief, Change, Names, Plan, Step, StepKind, Task
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store import decision_actions, decision_origin, decision_store
from owlbear_delivery_next.state_store.store import Store
from owlbear_delivery_next.workflow_steps import decisions_gate

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"
AUTH = {"authorization": "Bearer t"}


class Host:
    maintenance = None
    wake = SimpleNamespace(set=lambda: None)
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106

    def activity(self, _slug: str) -> Any:
        return Activity(host_up=True)


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def put(shared: DataRepo, *decisions: Decision) -> None:
    for d in decisions:
        write(d, shared.root if d.scope is Scope.GLOBAL else shared.root / d.project)


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    repo = DataRepo(shared_repo[0])
    repo.claim(PROJECT, "github.com/acme/shop-site")
    return repo


@pytest.fixture
def store(tmp_path, shared) -> Store:
    return Store(tmp_path / "store", shared, PROJECT)


def client(store: Store, headers=AUTH) -> TestClient:
    return TestClient(api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers=headers)


@pytest.fixture
def owner(store) -> Iterator[TestClient]:
    with client(store) as http:
        yield http


def now(shared: DataRepo, decision_id: str, project: str = PROJECT) -> Decision:
    return decision_store.load(shared, project).snapshot.get(decision_id).decision


def test_origin_only_correction_preserves_the_confirmation_date(shared):
    rule = make(origin=Origin.DECIDED, read_back=AT.date().isoformat())
    put(shared, rule)
    current = now(shared, rule.id)
    receipts = decision_origin.correct_origin(
        shared,
        PROJECT,
        current.id,
        current.revision,
        origin=Origin.APPROVED,
        reason="It came with an approved proposal, not an owner choice.",
        confirmed=True,
        by="owner",
    )
    successor = now(shared, receipts[0].id)
    assert successor.id != rule.id
    assert successor.read_back == current.read_back


def test_a_confirmation_never_blocks_a_step_or_its_adoption_of_changed_decisions(tmp_path, shared):
    rule = make(title="Pages are plain HTML", statement="No build step.")
    put(shared, rule)
    brief = Brief(version=1, approved_version=1, challenged=1, approved_at=AT, title="Notes", scope=["web"])
    plan = Plan(tasks=[Task(id="t1", title="Show notes", scope=["web"], checks=["true"])])
    c = Change(slug="c1", brief=brief, plan=plan, names=Names(branch="owlbear/c1", target="main"),
               step=Step(kind=StepKind.BUILD, task="t1"))  # fmt: skip
    store = Store(tmp_path / "gate", shared, PROJECT)
    pinned = decisions_gate.pinned(store, c, AT, decisions_gate.loaded(store))[0]
    c = c.model_copy(update={"decisions_baseline": pinned})

    assert decision_actions.read_back(shared, PROJECT, rule.id, rule.revision, confirmed=True, by="owner")[0].saved
    assert decisions_gate.check_step(store, c, AT).result is None
    confirmed = now(shared, rule.id)
    write(confirmed.model_copy(update={"state": State.WITHDRAWN}), shared.root / PROJECT, confirmed.revision)
    gate = decisions_gate.check_step(store, c, AT)

    assert (gate.result, gate.pinned, gate.change.questions) == (None, True, [])
    assert rule.id not in gate.change.decisions_baseline.revisions
    assert f"no longer in force: {rule.id}" in "\n".join(gate.adopted)
    assert loop.next_step(gate.change, AT) == c.step


def test_the_owlbear_scope_lists_owlbears_and_global_decisions_and_the_owner_acts_on_them(owner, shared):
    ours, wide, mine = make(project="owlbear", title="Lint once"), make(scope=Scope.GLOBAL, project=""), make()
    put(shared, ours, wide, mine)

    listed = owner.get("/api/next/decisions", params={"where": "owlbear"}).json()
    entry = owner.get(f"/api/next/decisions/{ours.id}", params={"where": "owlbear"})
    missing = owner.get(f"/api/next/decisions/{ours.id}")
    done = owner.post(f"/api/next/decisions/{ours.id}/withdraw", params={"where": "owlbear"},
                      json={"revision": ours.revision, "reason": "Linting moved to CI."})  # fmt: skip

    assert listed["project"] == "owlbear"
    assert {d["id"] for d in listed["decisions"]} == {ours.id, wide.id}
    assert (entry.status_code, missing.status_code) == (200, 404)
    assert done.json()["saved"] is True
    assert now(shared, ours.id, "owlbear").state is State.WITHDRAWN
    assert not (shared.root / PROJECT / "decisions" / f"{ours.id}.md").exists()
