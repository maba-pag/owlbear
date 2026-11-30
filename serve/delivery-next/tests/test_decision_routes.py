"""The Decisions page's API and the chat tools on it: list, entry, the owner's actions, refusals (TD-419 slice 5a)."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Link, LinkType, Origin, ReadBackKind, Scope, State, new_id, write
from owlbear_decisions.validate import validate_repo
from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_contracts.models import Brief, Change, Names, Plan, Step, StepKind, Task
from owlbear_delivery_next.commands import chat_client, mcp_server
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import publication_hold
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store import (
    decision_actions,
    decision_batch,
    decision_recovery,
    decision_store,
    decision_sync,
)
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import decisions_gate

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"
AUTH = {"authorization": "Bearer t"}
CHAT = AUTH | {chat_contract.USE: "chat", chat_contract.HEADER: str(chat_contract.CHAT)}


class Host:
    wake = SimpleNamespace(set=lambda: None)
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106
    repo = None  # the impact report says it does not know the clone
    maintenance = None  # no running maintenance: owns no pack sessions


def git(cwd: Path, *args: str) -> str:
    if (cwd / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def decided(**changes) -> Decision:
    return make(origin=Origin.DECIDED, read_back=AT.date().isoformat(), **changes)


def today() -> str:
    return datetime.now(UTC).date().isoformat()


def worldwide(**changes) -> Decision:
    return make(scope=Scope.GLOBAL, project="", title="Pages are plain HTML", statement="No build step.", **changes)


def after(old: Decision, **changes) -> Decision:
    return make(links=(Link(type=LinkType.REPLACES, target=old.id),), **changes)


def seed(shared: DataRepo, *decisions: Decision) -> None:
    """Write *decisions* in their layers and publish them as one commit."""
    for d in decisions:
        folder = shared.root if d.scope is Scope.GLOBAL else shared.root / d.project
        write(d, folder / "changes" / d.change if d.scope is Scope.CHANGE else folder)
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


@pytest.fixture
def owlbear_shared(shared) -> DataRepo:
    shared.claim("owlbear", "github.com/maba-pag/owlbear")
    return shared


def client(store: Store, headers=AUTH) -> TestClient:
    return TestClient(api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers=headers)


@pytest.fixture
def owner(store) -> Iterator[TestClient]:
    with client(store) as http:
        yield http


def now(shared: DataRepo, decision_id: str) -> Decision:
    return decision_store.load(shared, PROJECT).snapshot.get(decision_id).decision


def act(c: TestClient, d: Decision, action: str, **body):
    return c.post(f"/api/next/decisions/{d.id}/{action}", json={"revision": d.revision, **body})


def listed(c: TestClient, **query) -> list[str]:
    return [d["title"] for d in c.get("/api/next/decisions", params=query).json()["decisions"]]


def test_without_a_shared_repository_the_tab_says_so(tmp_path):
    got = client(Store(tmp_path / "store")).get("/api/next/decisions").json()
    assert (got["available"], got["decisions"]) == (False, [])
    searched = client(Store(tmp_path / "store")).get("/api/next/decisions", params={"text": "notes"}).json()
    assert (searched["available"], searched["decisions"]) == (False, [])
    assert client(Store(tmp_path / "store"), headers={}).get("/api/next/decisions").status_code == 401


@pytest.mark.parametrize("broken", ["invalid", "unreadable"])
def test_a_search_over_an_unusable_decision_file_says_the_list_is_unavailable(owner, shared, broken):
    kept, bad = make(), make()
    seed(shared, kept, bad)
    path = shared.root / PROJECT / "decisions" / f"{bad.id}.md"
    if broken == "invalid":
        path.write_text("nothing\n")
    else:
        path.chmod(0)
    try:
        got = owner.get("/api/next/decisions", params={"text": "notes"}).json()
    finally:
        path.chmod(0o644)
    assert (got["available"], got["decisions"]) == (False, [])
    assert f"{bad.id}.md: " in got["reason"]


def test_the_list_filters_by_scope_state_origin_topic_read_back_and_text(owner, shared):
    seed(shared, make(title="Notes in SQLite", topic="storage"), worldwide(origin=Origin.DECIDED,
        read_back="2026-10-20"),
        make(title="Tags are free text", statement="Any tag.", state=State.DRAFT),
        make(title="Old export", state=State.WITHDRAWN))  # fmt: skip

    assert sorted(listed(owner, where="project")) == ["Notes in SQLite", "Tags are free text"]
    assert listed(owner, where="global") == ["Pages are plain HTML"]
    assert len(listed(owner)) == 3
    assert "Old export" in listed(owner, retired="true")
    assert listed(owner, state="withdrawn") == ["Old export"]
    assert listed(owner, origin="decided") == ["Pages are plain HTML"]
    assert listed(owner, topic="storage") == ["Notes in SQLite"]
    assert listed(owner, read_back="done") == ["Pages are plain HTML"]
    assert listed(owner, text="sqlite") == ["Notes in SQLite"]
    assert listed(owner, text="export", retired="true") == ["Old export"]
    assert listed(owner, text="export", state="withdrawn") == ["Old export"]
    assert listed(owner, text="export") == []
    assert owner.get("/api/next/decisions").json()["topics"] == ["storage"]


def test_an_entry_shows_provenance_links_both_ways_history_and_the_changes_that_pinned_it(owner, store, shared):
    old = make(title="Notes in a file", state=State.REPLACED)
    rule = after(old, title="Notes in SQLite", source="chat")
    seed(shared, old, rule)
    brief = Brief(version=1, approved_version=1, challenged=1, approved_at=AT, title="Notes", scope=["web"])
    plan = Plan(tasks=[Task(id="t1", title="Show notes", scope=["web"], checks=["true"])])
    c = Change(slug="c1", brief=brief, plan=plan, names=Names(branch="owlbear/c1", target="main"),
               step=Step(kind=StepKind.BUILD, task="t1"))  # fmt: skip
    pinned = decisions_gate.pinned(store, c, AT, decisions_gate.loaded(store))[0]
    store.write(Lock("c1"), c.model_copy(update={"decisions_baseline": pinned}))

    got = owner.get(f"/api/next/decisions/{rule.id}").json()
    back = owner.get(f"/api/next/decisions/{old.id}").json()

    assert (got["origin"], got["actor"], got["source"]) == ("autonomous", "shaper", "chat")
    assert (got["inherited"], "owner_words" in got) == (False, False)
    assert got["revision"] == rule.revision
    assert [(link["type"], link["id"], link["state"]) for link in got["links"]] == [("replaces", old.id, "replaced")]
    assert [(link["type"], link["id"]) for link in back["linked_from"]] == [("replaces", rule.id)]
    assert [h["action"] for h in got["history"]] == ["changed"]  # "seed" is no known action
    assert all(set(h) == {"commit", "at", "action"} for h in got["history"])
    assert [(p["slug"], p["applies"], p["revision"]) for p in got["changes"]] == [("c1", True, rule.rule_revision)]
    assert owner.get(f"/api/next/decisions/{new_id()}").status_code == 404


def test_the_owner_replaces_a_decision_with_his_successor_and_gets_its_receipts(owner, shared, shared_repo):
    old = make()
    seed(shared, old)
    head = git(shared.root, "rev-parse", "HEAD")

    stale = owner.post(
        f"/api/next/decisions/{old.id}/replace",
        json={"revision": "0" * 64, "statement": "Other.", "reason": "r", "confirmed": True},
    )
    assert stale.status_code == 200
    refused = stale.json()
    assert (refused["saved"], refused["receipts"][0]["saved"]) == (False, False)
    assert refused["receipts"][0]["notice"] == (
        f"{old.id} changed since it was read (now {old.revision[:12]}); reload and decide again"
    )
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, old.id)) == (head, old)

    got = act(owner, old, "replace", statement="Notes live in Postgres.", confirmed=True, reason="It grew.")
    got = got.json()

    new_id_ = got["receipts"][0]["id"]
    new = now(shared, new_id_)
    assert got["saved"] is True
    assert [(r["id"], r["saved"], r["committed"], r["published"]) for r in got["receipts"]] == [
        (new.id, True, True, True), (old.id, True, True, True)]  # fmt: skip
    assert got["receipts"][0]["active"] is True
    assert (new.state, new.origin, new.read_back) == (State.IN_FORCE, Origin.DECIDED, today())
    assert new.links == (Link(type=LinkType.REPLACES, target=old.id),)
    assert (new.title, new.actor, new.rationale) == (old.title, "owner", "Why it changed: It grew.")
    assert now(shared, old.id).state is State.REPLACED  # kept, never deleted
    assert git(shared_repo[1], "log", "-1", "--format=%B", "main") == f"decisions: replace {old.id} with {new.id}"
    one_commit = git(shared_repo[1], "show", "--name-only", "--format=", "main").splitlines()
    assert sorted(one_commit) == sorted(f"{PROJECT}/decisions/{d.id}.md" for d in (old, new))


def test_replacing_an_exception_keeps_its_exception_to_link(owner, shared):
    wide = worldwide()
    seed(shared, wide)
    made = act(owner, wide, "exception", statement="Build here.", confirmed=True).json()
    mine = now(shared, made["receipts"][0]["id"])

    got = act(owner, mine, "replace", statement="Build here, minified.", reason="Smaller pages.", redecide=True,
              confirmed=True).json()  # fmt: skip

    new = now(shared, got["receipts"][0]["id"])
    assert got["saved"] is True
    assert new.links == (Link(type=LinkType.REPLACES, target=mine.id), Link(type=LinkType.EXCEPTION_TO, target=wide.id))
    assert got["receipts"][0]["active"] is True


@pytest.mark.parametrize(("action", "confirmed"), [("replace", None), ("exception", False)])
def test_a_successor_the_owner_did_not_confirm_is_refused_and_writes_nothing(owner, shared, action, confirmed):
    rule = worldwide() if action == "exception" else make()
    seed(shared, rule)
    head = git(shared.root, "rev-parse", "HEAD")
    body = {"revision": rule.revision, "statement": "Other.", "reason": "r"}
    body |= {} if confirmed is None else {"confirmed": confirmed}

    got = owner.post(f"/api/next/decisions/{rule.id}/{action}", json=body)

    assert got.status_code == 422
    assert got.json()["detail"] == decision_actions.NOT_CONFIRMED
    assert git(shared.root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("action", ["replace", "withdraw", "activate", "promote", "keep", "propose"])
def test_a_supersession_without_a_reason_is_refused_and_writes_nothing(owner, store, shared, action):
    old = make(state=State.REPLACED) if action == "keep" else make()
    rule = after(old, state=State.DRAFT) if action == "activate" else after(old, conflict=True)
    seed(shared, old, *([rule] if action in {"activate", "keep"} else []))
    head = git(shared.root, "rev-parse", "HEAD")
    target = rule if action in {"activate", "keep"} else old
    body = {"revisions": {rule.id: rule.revision}} if action == "keep" else {"revision": target.revision}
    body |= {"statement": "Other.", "reason": "  ", "confirmed": True} if action == "replace" else {}
    if action == "propose":
        got = client(store, CHAT).post("/api/next/decisions/propose",
                                       json={"title": "x", "statement": "x", "replaces": old.id})  # fmt: skip
    else:
        got = owner.post(f"/api/next/decisions/{target.id}/{action}", json=body)

    assert got.status_code == 422
    assert "say why" in got.json()["detail"]
    assert git(shared.root, "rev-parse", "HEAD") == head


def test_replacing_or_withdrawing_a_decided_decision_needs_the_owners_re_decision(owner, shared):
    rule = decided()
    seed(shared, rule)

    refused = act(owner, rule, "replace", statement="Notes live in Postgres.", reason="r", confirmed=True)
    kept = act(owner, rule, "withdraw", reason="moot")
    redecided = act(owner, rule, "replace", statement="Notes live in Postgres.", redecide=True, reason="r",
                    confirmed=True)  # fmt: skip

    assert (refused.status_code, kept.status_code) == (409, 409)
    assert "re-decide" in refused.json()["detail"]
    assert redecided.json()["saved"] is True
    assert now(shared, rule.id).state is State.REPLACED


def test_a_second_reversal_is_the_owners_re_decision_only(owner, store, shared):
    chat = client(store, CHAT)
    first = make(state=State.REPLACED)
    second = after(first, title="Notes", statement="Postgres.", origin=Origin.APPROVED)  # the first reversal
    seed(shared, first, second)

    again = {"title": "Notes", "statement": "A file.", "replaces": second.id, "reason": "r"}
    again["revision"] = second.revision
    refused = chat.post("/api/next/decisions/propose", json=again)
    unworded = after(second, state=State.DRAFT, statement="A JSON file.")
    seed(shared, unworded)
    unconfirmed = act(owner, unworded, "activate", reason="r")
    confirmed = act(owner, unworded, "activate", redecide=True, reason="r").json()

    assert refused.status_code == 409
    assert "second reversal" in refused.json()["detail"]
    assert unconfirmed.status_code == 409
    assert confirmed["saved"] is True
    assert now(shared, unworded.id).origin is Origin.DECIDED
    assert now(shared, unworded.id).read_back == today()
    assert decision_actions.reversals({d.id: d for d in (first, second)}, now(shared, unworded.id)) == 2


@pytest.mark.parametrize("action", ["replace", "withdraw", "activate", "promote", "exception", "keep"])
def test_a_chat_tool_never_takes_the_owners_actions(store, shared, action):
    rule = make(state=State.DRAFT) if action == "activate" else make()
    seed(shared, rule)
    body = {"revision": rule.revision, "statement": "x"} if action in {"replace", "exception"} else {}
    body = {"revisions": {rule.id: rule.revision}} if action == "keep" else body or {"revision": rule.revision}

    got = client(store, CHAT).post(f"/api/next/decisions/{rule.id}/{action}", json=body)

    assert got.status_code == 403
    assert now(shared, rule.id) == rule


def test_a_chat_proposal_is_a_draft_unless_confirmed_and_never_replaces_a_decided_or_global_one(store, shared):
    chat, rule, wide = client(store, CHAT), decided(), worldwide()
    seed(shared, rule, wide)
    head = git(shared.root, "rev-parse", "HEAD")

    def replacing(old: Decision) -> Any:
        body = {"title": "x", "statement": "x", "replaces": old.id, "revision": old.revision, "reason": "r"}
        return chat.post("/api/next/decisions/propose", json=body)

    on_decided, on_global = replacing(rule), replacing(wide)
    with_words = chat.post("/api/next/decisions/propose",
                           json={"title": "x", "statement": "x", "words": "Ada's secret wording"})  # fmt: skip

    assert (on_decided.status_code, on_global.status_code, with_words.status_code) == (409, 422, 422)
    assert "secret wording" not in with_words.text  # a refused value is never echoed (TD-449)
    assert with_words.json()["detail"] == [
        {"loc": ["body", "words"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}
    ]
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, rule.id), now(shared, wide.id)) == (head, rule, wide)


def test_a_recommendation_the_owner_took_is_approved_never_without_his_confirmation(store, shared):
    """A confirmed chat decision can be `approved`, new or replacing a decided one; unconfirmed it is refused."""
    chat, rule = client(store, CHAT), decided()
    seed(shared, rule)
    head = git(shared.root, "rev-parse", "HEAD")
    approved = {"title": "Tags", "statement": "Tags are free.", "origin": "approved"}

    claimed = chat.post("/api/next/decisions/propose", json=approved)
    assert claimed.status_code == 422
    assert claimed.json()["detail"] == decision_actions.UNAPPROVED
    assert git(shared.root, "rev-parse", "HEAD") == head

    new = chat.post("/api/next/decisions/propose", json=approved | {"confirmed": True}).json()
    body = approved | {"confirmed": True, "replaces": rule.id, "revision": rule.revision, "reason": "r"}
    successor = chat.post("/api/next/decisions/propose", json=body | {"redecide": True}).json()

    one, two = now(shared, new["receipts"][0]["id"]), now(shared, successor["receipts"][0]["id"])
    assert (one.state, one.origin, one.read_back) == (State.IN_FORCE, Origin.APPROVED, today())
    assert (two.state, two.origin, two.read_back) == (State.IN_FORCE, Origin.APPROVED, today())
    assert now(shared, rule.id).state is State.REPLACED
    assert "impact" in successor


def test_promotion_makes_a_linked_global_successor_and_keeps_the_source(owner, shared):
    source = decided()
    seed(shared, source)

    got = act(owner, source, "promote", reason="Every project wants it.").json()

    wide = now(shared, got["receipts"][0]["id"])
    kept = now(shared, source.id)
    assert got["saved"] is True
    assert (wide.scope, wide.state, wide.origin, wide.read_back) == (
        Scope.GLOBAL, State.IN_FORCE, Origin.DECIDED, today())  # fmt: skip
    assert wide.links == (Link(type=LinkType.PROMOTED_FROM, target=source.id),)
    assert (kept.state, kept.statement) == (State.REPLACED, source.statement)
    assert wide.rationale.endswith("\n\nWhy it changed: Every project wants it.")
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: promote {source.id} to global as {wide.id}"
    assert "Every project wants it" not in git(shared.root, "log", "--format=%B")
    assert validate_repo(shared.root) == []
    assert act(owner, wide, "promote", reason="r").status_code == 422  # nothing is wider than Global
    assert decision_actions.reversals({source.id: source}, after(wide)) == 1  # lineage carries over


def test_an_exception_is_recorded_to_a_global_decision_only(owner, shared):
    wide, local = worldwide(), make()
    seed(shared, wide, local)

    refused = act(owner, local, "exception", statement="Here too.", confirmed=True)
    got = act(owner, wide, "exception", statement="This project builds its pages.", confirmed=True).json()

    mine = now(shared, got["receipts"][0]["id"])
    assert refused.status_code == 422
    assert (mine.scope, mine.project) == (Scope.PROJECT, PROJECT)
    assert (mine.origin, mine.state, mine.read_back) == (Origin.DECIDED, State.IN_FORCE, today())
    assert mine.links == (Link(type=LinkType.EXCEPTION_TO, target=wide.id),)
    assert now(shared, wide.id).state is State.IN_FORCE


def test_resolving_a_conflict_leaves_exactly_one_successor_in_force(owner, shared):
    old = make(state=State.REPLACED)
    ours, theirs = after(old, title="Ours", conflict=True), after(old, title="Theirs", conflict=True)
    seed(shared, old, ours, theirs)

    calm = act(owner, old, "keep")
    stale = owner.post(f"/api/next/decisions/{ours.id}/keep",
                       json={"revisions": {ours.id: ours.revision}, "reason": "r"})  # fmt: skip
    both = {ours.id: ours.revision, theirs.id: theirs.revision}
    got = owner.post(f"/api/next/decisions/{ours.id}/keep", json={"revisions": both, "reason": "Ours is simpler."})
    got = got.json()

    assert calm.status_code == 422  # a malformed body: keep names revisions by id
    assert stale.json()["saved"] is False
    assert got["saved"] is True
    view = decision_store.load(shared, PROJECT).snapshot
    assert [e.decision.title for e in view.entries if e.decision.state is State.IN_FORCE] == ["Ours"]
    assert (view.get(theirs.id).decision.state, view.get(ours.id).decision.conflict) == (State.WITHDRAWN, False)
    assert view.get(theirs.id).decision.rationale == "Why it was withdrawn: “Ours” was kept: Ours is simpler."
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: keep {ours.id}"
    assert view.active(ours.id)
    assert owner.post(f"/api/next/decisions/{ours.id}/keep", json={"revisions": {}, "reason": "r"}).status_code == 409


def test_a_read_back_records_only_the_owners_confirmation_and_never_changes_the_origin(store, shared):
    rule, gone = make(inherited=True), make(state=State.WITHDRAWN)
    seed(shared, rule, gone)
    head = git(shared.root, "rev-parse", "HEAD")

    unconfirmed = [act(client(store, CHAT), rule, "read-back", **body) for body in ({}, {"confirmed": False})]
    answered = act(client(store, CHAT), rule, "read-back", confirmed=True, answer="Yes, keep the table.")
    assert [r.status_code for r in [*unconfirmed, answered]] == [422, 422, 422]
    assert "replacement" in unconfirmed[0].json()["detail"]
    assert "keep the table" not in answered.text
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, rule.id)) == (head, rule)  # nothing written

    assert act(client(store, CHAT), gone, "read-back", confirmed=True).status_code == 409
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, gone.id)) == (head, gone)


def test_withdrawing_a_draft_or_a_decision_in_force_keeps_it_in_history(owner, shared):
    draft, rule = make(state=State.DRAFT), make(title="Exports are CSV", rationale="Small data.")
    seed(shared, draft, rule)

    assert act(owner, draft, "withdraw", reason="Not needed.").json()["saved"] is True
    assert act(owner, rule, "withdraw", reason="No notes any more.").json()["saved"] is True
    assert now(shared, rule.id).rationale == "Small data.\n\nWhy it was withdrawn: No notes any more."
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: withdraw {rule.id}"
    assert "No notes any more" not in git(shared.root, "log", "--format=%B")

    assert (now(shared, draft.id).state, now(shared, rule.id).state) == (State.WITHDRAWN, State.WITHDRAWN)
    assert listed(owner) == []
    assert len(listed(owner, retired="true")) == 2


@pytest.fixture
def chat(store, monkeypatch) -> Iterator[chat_client.Chat]:
    """The chat tools of a clone whose host answers in-process, every call marked as the chat's."""
    with client(store, CHAT) as http:
        tools = chat_client.Chat.__new__(chat_client.Chat)
        tools.repo, tools.home = Path(), store.root

        def call(method: str, path: str, body: object = None, timeout: float = 15.0,  # noqa: ARG001
                 headers: dict[str, str] | None = None) -> tuple[int, Any]:  # fmt: skip
            r = http.request(method, f"/api/next{path}", json=body, headers=headers)
            return r.status_code, r.json()

        tools.call = call
        monkeypatch.setitem(mcp_server._STATE, "chat", tools)  # noqa: SLF001 - the server's one chat
        yield tools


def tool(name: str, **args: object) -> dict[str, Any]:
    result = asyncio.run(mcp_server.mcp.call_tool(name, args))
    assert result.is_error is False, result.content
    return result.structured_content


@pytest.mark.usefixtures("chat")
def test_find_decisions_matches_text_scope_and_retired_ones_with_the_revision_a_read_back_names(shared):
    rule, wide, gone = make(), worldwide(), make(title="Old export", statement="CSV.", state=State.WITHDRAWN)
    seed(shared, rule, wide, gone)

    found = tool("find_decisions", text="sqlite")
    everything = tool("find_decisions", where="project", include_retired=True)

    assert found["found"] is True
    assert [(d["id"], d["revision"]) for d in found["decisions"]] == [(rule.id, rule.revision)]
    assert set(found["decisions"][0]) == set(chat_client.SHORT)
    assert [d["title"] for d in tool("find_decisions", where="global")["decisions"]] == [wide.title]
    assert {d["id"] for d in everything["decisions"]} == {rule.id, gone.id}
    assert everything["more"] == 0
    assert [d["id"] for d in tool("find_decisions", text="csv", include_retired=True)["decisions"]] == [gone.id]


@pytest.mark.usefixtures("chat")
def test_find_decisions_counts_what_it_leaves_out(shared, monkeypatch):
    seed(shared, make(), make(title="Tags", statement="Free."), make(title="Exports", statement="CSV."))
    monkeypatch.setattr(chat_client, "FOUND", 2)
    got = tool("find_decisions")
    assert (len(got["decisions"]), got["more"]) == (2, 1)


@pytest.mark.usefixtures("chat")
def test_record_decision_is_a_draft_unless_the_owner_confirmed_it_then_in_force_at_once(shared):
    plain = tool("record_decision", title="Tags", statement="Tags are free text.")
    confirmed = tool("record_decision", title="Tags", statement="Tags are free text.", confirmed=True)

    one, two = now(shared, plain["receipts"][0]["id"]), now(shared, confirmed["receipts"][0]["id"])
    assert plain["saved"] is True
    assert confirmed["saved"] is True
    assert (one.state, one.origin, one.actor, one.read_back) == (State.DRAFT, Origin.AUTONOMOUS, "chat", "none")
    assert (two.state, two.origin, two.read_back) == (State.IN_FORCE, Origin.DECIDED, today())
    assert (one.source, two.actor, two.source) == ("chat", "chat", "chat")
    assert (one.created_at.date().isoformat(), two.created_at.date().isoformat()) == (today(), today())
    assert (plain["receipts"][0]["active"], confirmed["receipts"][0]["active"]) == (False, True)
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: record {two.id}"
    assert "decisions_page" in plain
    found = tool("find_decisions", text="tags")
    assert "owner_words" not in str([plain, confirmed, found])
    params = asyncio.run(mcp_server.mcp.list_tools())
    record = next(t for t in params if t.name == "record_decision").input_schema["properties"]
    assert ("confirmed" in record, "owner_words" in record) == (True, False)


@pytest.mark.usefixtures("chat")
def test_record_decision_replaces_a_decided_decision_only_when_the_owner_re_decided_it(shared):
    rule = decided()
    seed(shared, rule)
    shown = {"decision": rule.id, "revision": rule.revision}
    draft = tool("record_decision", title="Notes", statement="Postgres.", replaces=shown, rationale="It grew.")
    unsaid = tool("record_decision", title="Notes", statement="Postgres.", replaces=shown, rationale="It grew.",
                  confirmed=True)  # fmt: skip
    assert (draft["saved"], unsaid["saved"]) == (False, False)
    assert "re-decides it on the Decisions page" in draft["error"]
    assert "confirm that you re-decide it" in unsaid["error"]
    assert now(shared, rule.id) == rule

    got = tool("record_decision", title="Notes", statement="Postgres.", replaces=shown | {"redecide": True},
               rationale="It grew.", confirmed=True)  # fmt: skip

    new = now(shared, got["receipts"][0]["id"])
    assert (new.state, new.origin, new.actor, new.source) == (State.IN_FORCE, Origin.DECIDED, "chat", "chat")
    assert now(shared, rule.id).state is State.REPLACED


@pytest.mark.usefixtures("chat")
def test_record_decision_says_why_a_draft_replaces_one(shared):
    rule = make()
    seed(shared, rule)
    head = git(shared.root, "rev-parse", "HEAD")
    stale = tool("record_decision", title="Notes", statement="Postgres.", rationale="It grew.",
                 replaces={"decision": rule.id, "revision": "0" * 64})  # fmt: skip
    assert (stale["saved"], stale["receipts"][0]["saved"]) == (False, False)
    assert stale["receipts"][0]["notice"] == (
        f"{rule.id} changed since it was read (now {rule.revision[:12]}); reload and decide again"
    )
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, rule.id)) == (head, rule)
    shown = {"decision": rule.id, "revision": rule.revision}
    bare = tool("record_decision", title="Notes", statement="Postgres.", replaces=shown)
    assert (bare["saved"], "say why" in bare["error"]) == (False, True)
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, rule.id)) == (head, rule)
    got = tool("record_decision", title="Notes", statement="Postgres.", replaces=shown, rationale="It grew.")
    new = now(shared, got["receipts"][0]["id"])
    assert (got["saved"], new.state, new.rationale) == (True, State.DRAFT, "Why it changed: It grew.")


@pytest.mark.usefixtures("chat")
def test_a_confirmed_replacement_retires_its_predecessor_in_one_commit_and_shows_its_impact(shared):
    first = make(state=State.REPLACED)
    rule = after(first, title="Notes", statement="Postgres.")  # replacing it again is a second reversal
    seed(shared, first, rule)
    head = git(shared.root, "rev-parse", "HEAD")
    stale = tool("record_decision", title="Notes", statement="A file.", rationale="Smaller.", confirmed=True,
                 replaces={"decision": rule.id, "revision": "0" * 64})  # fmt: skip
    assert (stale["saved"], git(shared.root, "rev-parse", "HEAD")) == (False, head)

    got = tool("record_decision", title="Notes", statement="A file.", rationale="Smaller.", confirmed=True,
               topic="Storage",
               replaces={"decision": rule.id, "revision": rule.revision, "effect": "forbids"})  # fmt: skip

    new = now(shared, got["receipts"][0]["id"])
    assert (new.state, new.origin, new.read_back, now(shared, rule.id).state) == (
        State.IN_FORCE, Origin.DECIDED, today(), State.REPLACED)  # fmt: skip
    assert new.topic == "Storage"
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: replace {rule.id} with {new.id}"
    assert len(git(shared.root, "show", "--name-only", "--format=", "HEAD").splitlines()) == 2  # both or neither
    assert (got["impact"]["old"]["id"], got["impact"]["effect"]) == (rule.id, "forbids")


def test_a_replacement_whose_answer_was_lost_is_found_with_its_link_and_says_its_impact_is_lost(shared, chat):
    rule = make()
    seed(shared, rule)
    answered = chat.call

    def lost(method: str, path: str, *args: object, **kw: object) -> tuple[int, Any]:
        code, out = answered(method, path, *args, **kw)
        return (chat_client.LOST, {"error": chat_client.UNKNOWN}) if method == "POST" else (code, out)

    chat.call = lost
    got = tool("record_decision", title="Notes", statement="A file.", rationale="Smaller.", confirmed=True,
               replaces={"decision": rule.id, "revision": rule.revision, "effect": "forbids"})  # fmt: skip

    made = [e.decision.id for e in decision_store.load(shared, PROJECT).snapshot.entries if e.decision.id != rule.id]
    assert (got["saved"], [r["id"] for r in got["receipts"]]) == (True, made)
    assert now(shared, rule.id).state is State.REPLACED
    assert got["notice"] == chat_client.SAVED.format(id=made[0]) + chat_client.IMPACT_LOST


def test_a_lost_replacement_found_with_another_effect_on_existing_work_is_unclear(shared, chat):
    rule = make()
    seed(shared, rule)
    answered = chat.call

    def rival_first(method: str, path: str, body: Any = None, **kw: object) -> tuple[int, Any]:
        if method != "POST":
            return answered(method, path, body, **kw)
        assert answered(method, path, body | {"effect": "wording"}, **kw)[1]["saved"]  # another chat, the same words
        assert answered(method, path, body, **kw)[1]["saved"] is False  # this one meets the rule already replaced
        return chat_client.LOST, {"error": chat_client.UNKNOWN}

    chat.call = rival_first
    got = tool("record_decision", title="Notes", statement="A file.", rationale="Smaller.", confirmed=True,
               replaces={"decision": rule.id, "revision": rule.revision, "effect": "forbids"})  # fmt: skip

    entries = decision_store.load(shared, PROJECT).snapshot.entries
    (rival,) = [e.decision.id for e in entries if e.decision.id != rule.id]
    assert (got["saved"], rival in got["error"]) == (None, True)


@pytest.mark.usefixtures("chat")
@pytest.mark.parametrize("confirmed", [False, True])
def test_a_chat_replacement_of_a_change_decision_stays_in_its_change(shared, confirmed):
    rule = make(scope=Scope.CHANGE, change="c1")
    seed(shared, rule)

    got = tool("record_decision", title="Notes", statement="Postgres.", rationale="It grew.", confirmed=confirmed,
               replaces={"decision": rule.id, "revision": rule.revision})  # fmt: skip

    new = now(shared, got["receipts"][0]["id"])
    assert (new.scope, new.project, new.change) == (Scope.CHANGE, PROJECT, "c1")
    assert new.state is (State.IN_FORCE if confirmed else State.DRAFT)


@pytest.mark.usefixtures("chat")
def test_a_chat_replaces_a_global_decision_only_with_a_global_one(shared):
    wide, local = worldwide(), make()
    seed(shared, wide, local)

    def replacing(old: Decision, scope: str) -> dict[str, Any]:
        return tool("record_decision", title="x", statement="Other.", rationale="r", confirmed=True, scope=scope,
                    replaces={"decision": old.id, "revision": old.revision})  # fmt: skip

    departing, widening = replacing(wide, "here"), replacing(local, "global")
    assert "only by an exception" in departing["error"]
    assert "promoting it" in widening["error"]
    got = replacing(wide, "global")
    assert (now(shared, got["receipts"][0]["id"]).scope, now(shared, wide.id).state) == (Scope.GLOBAL, State.REPLACED)


@pytest.mark.usefixtures("chat")
def test_retire_decision_needs_the_owners_confirmation_and_a_decided_one_his_re_decision(shared):
    rule, held = make(), decided(title="Exports are CSV")
    seed(shared, rule, held)
    head = git(shared.root, "rev-parse", "HEAD")

    def retire(d: Decision, **more: object) -> dict[str, Any]:
        return tool("retire_decision", decision=d.id, revision=d.revision, reason="No notes any more.", **more)

    unconfirmed, unsaid = retire(rule), retire(held, confirmed=True)
    assert (unconfirmed["saved"], unsaid["saved"], git(shared.root, "rev-parse", "HEAD")) == (False, False, head)
    assert "confirmed=true" in unconfirmed["error"]
    retired = retire(rule, confirmed=True)
    assert retired["saved"] is True
    assert (retired["impact"]["old"]["id"], retired["impact"]["effect"]) == (rule.id, "withdrawn")
    assert retire(held, confirmed=True, redecide=True)["saved"] is True
    assert (now(shared, rule.id).state, now(shared, held.id).state) == (State.WITHDRAWN, State.WITHDRAWN)


@pytest.mark.parametrize("scope", ["consumer", "global", "change"])
def test_completion_delegation_does_not_extend_to_other_scopes(owner, owlbear_shared, scope):
    fields = {
        "consumer": {"project": PROJECT},
        "global": {"scope": Scope.GLOBAL, "project": ""},
        "change": {"scope": Scope.CHANGE, "project": "owlbear", "change": "one-task"},
    }
    rule = decided(statement="Finish this one-off task after its report is published.", **fields[scope])
    seed(owlbear_shared, rule)
    path = next(owlbear_shared.root.rglob(f"{rule.id}.md"))
    before, head = path.read_bytes(), git(owlbear_shared.root, "rev-parse", "HEAD")
    query = {} if scope == "consumer" else {"where": "owlbear"}

    got = owner.post(
        f"/api/next/decisions/{rule.id}/complete",
        params=query,
        json={"revision": rule.revision, "condition": rule.statement, "evidence": "The fixture report exists."},
    )

    assert got.status_code == 422
    assert "OwlBear" in got.json()["detail"]
    assert path.read_bytes() == before
    assert git(owlbear_shared.root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("problem", ["conflict", "pending", "finding", "wording", "draft"])
def test_completion_does_not_hide_unresolved_or_inactive_authority(owner, owlbear_shared, problem):
    fields = {
        "conflict": {"conflict": True},
        "pending": {
            "read_back": "pending",
            "read_back_why": "The remaining intent needs clarification.",
            "read_back_kind": ReadBackKind.UNCERTAIN,
        },
        "finding": {"statement": "Finish the single task. " * 20},
        "wording": {
            "statement": "Finish the task\u2026",
            "source": "the Decisions page: promoted",
            "rationale": "Whole wording: ambiguous legacy explanation.",
        },
        "draft": {"state": State.DRAFT},
    }
    rule = make(project="owlbear", **fields[problem])
    seed(owlbear_shared, rule)
    path = next(owlbear_shared.root.rglob(f"{rule.id}.md"))
    before, head = path.read_bytes(), git(owlbear_shared.root, "rev-parse", "HEAD")

    got = owner.post(
        f"/api/next/decisions/{rule.id}/complete",
        params={"where": "owlbear"},
        json={"revision": rule.revision, "condition": rule.statement, "evidence": "The fixture report exists."},
    )

    assert got.status_code == 409
    assert path.read_bytes() == before
    assert git(owlbear_shared.root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("field", ["condition", "evidence"])
def test_completion_names_missing_or_blank_proof_without_writing(owner, owlbear_shared, field):
    rule = decided(project="owlbear", statement="This instruction ends when the report is published.")
    seed(owlbear_shared, rule)
    head = git(owlbear_shared.root, "rev-parse", "HEAD")
    body = {"revision": rule.revision, "condition": rule.statement, "evidence": "The fixture report exists."}
    for replacement in ({k: v for k, v in body.items() if k != field}, body | {field: "  "}):
        got = owner.post(
            f"/api/next/decisions/{rule.id}/complete",
            params={"where": "owlbear"},
            json=replacement,
        )
        assert got.status_code == 422
        assert any(error["loc"][-1] == field for error in got.json()["detail"])
        assert git(owlbear_shared.root, "rev-parse", "HEAD") == head


def test_completion_refuses_stale_revisions_and_owner_flags_without_writing(owner, owlbear_shared):
    rule = decided(project="owlbear", statement="This instruction ends when the report is published.")
    seed(owlbear_shared, rule)
    path = next(owlbear_shared.root.rglob(f"{rule.id}.md"))
    before, head = path.read_bytes(), git(owlbear_shared.root, "rev-parse", "HEAD")
    body = {"revision": rule.revision, "condition": rule.statement, "evidence": "The fixture report exists."}
    endpoint = f"/api/next/decisions/{rule.id}/complete"

    stale = owner.post(endpoint, params={"where": "owlbear"}, json=body | {"revision": "0" * 64})
    assert stale.status_code == 200
    assert stale.json()["saved"] is False
    assert "changed since" in stale.json()["receipts"][0]["notice"]
    flags = owner.post(endpoint, params={"where": "owlbear"}, json=body | {"confirmed": True, "redecide": True})
    assert flags.status_code == 422
    assert path.read_bytes() == before
    assert git(owlbear_shared.root, "rev-parse", "HEAD") == head


@pytest.fixture
def completion_competition(shared_repo, tmp_path, shared):
    shared.claim("owlbear", "github.com/maba-pag/owlbear")
    predecessor = decided(project="owlbear", state=State.REPLACED)
    chosen = after(predecessor, project="owlbear", statement="This instruction ends when the report is published.")
    competing = after(predecessor, project="owlbear", statement="Publish the other acceptance report.")
    seed(shared, predecessor, chosen)
    other_path = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(shared_repo[1]), str(other_path))
    git(other_path, "config", "user.name", "fixture")
    git(other_path, "config", "user.email", "fixture@example.invalid")
    other = DataRepo(other_path)
    return shared, chosen, competing, other


def competition_during_save(completion_competition, monkeypatch, stage):
    owlbear_shared, _chosen, competing, other = completion_competition
    prepare, publish, arrived = decision_sync.prepare, decision_sync.publish, []

    def publish_competitor():
        arrived.append(competing.id)
        with monkeypatch.context() as delayed_flags:
            delayed_flags.setattr(decision_store, "_reconcile", lambda root, *_: decision_store.load(root, "owlbear"))
            receipt = decision_store.save(other, competing, expected_revision=None, message="decisions: competitor")
            assert receipt.published

    def synchronize(repo, until, *continuation):
        if stage == "synchronization" and repo.root == owlbear_shared.root and not arrived:
            publish_competitor()
        return prepare(repo, until, *continuation)

    def publishing(repo, paths, message, until, head, *continuation):
        if stage != "synchronization" and repo.root == owlbear_shared.root and not arrived:
            publish_competitor()
        sent = publish(repo, paths, message, until, head, *continuation)
        if (
            stage == "later-publication"
            and repo.root == owlbear_shared.root
            and message.startswith("decisions: complete")
        ):
            msg = "test host stopped after the local completion commit"
            raise OSError(msg)
        return sent

    monkeypatch.setattr(decision_sync, "prepare", synchronize)
    monkeypatch.setattr(decision_sync, "publish", publishing)
    return arrived


@pytest.mark.parametrize("stage", ["synchronization", "publication", "later-publication"])
def test_completion_keeps_a_competing_successor_that_arrives_during_its_save_unresolved(
    owner, completion_competition, monkeypatch, stage
):
    owlbear_shared, chosen, competing, other = completion_competition
    arrived = competition_during_save(completion_competition, monkeypatch, stage)
    got = owner.post(
        f"/api/next/decisions/{chosen.id}/complete",
        params={"where": "owlbear"},
        json={"revision": chosen.revision, "condition": chosen.statement, "evidence": "The fixture report exists."},
    )

    assert arrived == [competing.id]
    if stage == "later-publication":
        assert got.status_code == 409
        assert "test host stopped" in got.json()["detail"]
    else:
        assert got.status_code == 200
        receipt = got.json()["receipts"][0]
        assert receipt["published"] is False
        if stage == "synchronization":
            assert got.json()["saved"] is False
        else:
            assert got.json()["saved"] is True
            assert receipt["committed"] is True
    if stage != "synchronization":
        assert publication_hold.recorded(owlbear_shared, None)
        assert chosen.id in publication_hold.refusal(owlbear_shared, None)
    if stage == "later-publication":
        batch = decision_batch.pending(owlbear_shared)
        assert batch is not None
        assert decision_recovery.finish(owlbear_shared, batch.generation).done
        later = decision_store.save(
            owlbear_shared,
            make(project="owlbear"),
            expected_revision=None,
            message="decisions: unrelated",
        )
        assert not later.published
        attempted = owlbear_shared.git("push", "origin", "HEAD:refs/heads/main")
        assert attempted.returncode
        assert chosen.id in attempted.stderr
    git(other.root, "pull", "-q", "--ff-only")
    seen = decision_store.load(other, "owlbear").snapshot
    assert seen.get(chosen.id).decision.state is State.IN_FORCE
    assert seen.get(chosen.id).decision.revision == chosen.revision
    assert seen.get(competing.id).decision.state is State.IN_FORCE
    assert not seen.active(chosen.id)
    assert not seen.active(competing.id)
    if stage == "synchronization":
        assert git(owlbear_shared.root, "rev-parse", "HEAD") == git(other.root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "damaged",
    [
        "owlbear/decisions/unreadable-\udcff.md",
        "decisions/unreadable-\udcff.md",
        "owlbear/changes/unreadable-\udcff/decisions/{id}.md",
    ],
    ids=["own-file", "global-file", "change-directory"],
)
def test_completion_receipt_escapes_non_utf8_publication_paths(owner, completion_competition, monkeypatch, damaged):
    shared, chosen, _competing, other = completion_competition
    rel = f"owlbear/decisions/{chosen.id}.md"
    head = git(other.root, "rev-parse", "HEAD")
    blob = git(other.root, "rev-parse", f"HEAD:{rel}")
    entry = f"100644,{blob},{damaged.format(id=chosen.id)}"
    added = other.git("update-index", "--add", "--cacheinfo", entry)
    assert added.returncode == 0, added.stderr
    tree = git(other.root, "write-tree")
    remote_commit = git(other.root, "commit-tree", tree, "-p", head, "-m", "unreadable publication path")
    publish, arrived = decision_sync.publish, []

    def publishing(repo, paths, message, until, prepared, *continuation):
        if repo.root == shared.root and not arrived:
            git(other.root, "update-ref", "HEAD", remote_commit)
            pushed = other.git("push", "origin", "HEAD:refs/heads/main")
            assert pushed.returncode == 0, pushed.stderr
            arrived.append(remote_commit)
        return publish(repo, paths, message, until, prepared, *continuation)

    monkeypatch.setattr(decision_sync, "publish", publishing)
    got = owner.post(
        f"/api/next/decisions/{chosen.id}/complete",
        params={"where": "owlbear"},
        json={"revision": chosen.revision, "condition": chosen.statement, "evidence": "The fixture report exists."},
    )

    assert arrived == [remote_commit]
    assert got.status_code == 200
    assert got.json()["saved"] is True
    receipt = got.json()["receipts"][0]
    assert (receipt["committed"], receipt["published"], receipt["active"]) == (True, False, False)
    assert chosen.id in receipt["notice"]
    assert "\\udcff" in receipt["notice"]
    assert "\udcff" not in receipt["notice"]
    assert publication_hold.recorded(shared, None)
    assert other.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0] == remote_commit
    assert git(other.root, "rev-parse", f"HEAD:{rel}") == blob


@pytest.mark.parametrize("recovery", ["finish-with-rival", "abandon"])
def test_a_journal_before_the_first_completion_write_keeps_its_condition_during_head_proof(
    completion_competition, monkeypatch, recovery
):
    shared, chosen, competing, other = completion_competition
    git(shared.root, "commit", "-q", "--allow-empty", "-m", "unpublished unrelated change")
    unproved = git(shared.root, "rev-parse", "HEAD")

    def stop_before_write(*_):
        msg = "test host stopped before the first completion write"
        raise SystemExit(msg)

    with monkeypatch.context() as stopped:
        stopped.setattr(decision_sync, "proved", lambda *_a, **_k: False)
        stopped.setattr(decision_store, "write_batch", stop_before_write)
        with pytest.raises(SystemExit, match="before the first completion write"):
            decision_store.save(
                shared,
                chosen.model_copy(update={"state": State.SPENT}),
                expected_revision=chosen.revision,
                message=f"decisions: complete {chosen.id}",
            )
    batch = decision_batch.pending(shared)
    assert batch is not None
    assert decision_store.files(shared, "owlbear").get(chosen.id).decision.state is State.IN_FORCE
    if recovery == "abandon":
        assert decision_recovery.abandon(shared, batch.generation).done
        assert publication_hold.check(shared, None, fetch=False) == ""
        assert not publication_hold.recorded(shared, None)
        return
    prove, arrived = decision_sync.proved, []

    def prove_then_compete(repo, head, until, *continuation):
        result = prove(repo, head, until, *continuation)
        if repo.root == shared.root and result and not arrived:
            assert publication_hold.recorded(shared, None)
            arrived.append(competing.id)
            with monkeypatch.context() as delayed_flags:
                delayed_flags.setattr(
                    decision_store, "_reconcile", lambda root, *_: decision_store.load(root, "owlbear")
                )
                assert decision_store.save(
                    other, competing, expected_revision=None, message="decisions: rival"
                ).published
        return result

    monkeypatch.setattr(decision_sync, "proved", prove_then_compete)
    finished = decision_recovery.finish(shared, batch.generation)
    assert arrived == [competing.id]
    assert "not yet on the remote" in finished.notice
    assert publication_hold.recorded(shared, None)
    assert chosen.id in publication_hold.refusal(shared, None)
    git(other.root, "pull", "-q", "--ff-only")
    git(other.root, "merge-base", "--is-ancestor", unproved, "HEAD")
    seen = decision_store.load(other, "owlbear").snapshot
    assert seen.get(chosen.id).decision.state is State.IN_FORCE
    assert not seen.active(chosen.id)


def test_completion_can_publish_over_an_unrelated_remote_decision_change(owner, completion_competition, monkeypatch):
    shared, chosen, _competing, other = completion_competition
    unrelated = make(project="owlbear")
    publish, arrived = decision_sync.publish, []

    def publishing(repo, paths, message, until, head, *continuation):
        if repo.root == shared.root and not arrived:
            arrived.append(unrelated.id)
            assert decision_store.save(
                other, unrelated, expected_revision=None, message="decisions: unrelated"
            ).published
        return publish(repo, paths, message, until, head, *continuation)

    monkeypatch.setattr(decision_sync, "publish", publishing)
    got = owner.post(
        f"/api/next/decisions/{chosen.id}/complete",
        params={"where": "owlbear"},
        json={"revision": chosen.revision, "condition": chosen.statement, "evidence": "The fixture report exists."},
    )

    assert arrived == [unrelated.id]
    assert got.status_code == 200
    assert got.json()["receipts"][0]["published"] is True
    assert not publication_hold.recorded(shared, None)
    git(other.root, "pull", "-q", "--ff-only")
    seen = decision_store.load(other, "owlbear").snapshot
    assert seen.get(chosen.id).decision.state is State.SPENT
    assert seen.active(unrelated.id)


def test_an_origin_is_corrected_only_downward_on_the_owners_confirmed_statement(store, shared):
    rule, proposal, gone = decided(), make(origin=Origin.APPROVED), decided(state=State.WITHDRAWN)
    seed(shared, rule, proposal, gone)
    head = git(shared.root, "rev-parse", "HEAD")
    chat = client(store, CHAT)

    refused = [
        act(chat, rule, "correct-origin", origin="approved", reason="An agent proposed it."),
        act(chat, rule, "correct-origin", origin="approved", confirmed=True),
        act(chat, proposal, "correct-origin", origin="approved", reason="r", confirmed=True),
        act(chat, gone, "correct-origin", origin="approved", reason="r", confirmed=True),
        act(chat, rule, "correct-origin", origin="decided", reason="r", confirmed=True),
    ]
    assert [r.status_code for r in refused] == [422, 422, 409, 409, 422]
    assert "confirmed=true" in refused[0].json()["detail"]
    assert "only corrected downward" in refused[2].json()["detail"]
    assert git(shared.root, "rev-parse", "HEAD") == head  # nothing written

    got = act(chat, rule, "correct-origin", origin="approved", reason="An agent proposed it.", confirmed=True).json()

    assert got["saved"] is True
    new = now(shared, got["receipts"][0]["id"])
    assert now(shared, rule.id).state is State.REPLACED  # an accepted origin never changes in place (TD-430)
    assert (new.origin, new.title, new.statement, new.state, new.read_back, new.scope) == (
        Origin.APPROVED, rule.title, rule.statement, State.IN_FORCE, rule.read_back, rule.scope)  # fmt: skip
    assert [(link.type, link.target) for link in new.links] == [(LinkType.REPLACES, rule.id)]
    assert "Origin corrected: decided to approved: An agent proposed it." in new.rationale
    assert "Effect on existing work: wording only" in new.rationale
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: correct-origin {rule.id} with {new.id} (chat)"
    assert act(chat, rule, "correct-origin", origin="approved", reason="r", confirmed=True).json()["saved"] is False


def test_a_correction_keeps_a_pending_read_back_and_waits_for_a_conflict_to_be_resolved(store, shared):
    old = make(state=State.REPLACED)
    ours = after(old, title="Ours", origin=Origin.DECIDED, conflict=True)
    theirs = after(old, title="Theirs", origin=Origin.DECIDED, conflict=True)
    asked = make(origin=Origin.DECIDED, read_back="pending", read_back_why="Still wanted?",
                 read_back_kind=ReadBackKind.UNCERTAIN)  # fmt: skip
    seed(shared, old, ours, theirs, asked)
    chat = client(store, CHAT)

    competing = act(chat, ours, "correct-origin", origin="approved", reason="r", confirmed=True)
    assert competing.status_code == 409
    assert "resolves the conflict first" in competing.json()["detail"]
    got = act(chat, asked, "correct-origin", origin="approved", reason="r", confirmed=True).json()

    new = now(shared, got["receipts"][0]["id"])
    assert got["saved"] is True
    assert (new.read_back, new.read_back_why, new.read_back_kind) == (
        "pending",
        "Still wanted?",
        ReadBackKind.UNCERTAIN,
    )


def test_a_replacement_that_changed_a_rule_keeps_its_origin_and_a_wording_one_is_corrected(store, shared):
    old = make(state=State.REPLACED)
    unmarked = after(old, origin=Origin.DECIDED)
    forbids = after(make(state=State.REPLACED), origin=Origin.DECIDED, rationale="Effect on existing work: it forbids "
                    "existing behaviour")  # fmt: skip
    seed(shared, old, unmarked, forbids)
    chat = client(store, CHAT)

    for rule in (unmarked, forbids):
        refused = act(chat, rule, "correct-origin", origin="approved", reason="r", confirmed=True)
        assert (refused.status_code, "changed the rule it replaced" in refused.json()["detail"]) == (409, True)
    first = decided()
    seed(shared, first)
    corrected = act(chat, first, "correct-origin", origin="approved", reason="r", confirmed=True).json()
    successor = now(shared, corrected["receipts"][0]["id"])
    again = act(chat, successor, "correct-origin", origin="autonomous", reason="r", confirmed=True).json()

    assert again["saved"] is True
    assert now(shared, again["receipts"][0]["id"]).origin is Origin.AUTONOMOUS


def test_a_drafts_origin_is_corrected_in_place(store, shared):
    draft = make(origin=Origin.APPROVED, state=State.DRAFT)
    seed(shared, draft)

    got = act(client(store), draft, "correct-origin", origin="autonomous", reason="r", confirmed=True).json()

    assert (got["saved"], got["receipts"][0]["id"]) == (True, draft.id)
    assert (now(shared, draft.id).origin, now(shared, draft.id).state) == (Origin.AUTONOMOUS, State.DRAFT)
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: correct-origin {draft.id} (owner)"


@pytest.mark.usefixtures("chat")
def test_correct_decision_origin_sends_the_confirmation_and_the_lower_origin(shared):
    rule = decided()
    seed(shared, rule)

    unconfirmed = tool("correct_decision_origin", decision=rule.id, revision=rule.revision, origin="approved",
                       reason="An agent proposed it.")  # fmt: skip
    assert (unconfirmed["saved"], "confirmed=true" in unconfirmed["error"]) == (False, True)
    got = tool("correct_decision_origin", decision=rule.id, revision=rule.revision, origin="approved",
               reason="An agent proposed it.", confirmed=True)  # fmt: skip

    assert got["saved"] is True
    assert now(shared, got["receipts"][0]["id"]).origin is Origin.APPROVED
    params = asyncio.run(mcp_server.mcp.list_tools())
    fields = next(t for t in params if t.name == "correct_decision_origin").input_schema["properties"]
    assert fields["origin"]["enum"] == ["approved", "autonomous"]


@pytest.mark.usefixtures("chat")
def test_read_back_decision_records_only_a_confirmation_and_a_stale_revision_is_refused(shared):
    rule = make(inherited=True)
    seed(shared, rule)
    head = git(shared.root, "rev-parse", "HEAD")

    stale = tool("read_back_decision", decision=rule.id, revision="0" * 64, confirmed=True)
    unconfirmed = tool("read_back_decision", decision=rule.id, revision=rule.revision)
    assert (unconfirmed["saved"], "replacement he confirms" in unconfirmed["error"]) == (False, True)
    assert stale["saved"] is False
    assert (git(shared.root, "rev-parse", "HEAD"), now(shared, rule.id)) == (head, rule)
    queued = tool("queue_read_back", decision=rule.id, revision=rule.revision,
                  why="A second team now edits notes.", kind="uncertain")  # fmt: skip
    assert queued["saved"] is True
    waiting = now(shared, rule.id)
    assert (waiting.read_back, waiting.read_back_why, waiting.read_back_kind) == (
        "pending",
        "A second team now edits notes.",
        ReadBackKind.UNCERTAIN,
    )
    assert (waiting.origin, waiting.statement, waiting.state, waiting.inherited) == (
        rule.origin,
        rule.statement,
        rule.state,
        rule.inherited,
    )
    subject = git(shared.root, "log", "-1", "--format=%B")
    assert subject == f"decisions: queue-read-back {rule.id} (uncertain)"
    assert waiting.read_back_why not in subject
    got = tool("read_back_decision", decision=rule.id, revision=waiting.revision, confirmed=True)
    assert got["saved"] is True
    read = now(shared, rule.id)
    assert (read.read_back, read.origin, read.statement, read.state, read.inherited) == (
        today(),
        Origin.AUTONOMOUS,
        rule.statement,
        rule.state,
        False,
    )
    assert read.rule_revision == rule.rule_revision
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: read-back {rule.id} (chat)"
    params = asyncio.run(mcp_server.mcp.list_tools())
    read_back = next(t for t in params if t.name == "read_back_decision").input_schema["properties"]
    assert ("confirmed" in read_back, "answer" in read_back) == (True, False)


def test_the_tools_say_why_when_the_host_is_down(tmp_path, monkeypatch):
    chat = chat_client.Chat(Path(), tmp_path)
    monkeypatch.setitem(mcp_server._STATE, "chat", chat)  # noqa: SLF001 - the server's one chat
    chat.call = lambda *_a, **_k: (503, {"error": "the host is not running"})
    assert tool("find_decisions") == {"found": False, "error": "the host is not running"}
    assert tool("record_decision", title="x", statement="x")["error"] == "the host is not running"


def test_a_draft_naming_its_predecessor_twice_activates_and_retires_it_once(owner, shared):
    old = make()
    link = Link(type=LinkType.REPLACES, target=old.id)
    draft = make(state=State.DRAFT, statement="Postgres.", links=(link, link))
    seed(shared, old, draft)
    assert act(owner, draft, "activate", reason="It grew.").json()["saved"] is True
    assert (now(shared, old.id).state, now(shared, draft.id).state) == (State.REPLACED, State.IN_FORCE)


def test_the_owner_activating_a_draft_on_the_page_confirms_it_as_his_decision(owner, shared):
    draft = make(state=State.DRAFT, inherited=True)
    seed(shared, draft)

    assert act(owner, draft, "activate").json()["saved"] is True

    active = now(shared, draft.id)
    assert (active.state, active.origin, active.read_back, active.inherited) == (
        State.IN_FORCE, Origin.DECIDED, today(), False)  # fmt: skip
    assert git(shared.root, "log", "-1", "--format=%B") == f"decisions: activate {draft.id}"


def test_history_shows_only_the_action_of_each_commit_never_the_rest_of_its_subject(owner, shared):
    rule = make()
    seed(shared, rule)
    for n, subject in enumerate((f'decisions: withdraw {rule.id}: "Ada said drop it"', "decisions: read back x (owner)",
                                 'decisions: a quote "keep it"', 'notes "his words"')):  # fmt: skip
        held = now(shared, rule.id)
        write(held.model_copy(update={"rationale": f"Take {n}."}), shared.root / PROJECT, held.revision)
        git(shared.root, "commit", "-qam", subject)

    got = owner.get(f"/api/next/decisions/{rule.id}")

    assert [h["action"] for h in got.json()["history"]] == ["changed", "changed", "read-back", "withdraw", "changed"]
    assert not [w for w in ("Ada said", "keep it", "his words") if w in got.text]
