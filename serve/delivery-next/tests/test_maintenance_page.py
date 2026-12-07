"""The Maintenance page rendered by lit-html in a real browser (TD-264)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from owlbear_delivery_next.change_contracts.models import Brief, Change
from owlbear_delivery_next.local_system import data_place, local_home
from owlbear_delivery_next.machine_host import curation
from owlbear_delivery_next.project_host import api, pack_routes
from owlbear_delivery_next.state_store import registry
from owlbear_delivery_next.state_store.store import Lock, Store

from .test_machine_pages import browsing, clone

if TYPE_CHECKING:
    from pathlib import Path

AUTH = {"authorization": "Bearer t"}


@pytest.mark.browser
def test_the_maintenance_page_lists_each_action_and_says_when_delivery_stops(tmp_path: Path, pds, monkeypatch) -> None:
    work = clone(tmp_path / "work")
    entry = registry.register(work)
    store = Store.open(work)
    with browsing(monkeypatch, pds) as (page, base):
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base}/maintenance?project={entry.id}#token=t")
        actions = page.locator("#actions > li")
        expect(actions).to_have_count(6)
        expect(actions.filter(has_text="Code audit")).to_have_count(1)
        expect(page.get_by_role("link", name="Open Memory curation in Memory")).to_have_attribute(
            "href", f"/memory?project={entry.id}"
        )
        expect(actions.nth(1)).to_contain_text("No run record kept.")
        expect(page.locator("#use-none")).to_have_text("No step has run in this project yet.")
        store.write(Lock("a"), Change(slug="a", brief=Brief(version=1)))
        ran = [{"agent": "explore", "credits": 1.25, "credits_known": True}]
        store.log(Lock("a"), "a", {"event": "step", "session": "s1", "kind": "build", "subagents": ran})
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#use p-table-cell")).to_have_text(["builder", "1", "1", "1", "1.25", "explore 1"])
        expect(page.locator("#error")).to_be_hidden()
        assert page.evaluate("location.hash") == ""  # the token left the address bar
        held = []  # what Delivery takes but never answers: up, yet busy

        def hold(route) -> None:
            held.append(route)

        page.route("**/api/next/maintenance/subagents", hold)
        page.route("**/api/next/project", lambda r: r.abort("connectionrefused"))
        caught = page.evaluate("""async () => {
          const ui = await import("/assets/ui.mjs"), caught = [];
          for (const [path, method] of [["/maintenance/subagents", "GET"], ["/maintenance/subagents", "POST"],
            ["/project", "GET"]]) {
            await ui.call(path, { method, timeout: 200 }).catch((e) => caught.push({ slow: e instanceof ui.Slow,
              down: e instanceof ui.HostDown, sent: e.sent ?? null, said: e.message }));
          }
          return caught;
        }""")
        unsure = "Delivery did not answer within 0.2 s, so this may have been done or not. It was not sent again;"
        assert caught == [
            {"slow": True, "down": False, "sent": False,
             "said": "Delivery is slow to answer: no reply within 0.2 s. Try again in a moment."},
            {"slow": True, "down": False, "sent": True,
             "said": f"{unsure} reload the page to see which before you try again."},
            {"slow": False, "down": True, "sent": None,
             "said": "Delivery is not running. Start it, then reload this page."},
        ]  # fmt: skip
        assert [r.request.method for r in held].count("POST") == 1  # a timed-out write is never sent again
        page.route("**/api/next/**", lambda r: r.abort())
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#error")).to_have_text("Delivery is not running. Start it, then reload this page.")
        expect(actions).to_have_count(6)  # what it showed stays


@pytest.mark.browser
def test_memory_curation_says_whether_its_last_run_was_the_curator_or_the_owner(
    tmp_path: Path, pds, monkeypatch, shared_repo
) -> None:
    """N1 (D-01M63CF1XKCCF6TP60734BTMWD): it said "Never run." after a curation run, and never said who ran it."""
    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    work = clone(tmp_path / "shop", origin="https://github.com/acme/shop.git")
    entry = registry.register(work)
    ran = datetime.now(UTC) - timedelta(hours=1)
    run = curation.FolderRun(state="done", started_at=ran - timedelta(minutes=1), ended_at=ran)
    (local_home.root() / curation.STATE).write_text(curation.Runs(folders={"shop": run}).model_dump_json())
    with browsing(monkeypatch, pds) as (page, base):
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{base}/maintenance?project={entry.id}#token=t")
        memory = page.locator("#actions > li", has_text="Memory curation")
        expect(memory).to_contain_text("Last run (memory curator): done, ")
        expect(memory).not_to_contain_text("Never run.")
        action = {"by": "owner", "state": "done", "action": "approve Run ruff first", "ended_at": ran.isoformat()}

        def owned(route) -> None:
            body = route.fetch().json()
            route.fulfill(json=[a | {"last": action} if a["name"] == "Memory curation" else a for a in body])

        page.route("**/api/next/maintenance", owned)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(memory).to_contain_text("Last run (your memory action): approve Run ruff first, ")
        expect(memory).not_to_contain_text("memory curator")


@pytest.mark.browser
def test_unreadable_curation_runs_show_whole_on_memory_curation(
    tmp_path: Path, pds, monkeypatch, whole_error, shared_repo
) -> None:
    """#971: why memory curation's runs are not counted shows whole under its last run."""
    monkeypatch.setenv(data_place.VIEW, str(shared_repo[0]))
    work = clone(tmp_path / "shop", origin="https://github.com/acme/shop.git")
    entry = registry.register(work)
    run = curation.FolderRun(state="done", started_at=datetime.now(UTC), ended_at=datetime.now(UTC))
    (local_home.root() / curation.STATE).write_text(curation.Runs(folders={"shop": run}).model_dump_json())
    error = ValueError(whole_error)
    error.add_note("a note added on the way up")

    def unreadable(_text: str):
        raise error

    with browsing(monkeypatch, pds) as (page, base):
        page.set_viewport_size({"width": 1280, "height": 720})
        monkeypatch.setattr(pack_routes.curation_runs.Runs, "model_validate_json", unreadable)
        page.goto(f"{base}/maintenance?project={entry.id}#token=t")
        reason = page.locator("#actions > li", has_text="Memory curation").locator("p-text[size='xs']")
        expect(reason).to_have_count(1)
        assert reason.text_content() == (
            "memory curation's runs could not be read, so they are not counted: "
            f"ValueError: {whole_error}\na note added on the way up"
        )


def test_the_maintenance_actions_keep_their_record_and_link_contract(tmp_path):
    store = Store(tmp_path)
    c = TestClient(api.create_app(store, "t", None), base_url="http://127.0.0.1", headers=AUTH)
    page = c.get("/maintenance")
    assert page.status_code == 200
    assert "<h1>Maintenance</h1>" in page.text
    assert '<div id="page"></div>' in page.text  # lit-html renders the actions from the API (TD-264)
    assert 'from "/assets/lit-html/3.3.3/lit-html.js"' in page.text
    got = {a["name"]: a for a in c.get("/api/next/maintenance").json()}
    assert list(got) == [
        "Memory curation",
        "Engine update",
        "Doc audit",
        "Code audit",
        "Suppression review",
        "Backlog triage",
    ]
    assert (got["Memory curation"]["href"], got["Memory curation"]["last"]) == ("/memory", None)
    assert (got["Engine update"]["built"], got["Engine update"]["href"], got["Engine update"]["where"]) == (
        True,
        "/updates/owlbear",
        "Updates",
    )
    assert (got["Backlog triage"]["href"], got["Backlog triage"]["recorded"]) == ("/backlog", False)


def test_maintenance_sums_each_role_s_subagents_once_per_step(tmp_path):
    store = Store(tmp_path)
    c = TestClient(api.create_app(store, "t", None), base_url="http://127.0.0.1", headers=AUTH)
    assert c.get("/api/next/maintenance/subagents").json() == []
    for slug in ("a", "b"):
        store.write(Lock(slug), Change(slug=slug, brief=Brief(version=1)))
    explore = {"agent": "explore", "credits": 1.5, "credits_known": True}
    unknown = {"agent": "code-review", "credits": 0.0, "credits_known": False}
    odd = [explore, unknown, None, {"agent": "research", "credits": "1"}]  # a None and text credits
    for slug, event in [
        ("a", {"event": "step", "session": "s1", "kind": "plan", "subagents": [explore]}),
        ("a", {"event": "step", "session": "s2", "kind": "brief-challenge", "exit": "held", "subagents": [explore]}),
        ("a", {"event": "step", "session": "s2", "kind": "brief-challenge"}),  # decided: logged again without them
        ("b", {"event": "step", "session": "s3", "kind": "plan", "subagents": "odd"}),  # never a list: none
        ("b", {"event": "step", "session": "s4", "kind": "plan-challenge", "subagents": odd}),
        ("b", {"event": "subagent", "agent": "explore"}),  # its own event; the step carries the record
        ("b", {"event": "step", "kind": "merge"}),  # no agent's step
        ("b", {"event": "step", "session": "s5", "kind": "plan-review"}),  # a kind since renamed
    ]:
        store.log(Lock(slug), slug, event)
    got = {u["role"]: u for u in c.get("/api/next/maintenance/subagents").json()}
    assert set(got) == {"planner", "challenger"}
    assert got["planner"] == {"role": "planner", "steps": 2, "with": 1, "runs": 1, "credits": 1.5, "unknown": 0,
                              "agents": {"explore": 1}}  # fmt: skip
    assert got["challenger"] == {"role": "challenger", "steps": 2, "with": 2, "runs": 4, "credits": 3.0,
                                 "unknown": 2, "agents": {"explore": 2, "code-review": 1, "research": 1}}  # fmt: skip
