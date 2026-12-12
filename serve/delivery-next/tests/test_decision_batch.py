"""An atomic decision save and the list read that can overlap it."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Origin, Scope, State, new_id, write
from owlbear_delivery_next.project_host import decision_routes
from owlbear_delivery_next.state_store import (
    decision_store,
)
from owlbear_delivery_next.state_store.decision_errors import IN_PROGRESS, SAVING

from . import test_decision_routes

shared = test_decision_routes.shared
PROJECT = "shop-site"
AT = datetime(2026, 10, 21, 9, tzinfo=UTC)


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


@pytest.fixture
def picking(shared):
    """Retain the storage tests' binding name without constructing Picking."""
    return SimpleNamespace(shared=shared)


def _seed(picking):
    old = make(statement="Notes live in SQLite.")
    write(old, picking.shared.root / PROJECT)
    picking.shared.git("add", "-A")
    picking.shared.git("commit", "-qm", "seed")
    picking.shared.git("push", "-q")
    return old


def test_refused_batch_leaves_the_files_unchanged(picking):
    _seed(picking)
    unrelated = make(title="Notes use UTC", statement="All note timestamps use UTC.")
    receipt = decision_store.save(picking.shared, unrelated, expected_revision="stale", message="decisions: refused")
    assert not receipt.saved


def test_a_save_that_starts_and_ends_during_a_list_read_is_refused(picking, owner_api, monkeypatch):
    shared = picking.shared
    old = make()
    assert decision_store.save(shared, old, expected_revision=None, message="decisions: old").saved
    head = shared.git("rev-parse", "HEAD").stdout
    load = decision_store.load

    def list_overlaps(ref, project):
        shown = load(ref, project)
        with decision_store.ADMIT_BY.set(0):
            said = decision_store.save(ref, make(), expected_revision=None, message="decisions: late")
        assert not said.saved
        assert said.notice == decision_store.LATE
        return shown

    monkeypatch.setattr(decision_store, "load", list_overlaps)
    listed = owner_api.get("/decisions", headers={"host": "localhost"}).json()
    assert listed == {"available": False, "reason": f"{IN_PROGRESS} ({SAVING})", "decisions": []}
    assert shared.git("rev-parse", "HEAD").stdout == head


@pytest.fixture
def owner_api(picking):
    app = FastAPI()
    app.include_router(decision_routes.router(lambda: picking.shared, lambda: PROJECT))
    return TestClient(app)
