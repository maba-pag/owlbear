"""Decision details retain unfinished Change pins and the owner's replacement mark."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, write
from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_contracts.decision_records import DecisionBaseline, Said
from owlbear_delivery_next.change_contracts.models import Brief, Change, Step, StepKind
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.machine_host import app, project
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import Host, HostRecord
from owlbear_delivery_next.state_store import (
    decision_store,
)
from owlbear_delivery_next.state_store.store import Store

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT, OTHER = "shop-site", "blog"
AUTH = {"authorization": "Bearer t"}
CHAT = AUTH | {chat_contract.USE: "chat", chat_contract.HEADER: str(chat_contract.CHAT)}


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


def pair(rationale: str = "", **scope) -> tuple[Decision, Decision]:
    """An old rule, replaced, and its successor in force."""
    old = make(state=State.REPLACED, **scope)
    new = make(title="Notes live in Postgres", statement="Notes live in Postgres.", rationale=rationale,
               links=(Link(type=LinkType.REPLACES, target=old.id),), **scope)  # fmt: skip
    return old, new


def publish(shared: DataRepo, *decisions: Decision) -> None:
    for d in decisions:
        write(d, shared.root if d.scope is Scope.GLOBAL else shared.root / d.project)
    git(shared.root, "add", "-A")
    git(shared.root, "commit", "-qm", "seed")
    git(shared.root, "push", "-q", "origin", "HEAD")


def clone(tmp_path: Path, name: str, files: list[str], *, origin: bool = True) -> Path:
    """A project checkout, pushed to a local bare remote whose default branch ``origin/HEAD`` names."""
    path = tmp_path / name
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    for f in files:
        (path / f).parent.mkdir(parents=True, exist_ok=True)
        (path / f).write_text("x\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "start", "--allow-empty")
    if origin:
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / f"{name}.git"))
        git(path, "remote", "add", "origin", str(tmp_path / f"{name}.git"))
        git(path, "push", "-q", "-u", "origin", "main")
        git(path, "remote", "set-head", "origin", "main")
    return path


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    repo = DataRepo(shared_repo[0])
    repo.claim(PROJECT, "github.com/acme/shop-site")
    repo.claim(OTHER, "github.com/acme/blog")
    return repo


@pytest.fixture
def store(tmp_path, shared) -> Store:
    return Store(tmp_path / "store", shared, PROJECT)


def test_project_details_show_the_change_pinned_to_the_replaced_rule(shared, store):
    other = make(title="Tags", statement="Tags.", state=State.REPLACED)
    later = make(title="Tags 2", statement="Tags two.", links=(Link(type=LinkType.REPLACES, target=other.id),))
    publish(shared, other, later)
    with store.lock("c3") as lock:
        said = {other.id: Said(title=other.title, statement=other.statement)}
        pin = DecisionBaseline(commit="c", at=AT, revisions={other.id: other.rule_revision}, said=said)
        store.write(lock, Change(slug="c3", step=Step(kind=StepKind.BUILD), decisions_baseline=pin))
    got = client(store).get(f"/api/next/decisions/{other.id}").json()
    assert got["changes"] == [
        {"slug": "c3", "handle": "", "title": "", "step": "build", "applies": True, "revision": other.rule_revision}
    ]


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


def test_the_machine_host_lists_unfinished_pins_on_every_project_it_serves(tmp_path, shared, monkeypatch):
    (local_home.root() / "data.json").write_text(json.dumps({"repository": str(shared.root)}))
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_spawn", lambda _self, slug: pytest.fail(f"no runner starts here ({slug})"))
    old, new = pair(scope=Scope.GLOBAL, project="")
    publish(shared, old, new)
    record = HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106
    machine = Machine(record)
    try:
        http = TestClient(app.create(machine), base_url="http://127.0.0.1", headers=AUTH)
        wanted = {}
        for name, files in ((PROJECT, ["web/a.js"]), (OTHER, ["notes.md"])):
            path, url = clone(tmp_path, name, files), f"git@github.com:acme/{name}.git"
            git(path, "remote", "set-url", "origin", url)  # the project's identity; Git fetches the local remote
            git(path, "config", f"url.{tmp_path / name}.git.insteadOf", url)
            added = http.post("/api/next/projects", json={"path": str(path)})
            assert added.status_code == 200
            pid = added.json()["id"]
            loaded = machine.projects[pid].store
            pin = DecisionBaseline(commit="c", at=AT, revisions={old.id: old.rule_revision},
                                   said={old.id: Said(title=old.title, statement=old.statement)})  # fmt: skip
            current = Change(slug="c1", handle="c1", brief=Brief(title=name), step=Step(kind=StepKind.BUILD),
                             decisions_baseline=pin)  # fmt: skip
            for c in (current, current.model_copy(update={"slug": "c2", "handle": "c2", "finished_at": AT})):
                with loaded.lock(c.slug) as lock:
                    loaded.write(lock, c)
            wanted[name] = {"slug": "c1", "handle": "c1", "title": name, "step": "build", "applies": True,
                            "revision": old.rule_revision, "pid": pid, "project": name}  # fmt: skip
        got = http.get(f"/api/next/decisions/{old.id}/changes").json()
    finally:
        machine.stop_all()
    assert sorted(got["changes"], key=lambda c: c["project"]) == [wanted[n] for n in sorted(wanted)]
