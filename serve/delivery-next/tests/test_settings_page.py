"""The Settings page rendered by lit-html in a real browser (TD-264): drafts per layer, models and conflicts."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import pytest
from playwright.sync_api import expect

from owlbear_delivery_next.local_system import data_place, data_repo, leases, local_home
from owlbear_delivery_next.machine_host import versions
from owlbear_delivery_next.runtimes import model_choices
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import CONFIG_FORMAT
from owlbear_delivery_next.state_store import machine_settings, registry
from owlbear_delivery_next.state_store.store import Store, read_layer

from .test_config_api import offered_model, prices
from .test_config_pending_supersede import refuse_config_once
from .test_machine_pages import browsing, clone, errors, until

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Page

SESSIONS = "Agent sessions at once in one project"  # the row's name; its key is `sessions`
TOKEN = {"authorization": "Bearer t"}


def hold_first(page, url, method="GET", *, fetch=True):
    held = []

    def intercept(route):
        if held or route.request.method != method:
            route.fallback()
        else:
            held.append((route, route.fetch() if fetch else None))

    page.route(url, intercept)
    return held


def settings_sources(monkeypatch) -> None:
    """Local model listing for the Settings host."""
    monkeypatch.setattr(
        model_choices,
        "_read",
        lambda: [
            offered_model(
                "claude-opus-5.5", ["low", "medium", "high"], tiers=prices(200_000, 3, 15, prices(1_000_000, 6, 30))
            ),
            offered_model(
                "gpt-6.3-astra",
                ["low", "medium", "high", "xhigh"],
                tiers=prices(200_000, 3, 15, prices(1_000_000, 6, 30)),
            ),
            offered_model("gpt-6.1-sol", ["low", "medium", "high", "xhigh"]),
            offered_model("tiny", None),
        ],
    )


@pytest.fixture
def local_store(tmp_path: Path, monkeypatch) -> Store:
    settings_sources(monkeypatch)
    repo = clone(tmp_path / "this-project")
    registry.register(repo)
    return Store.open(repo)


@pytest.fixture
def store(tmp_path: Path, shared_repo, monkeypatch) -> Store:
    monkeypatch.setenv(data_repo.VIEW, str(shared_repo[0]))
    settings_sources(monkeypatch)
    repo = clone(tmp_path / "this-project", origin="https://github.com/acme/this-project.git")
    registry.register(repo)
    return Store.open(repo)


@contextlib.contextmanager
def settings_page(
    store: Store, pds: Any, *, wait_models: bool = True, before_goto: Callable[[Any], None] | None = None
) -> Iterator[Any]:
    """Use the machine pages' native host, registered clone and real Stores."""
    with pytest.MonkeyPatch.context() as mp, browsing(mp, pds) as (page, base):
        if before_goto:
            before_goto(page)
        page.goto(f"{base}/config?project={store.root.name}#token=t")
        if wait_models:
            opened(page, pds)
        else:
            pds.group(page, "agents")
            page.locator("#agents-rows").wait_for()
        yield page


def opened(page, pds, group: str = "agents") -> None:
    """Settings once this machine's models are read, showing *group*."""
    pds.group(page, "agents")
    page.locator("#models-note").get_by_text("as this machine's Copilot offers them").wait_for()
    if group != "agents":
        pds.group(page, group)


def the_global_layer_kept_its_edit_and_takes_one_more(page, pds) -> None:
    """Global's draft stays through a project save; the curator's threshold is Global's alone (TD-400)."""
    pds.pick(page, "Layer", "global")
    pds.group(page, "agents")
    expect(page.get_by_label("Minutes per session, builder")).to_have_value("60")
    pds.group(page, "checks")
    expect(page.locator("#pr")).to_contain_text("recommended (on)")
    pds.group(page, "memory")  # the curation threshold moved here from Guardrails
    threshold = page.get_by_label("Curator's confidence threshold in percent (50 to 100)")
    expect(threshold).to_have_attribute("placeholder", "recommended (95)")
    threshold.fill("90")
    expect(page.locator("#pending")).to_contain_text("Curator's confidence threshold (%): no override → 90")
    pds.pick(page, "Layer", "project")
    held = page.locator("#set-curator_threshold")  # #809: one value everywhere, shown read-only as saved
    expect(held).to_contain_text("Edit on Global")
    expect(threshold).to_be_disabled()
    expect(threshold).to_have_value("95")


@pytest.mark.browser
def test_a_model_choice_brings_its_efforts_and_an_effort_it_lacks_blocks_the_save(store, pds) -> None:
    with settings_page(store, pds) as page:
        rows = page.locator("#agents-rows")  # TD-286: each worker role's minutes
        expect(rows.locator("#set-agents-builder-minutes")).to_be_visible()
        expect(rows.locator("#set-agents-shaper-minutes")).to_be_visible()  # its amendment sessions' (TD-185)
        minutes = rows.get_by_label("Minutes per session, builder")
        expect(minutes).to_have_attribute("placeholder", "inherit (40)")
        pds.pick(page, "Model for builder", "tiny")
        expect(page.locator("#agents-rows")).to_contain_text("tiny takes no effort setting")
        pds.pick(page, "Model for reviewer", "claude-opus-5.5")
        said = "claude-opus-5.5 does not offer effort xhigh (inherited); choose one it offers"
        message = pds.select(page, "Effort for reviewer").get_by_text(said, exact=True)
        expect(message).to_be_visible()
        page.get_by_role("button", name="Save project settings").click()
        expect(page.locator("#error")).to_contain_text("Not saved: claude-opus-5.5 does not offer effort xhigh")
        pds.pick(page, "Effort for reviewer", "high")
        expect(message).to_have_count(0)
        minutes.fill("60")
        page.get_by_role("button", name="Save project settings").click()
        expect(pds.modal(page)).to_contain_text("These apply to this-project only")  # TD-396
        pds.answer(page, "Save project settings")
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
    agents = store.read_config().agents
    assert (agents["builder"].model, agents["reviewer"].model, agents["reviewer"].effort) == (
        "tiny", "claude-opus-5.5", "high"
    )  # fmt: skip
    assert agents["builder"].minutes == 60
    assert store.settings().agents["builder"].minutes == 60


@pytest.mark.browser
def test_each_layer_keeps_its_own_drafts_and_a_save_sends_only_the_shown_layer(store, pds) -> None:
    with settings_page(store, pds) as page:
        options = pds.select(page, "Layer").locator("p-select-option")
        expect(options.filter(has_text="synced to shared repository")).to_have_count(2)
        expect(page.locator("#storage-note")).to_contain_text("Save commits and pushes")
        expect(options.filter(has_text="This machine")).to_have_count(0)
        rounds = page.get_by_label("Rounds at most, builder")
        rounds.fill("4")
        pds.pick(page, "Layer", "global")
        expect(page.locator("#pending")).to_have_text("No unsaved edits. This project: 1 more unsaved.")
        expect(page.locator("#save")).to_have_attribute("variant", "secondary")  # nothing of this layer to save
        expect(rounds).to_have_value("")
        page.get_by_label("Minutes per session, builder").fill("60")
        pds.pick(page, "Layer", "project")
        expect(rounds).to_have_value("4")
        expect(page.locator("#pending")).to_have_text(
            "Unsaved: Task reviews (builder) · Rounds at most: no override → 4. Global: 1 more unsaved."
        )
        expect(page.locator("#save")).to_have_attribute("variant", "primary")
        pds.group(page, "checks")
        pds.pick(page, "When the design judge fails a change", "back")
        pds.group(page, "agents")  # the draft stays while another group shows
        expect(rounds).to_have_value("4")
        pds.group(page, "checks")
        merge_preferences_are_edited(page, pds)
        labels = page.get_by_label("Labels, comma-separated; none for no labels")
        labels.fill("inherit")  # a label may be named so: typing it never means "inherit"
        expect(labels).to_have_value("inherit")
        pds.pick(page, "The line Opened by OwlBear Delivery", "off")
        pds.group(page, "agents")
        at_once = page.get_by_label("Agent sessions at once in one project")  # TD-336
        expect(at_once).to_have_attribute("placeholder", "inherit (2)")
        at_once.fill("3")
        page.get_by_role("button", name="Save project settings").click()
        pds.answer(page, "Save project settings")
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        saved_merge_method_is_cleared_without_losing_preferences(page, pds, store)
        the_global_layer_kept_its_edit_and_takes_one_more(page, pds)
    project = store.read_config()
    assert (project.agents["builder"].max_rounds, project.design_failures, project.agents["builder"].minutes) == (
        4, "back", None
    )  # fmt: skip
    assert (project.pr_labels, project.pr_marker, project.sessions) == (["inherit"], False, 3)
    assert project.final_review.max_rounds == 5
    assert project.prefs.model_dump(mode="json") == {
        "merge_method": None,
        "delete_remote_branch": False,
        "ci_poll_seconds": 45,
        "ci_start_window_seconds": 320,
        "ask_before_merge": True,
    }
    assert not store.global_path.exists()


def saved_merge_method_is_cleared_without_losing_preferences(page, pds, store) -> None:
    assert store.read_config().prefs.merge_method == "squash"
    pds.group(page, "checks")
    pds.pick(page, "Merge method", "inherit")
    _saved(page, pds, "Save project settings", "this-project's")


def merge_preferences_are_edited(page, pds) -> None:
    pds.pick(page, "Merge method", "squash")
    pds.pick(page, "Delete the remote branch after merging", "off")
    pds.pick(page, "Ask before merging", "on")
    page.get_by_label("CI poll interval (seconds)").fill("45")
    page.get_by_label("CI start window (seconds)").fill("320")
    pds.group(page, "agents")
    page.get_by_label("Rounds at most, final review").fill("5")
    expect(page.locator("#pending")).to_contain_text("Final review · Rounds at most: no override → 5")
    expect(page.locator("#pending")).to_contain_text("CI poll interval (seconds): no override → 45")
    pds.group(page, "checks")


@pytest.mark.browser
def test_a_save_refused_by_a_newer_save_keeps_the_edits_and_the_next_save_lands(store, pds) -> None:
    with settings_page(store, pds) as page:
        endpoint = f"{page.url.split('/config?', 1)[0]}/p/{store.root.name}/api/next/config"

        def intervene(route) -> None:
            assert route.request.method == "PUT"
            response = page.request.get(endpoint, headers=TOKEN)
            assert response.status == 200
            got = response.json()
            assert route.request.post_data_json["rev"] == got["project_rev"]
            newer = got["project"] | {"widths": [1600]}
            changed = page.request.put(
                f"{endpoint}/project", headers=TOKEN, data={"rev": got["project_rev"], "layer": newer}
            )
            assert changed.status == 200
            assert changed.json()["project_rev"] != got["project_rev"]
            route.continue_()

        page.route("**/api/next/config/project", intervene, times=1)
        pds.group(page, "agents")
        page.get_by_label("Minutes per session, reviewer").fill("25")
        page.get_by_label("Minutes per session, builder").fill("35")
        page.get_by_label("Rounds at most, builder").fill("4")
        pds.group(page, "guardrails")
        pds.pick(page, INSTRUCTIONS, "on")
        pds.group(page, "checks")  # D-01M63C92B83D61XFXTRXG8JAVB: edits in several groups, each group's counted
        pds.pick(page, "Merge method", "squash")
        unsaved = page.locator("#groups p-tag")
        expect(unsaved).to_have_text(["3 unsaved", "1 unsaved", "1 unsaved"])
        expect(page.locator("#groups a[href='#agents'] p-tag")).to_have_text("3 unsaved")
        save = page.get_by_role("region", name="Save settings").get_by_role("button", name="Save project settings")
        save.click()
        with page.expect_response("**/api/next/config/project") as refused:
            pds.answer(page, "Save project settings")
        assert refused.value.status == 409
        expect(page.locator("#error")).to_contain_text("kept your unsaved edits; check them and save again.")
        expect(unsaved).to_have_text(["3 unsaved", "1 unsaved", "1 unsaved"])
        expect(pds.select(page, "Merge method")).to_have_js_property("value", "squash")
        pds.group(page, "agents")
        expect(page.get_by_label("Minutes per session, reviewer")).to_have_value("25")
        save.click()  # the answered confirmation may still be fading out with its own button of this name
        with page.expect_response("**/api/next/config/project") as accepted:
            pds.answer(page, "Save project settings")
        assert accepted.value.status == 200
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        expect(unsaved).to_have_count(0)
    saved = json.loads(store.config_path.read_text())
    minutes = (saved["agents"]["reviewer"]["minutes"], saved["agents"]["builder"]["minutes"])
    assert (saved["widths"], *minutes) == ([1600], 25, 35)
    assert (saved["agents"]["builder"]["max_rounds"], saved["prefs"]["merge_method"]) == (4, "squash")  # one save
    assert saved["load_user_instructions"] is True


def hold_linked_judge_control(page):
    page.add_init_script("""window.focusReady = (into) => {
        if (!window.heldFocus && into.closest("#set-agents-quality-judge")) {
            window.heldFocus = into;
            return new Promise(() => {});
        }
        return into.componentOnReady?.();
    };""")

    def held(route):
        response = route.fetch()
        body = response.text()
        assert body.count("into.componentOnReady?.()") == 1
        route.fulfill(response=response, body=body.replace("into.componentOnReady?.()", "window.focusReady(into)"))

    page.route("**/assets/page/config/state.mjs", held)


def linked_judge_survives_model_arrival(page):
    page.evaluate("""async () => {
        const m = await import("/assets/page/config/state.mjs");
        window.offeredBeforeFocus = m.state.offered;
        m.state.offered = null;
        m.show();
    }""")
    page.goto(page.url.split("#")[0] + "#set-agents-quality-judge")
    page.wait_for_function("window.heldFocus")
    page.evaluate("""async () => {
        const m = await import("/assets/page/config/state.mjs");
        m.page.arrived = {offered: window.offeredBeforeFocus, note: m.state.modelsNote};
        m.showIdle();
    }""")
    assert page.evaluate("window.heldFocus.isConnected") is False
    expect(page.locator("#set-agents-quality-judge :focus")).not_to_have_count(0)


@pytest.mark.browser
def test_no_way_leads_from_settings_to_metrics_whatever_back_the_address_names(local_store, pds) -> None:
    """Metrics is parked: Agents and runs links no agent to it, and an old address's way back to it is not offered."""
    old = quote("/metrics?from=2026-11-01&to=2026-12-01&in=&agent=builder#compaction", safe="")
    with pytest.MonkeyPatch.context() as mp, browsing(mp, pds) as (page, base):
        for back in ("", "&back=/metrics", f"&back={old}"):
            page.goto(f"{base}/config?project={local_store.root.name}{back}#token=t")
            opened(page, pds)
            expect(page.locator("#set-agents-builder")).to_be_visible()
            expect(page.locator('a[href^="/metrics"]')).to_have_count(0)
            expect(page.get_by_text("Compaction on Metrics")).to_have_count(0)


@pytest.mark.browser
def test_an_address_opens_its_group_and_focuses_a_linked_row(local_store, pds) -> None:
    """Direct addresses reveal groups and rows; Back and Forward retain group navigation."""
    with settings_page(local_store, pds, before_goto=hold_linked_judge_control) as page:
        linked_judge_survives_model_arrival(page)
        url = page.url.split("#")[0]
        pds.group(page, "overview")
        expect(page.locator("#set-sessions")).to_have_count(0)
        # Slow frames keep the linked control's focus recovery pending while the owner moves away.
        page.evaluate("""() => {
            window.settingsFrame = window.requestAnimationFrame;
            window.requestAnimationFrame = (f) => setTimeout(() => f(performance.now()), 100);
        }""")
        page.goto(f"{url}#set-sessions")
        expect(page).to_have_url(f"{url}#agents")
        at_once = page.get_by_label("Agent sessions at once in one project")
        expect(at_once).to_be_focused()
        named = page.locator("#set-sessions p-text[color='primary']")
        expect(named).to_have_text("Agent sessions at once in one project")
        page.keyboard.press("Tab")
        page.wait_for_timeout(1500)  # past every frame the page could still put the focus back in
        expect(at_once).not_to_be_focused()
        page.evaluate("() => { window.requestAnimationFrame = window.settingsFrame; }")
        page.go_back()
        expect(page).to_have_url(f"{url}#overview")
        expect(page.locator("#groups a[href='#overview']")).to_have_attribute("aria-current", "page")
        expect(at_once).to_have_count(0)
        page.go_forward()
        expect(page).to_have_url(f"{url}#agents")
        expect(page.locator("#agents-title")).to_be_focused()  # a switch not made in the groups' list: its heading
        for old, group, focused in (
            ("set-prefs-merge_method", "checks", pds.select(page, "Merge method").get_by_role("combobox")),
            ("folder-title", "project", page.locator("#folder-title")),
            ("machine-title", "this-machine", page.locator("#machine-title")),
            ("user-config-title", "guardrails", page.locator("#user-config-title")),
            ("curation-title", "memory", page.locator("#curation-title")),  # moved from Guardrails
            ("set-curator_threshold", "memory", page.locator("#set-curator_threshold")),  # read-only here: the row
            ("rounds-title", "agents", page.locator("#rounds-title")),
            ("set-limits-builder", "agents", page.get_by_label("Minutes per session, builder")),  # rows that were
            (
                "set-subagents-builder",
                "agents",
                pds.select(page, "Built-in subagents, builder").get_by_role("combobox"),
            ),
            ("limits-title", "agents", page.locator("#agents-title")),  # sections that were
            ("subagents-title", "agents", page.locator("#agents-title")),
        ):
            page.goto(f"{url}#{old}")
            expect(page).to_have_url(f"{url}#{group}")
            expect(page.locator(f"#groups a[href='#{group}']")).to_have_attribute("aria-current", "page")
            expect(focused).to_be_focused()
        page.goto(f"{url}#machine-title")
        expect(page.locator("#machine-title")).to_be_focused()  # the focus is elsewhere
        page.goto(f"{url}#runs")  # the group that was: its address opens Agents and runs
        expect(page).to_have_url(f"{url}#agents")
        expect(page.locator("#groups a[href='#agents']")).to_have_attribute("aria-current", "page")
        expect(page.locator("#agents-title")).to_be_focused()
        for bad in ("%", "%E0%A4%A"):  # Sol R1-1: an address that doesn't decode opens the overview, loaded or not
            page.goto(f"{url}#agents")
            page.goto(f"{url}#{bad}")
            expect(page).to_have_url(f"{url}#overview")
            expect(page.locator("#groups a[href='#overview']")).to_have_attribute("aria-current", "page")
            page.goto(f"{url}#{bad}")
            page.reload()
            expect(page).to_have_url(f"{url}#overview")
            expect(page.locator("#groups a[href='#overview']")).to_have_attribute("aria-current", "page")


WAIT = "Challenge starts by itself after (minutes), shaper"  # the shaper's wait's cell (#986)


def row_address_reveals_a_row_and_undo_keeps_its_focus(page, pds, rows):
    pds.pick(page, "Show", "set")
    expect(rows).to_have_count(0)
    pds.group(page, "overview")
    page.goto(f"{page.url.split('#')[0]}#set-sessions")
    expect(page.locator("#set-sessions")).to_be_visible()
    expect(pds.select(page, "Show")).to_have_js_property("value", "all")
    sessions, row = page.get_by_label(SESSIONS), page.locator("#set-sessions")
    sessions.fill("3")
    pds.pick(page, "Show", "unsaved")
    expect(row).to_be_visible()
    sessions.press("ArrowRight")  # End scrolls rather than moving the caret on macOS
    sessions.press("Backspace")
    expect(page.locator("#pending")).to_have_text("No unsaved edits.")
    expect(row).to_be_visible()
    expect(sessions).to_be_focused()
    sessions.press_sequentially("5")
    expect(page.locator("#pending")).to_contain_text(f"{SESSIONS}: no override \u2192 5")
    sessions.press("Backspace")
    pds.pick(page, "Show", "all")
    pds.pick(page, "Show", "unsaved")
    expect(row).to_be_hidden()
    pds.pick(page, "Show", "all")
    sessions.fill("2")
    return sessions, row


def a_saved_number_keeps_raw_spelling_as_a_draft(page, pds, sessions, row) -> None:
    pds.pick(page, "Show", "all")
    sessions.fill("02")
    expect(page.locator("#pending")).to_contain_text(f"{SESSIONS}: 2 \u2192 02")
    pds.pick(page, "Show", "unsaved")
    expect(row).to_be_visible()


@pytest.mark.browser
def test_the_filter_shows_saved_overrides_or_drafts_and_a_row_link_shows_every_row(store, pds) -> None:
    """Filters hide empty panels; a row address reveals the target and resets the filter."""
    with settings_page(store, pds) as page:
        rows, none = page.locator("p-table-row[data-setting]:visible"), page.locator("#filter-none")
        panels = page.locator("main section.panel:visible h2")
        expect(panels).to_have_text(["Where you edit", "Agents", "Challenge rounds", "Sessions at once"])
        page.get_by_label(SESSIONS).fill("3")
        pds.pick(page, "Show", "unsaved")
        expect(rows).to_have_count(1)
        expect(page.locator("#set-sessions")).to_be_visible()
        expect(panels).to_have_text(["Where you edit", "Sessions at once"])
        expect(none).to_be_hidden()
        url = page.url.split("#")[0]
        page.goto(f"{url}#project")
        page.go_back()  # not by the groups' list: the focus goes to the Show menu, as the first panel is filtered away
        expect(page).to_have_url(f"{url}#agents")
        expect(pds.select(page, "Show").get_by_role("combobox")).to_be_focused()
        pds.group(page, "guardrails")  # the filter stays across the groups
        expect(rows).to_have_count(0)
        expect(none).to_have_text("No unsaved edits in this group.")
        pds.pick(page, "Show", "all")
        expect(none).to_be_hidden()
        expect(panels).to_have_text(["Where you edit", "Your instructions, skills and memory"])
        pds.group(page, "agents")
        page.get_by_label(SESSIONS).fill("")
        sessions, row = row_address_reveals_a_row_and_undo_keeps_its_focus(page, pds, rows)
        page.get_by_label("Rounds at most, builder").fill("4")
        page.get_by_label(WAIT).fill("20")  # the shaper's row alone has the cell; the others say n/a
        big_enough(page.get_by_label(WAIT))
        expect(page.locator("#set-rounds-planner")).to_contain_text("n/a")
        pds.pick(page, "Show", "unsaved")
        expect(rows).to_have_count(4)  # sessions, and the final review follows the builder's rounds
        assert sorted(rows.evaluate_all("rows => rows.map(r => r.id)")) == [
            "set-rounds-builder",
            "set-rounds-final_review",
            "set-rounds-shaper",
            "set-sessions",
        ]
        pds.group(page, "checks")
        expect(none).to_have_text("No unsaved edits in this group.")
        pds.group(page, "agents")
        page.get_by_role("button", name="Save project settings").click()
        pds.answer(page, "Save project settings")
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        expect(rows).to_have_count(0)  # saved: no longer an edit
        pds.pick(page, "Show", "set")
        expect(rows).to_have_count(3)  # the saved sessions, builder rounds and shaper wait
        assert sorted(rows.evaluate_all("rows => rows.map(r => r.id)")) == [
            "set-rounds-builder",
            "set-rounds-shaper",
            "set-sessions",
        ]
        pds.pick(page, "Layer", "global")
        expect(rows).to_have_count(0)
        expect(none).to_have_text("This layer sets nothing in this group.")
        pds.pick(page, "Layer", "project")
        a_saved_number_keeps_raw_spelling_as_a_draft(page, pds, sessions, row)
    saved = store.read_config()
    assert (saved.sessions, saved.agents["builder"].max_rounds, saved.agents["shaper"].challenge_wait) == (2, 4, 20)


# The most characters on one rendered line of an element's text, counted one character at a time.
LONGEST_LINE = """(el) => {
  const lines = new Map(), range = document.createRange(), walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    for (let i = 0; i < n.length; i++) {
      range.setStart(n, i);
      range.setEnd(n, i + 1);
      const r = range.getClientRects()[0];
      if (r && r.height > 1) lines.set(Math.round(r.top), (lines.get(Math.round(r.top)) ?? 0) + 1);
    }
  }
  return Math.max(...lines.values());
}"""


@pytest.mark.browser
def test_running_text_stops_at_about_75_characters_a_line_and_a_table_keeps_its_width(store, pds) -> None:
    """D-01M66D205WV75ZGAPVVYHCTADY: on a wide window a paragraph wraps at about 75 characters; a table does not."""
    with settings_page(store, pds) as page:
        scope = page.get_by_role("region", name="Where you edit")
        scope.get_by_text("How the layers combine").click()
        text = scope.locator("p-text", has_text="A blank project value")
        expect(text).to_be_visible()
        table = page.locator("p-table").first
        for width in (1280, 2400):
            page.set_viewport_size({"width": width, "height": 900})
            assert 65 <= text.evaluate(LONGEST_LINE) <= 80, width
            assert table.bounding_box()["width"] > 2 * text.bounding_box()["width"], width
        page.set_viewport_size({"width": 390, "height": 800})
        pds.pick(page, "Layer", "global")
        for field in ("planner", "builder", "reviewer", "challenger", "preparer", "shaper", "quality-judge"):
            page.get_by_label(f"Minutes per session, {field}").fill("99")
        expect(page.locator("#pending")).to_contain_text("quality judge")
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        assert page.locator(".bar").evaluate("e => e.getBoundingClientRect().height") < 400
        pending = page.locator("#pending")
        pending.focus()
        pending.press("End")
        page.wait_for_function("document.querySelector('#pending').scrollTop > 0")


# Set one task after the page read the offered models' body: its own handling of them, a chain of microtasks, has run.
MODELS_HANDLED = """
const json = Response.prototype.json;
Response.prototype.json = function () {
  const read = json.call(this);
  if (this.url.endsWith("/config/models")) read.then(() => setTimeout(() => { window.modelsHandled = true; }));
  return read;
};
"""


@pytest.mark.browser
def test_models_arriving_while_a_model_name_is_typed_wait_until_the_field_is_left(store, monkeypatch, pds) -> None:
    """Sol, TD-264: the offered models replace the typed field only once the owner leaves it."""
    _layered(store, monkeypatch, GLOBAL, {})
    with browsing(monkeypatch, pds) as (page, base):
        page.add_init_script(MODELS_HANDLED)
        held = hold_first(page, "**/config/models")
        page.goto(f"{base}/config?project={registry.load().projects[0].id}#token=t")
        pds.group(page, "agents")
        planner = page.locator('p-input-text[label="Model for planner"]').get_by_label("Model for planner")
        pds.pick(page, "Layer", "global")
        expect(planner).to_have_attribute("placeholder", "recommended (claude-opus-5.5)")
        expect(_option(page, pds, "Context for planner")).to_have_text("recommended (default)")
        pds.pick(page, "Layer", "project")
        expect(planner).to_have_attribute("placeholder", "inherit (claude-opus-5.5)")
        expect(_option(page, pds, "Context for builder")).to_have_text("inherit (long)")
        typed = page.locator('p-input-text[label="Model for builder"]').get_by_label("Model for builder")
        typed.click()
        typed.press_sequentially("my-model")
        expect(page.locator("#models-note")).to_contain_text("Reading the models")
        until(page, lambda: held)
        held[0][0].fulfill(response=held[0][1])
        page.wait_for_function("window.modelsHandled === true")
        typed.press_sequentially("-2")
        expect(typed).to_be_focused()
        expect(typed).to_have_value("my-model-2")
        pds.select(page, "Layer").get_by_role("combobox").focus()
        expect(page.locator("#models-note")).to_contain_text("as this machine's Copilot offers them")
        chosen = pds.select(page, "Model for builder")
        expect(chosen).to_have_js_property("value", "my-model-2")
        said = "my-model-2 (not offered here)"
        expect(chosen.get_by_role("option", name=said, selected=True, include_hidden=True)).to_have_count(1)
        pds.pick(page, "Model for builder", "claude-opus-5.5")
        expect(chosen.get_by_role("combobox")).to_be_focused()


@pytest.mark.browser
@pytest.mark.usefixtures("store")
def test_models_arriving_during_a_save_apply_once_it_ends(monkeypatch, pds) -> None:
    """Sol, TD-264: a save under way when the models arrive leaves them for its end, never for good."""
    with browsing(monkeypatch, pds) as (page, base):
        page.add_init_script(MODELS_HANDLED)
        models = hold_first(page, "**/config/models")
        page.goto(f"{base}/config?project={registry.load().projects[0].id}#token=t")
        pds.group(page, "agents")
        page.get_by_label("Minutes per session, builder").fill("50")
        save = hold_first(page, "**/config/project", "PUT", fetch=False)
        page.get_by_role("button", name="Save project settings").click()
        pds.answer(page, "Save project settings")
        until(page, lambda: save and models)
        expect(page.locator("#status")).to_have_text("Saving…")
        models[0][0].fulfill(response=models[0][1])
        page.wait_for_function("window.modelsHandled === true")
        save[0][0].continue_()
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        expect(page.locator("#models-note")).to_contain_text("as this machine's Copilot offers them")
        expect(pds.select(page, "Model for builder")).to_be_visible()


@pytest.mark.browser
def test_recommended_values_show_without_drafts_and_only_explicit_edits_are_saved(store, pds, monkeypatch) -> None:
    monkeypatch.setattr(config, "BASE", None)
    with settings_page(store, pds) as page:
        errors: list[str] = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        pds.group(page, "overview")
        expect(page.get_by_role("button", name="Use recommended")).to_have_count(0)
        pds.group(page, "agents")
        at_once = page.get_by_label("Agent sessions at once in one project")
        expect(at_once).to_have_attribute("placeholder", "inherit (2)")
        expect(page.locator("#set-sessions")).to_contain_text("in use: 2 (recommended)")
        expect(page.locator("#pending")).not_to_contain_text("Unsaved:")
        at_once.fill("3")
        page.locator('#set-agents-builder p-segmented-control-item[value="long"]').click()
        pds.pick(page, "Model for builder", "tiny")
        expect(page.locator("#agents-rows")).to_contain_text("tiny has no long context")
        page.locator("#agents-rows").get_by_role("button", name="Use the default tier").click()
        pds.pick(page, "Effort for builder", "medium")
        pds.pick(page, "Model for reviewer", "claude-opus-5.5")
        pds.pick(page, "Effort for reviewer", "high")
        page.get_by_role("button", name="Save project settings").click()
        pds.answer(page, "Save project settings")
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        expect(page.locator("#set-sessions p-text[color='error']")).to_have_count(0)
        assert errors == []
    assert store.read_config().sessions == 3
    builder = store.read_config().agents["builder"]
    assert (builder.model, builder.effort, builder.context) == ("tiny", "medium", "default")
    assert set(store.read_config().agents) == {"builder", "reviewer"}


def _layered(store: Store, monkeypatch, glob: dict, project: dict) -> None:
    """Supply saved overrides on each layer without the test base."""
    monkeypatch.setattr(config, "BASE", None)
    monkeypatch.setattr(machine_settings, "BASE", None)
    for path, model, values in ((store.global_path, config.GlobalLayer, glob),
                                (store.config_path, config.Layer, project)):  # fmt: skip
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(model.model_validate(values).model_dump_json())


GLOBAL = {
    "sessions": 2,
    "pr_marker": True,
    "agents": {"builder": {"model": "claude-opus-5.5", "effort": "high", "context": "long", "minutes": 40}},
}


@pytest.mark.browser
def test_global_saves_only_explicit_drafts_and_keeps_saved_values_and_other_layers(store, pds, monkeypatch) -> None:
    saved = {
        "sessions": 3, "pr_marker": False, "pr_labels": [], "load_user_memory": False,
        "agents": {"builder": {"minutes": 55}},
    }  # fmt: skip
    _layered(store, monkeypatch, saved, {"sessions": 6})
    paths = {"project": store.config_path, "global": store.global_path}
    before = {name: path.read_bytes() for name, path in paths.items()}
    with settings_page(store, pds) as page:
        pds.pick(page, "Layer", "global")
        page.get_by_label("Minutes per session, builder").fill("66")
        page.get_by_label("Agent sessions at once in one project").fill("")  # deliberate unsaved clear
        expect(page.get_by_label("Agent sessions at once in one project")).to_have_value("")
        expect(page.get_by_label("Minutes per session, builder")).to_have_value("66")
        expect(page.get_by_label("Minutes per session, quality-judge")).to_have_attribute(
            "placeholder", "recommended (15)"
        )
        pending = page.locator("#pending").inner_text()
        assert {name: path.read_bytes() for name, path in paths.items()} == before
        pds.group(page, "guardrails")
        expect(pds.select(page, MEMORY)).to_have_js_property("value", "off")
        pds.group(page, "checks")
        expect(page.get_by_label(LABELS)).to_have_value("none")
        expect(pds.select(page, "The line Opened by OwlBear Delivery")).to_have_js_property("value", "off")
        pds.group(page, "memory")
        expect(page.get_by_label(MEMORY_LABELS["outstanding_boost"])).to_have_attribute(
            "placeholder", "recommended (0.1)"
        )
        pds.pick(page, "Layer", "project")
        expect(page.get_by_label(MEMORY_LABELS["outstanding_boost"])).to_have_value("0.1")
        pds.pick(page, "Layer", "global")
        expect(page.locator("#pending")).to_have_text(pending)
        page.locator("#save").click()
        pds.answer(page, "Keep editing")
        assert {name: path.read_bytes() for name, path in paths.items()} == before
        pds.group(page, "agents")
        expect(page.get_by_label("Minutes per session, quality-judge")).to_have_value("")
        assert {name: path.read_bytes() for name, path in paths.items()} == before
        _saved(page, pds, "Save Global settings", "Global")
    written = json.loads(paths["global"].read_text())
    assert written["memory"] is None
    assert written["agents"]["builder"]["minutes"] == 66
    assert "quality-judge" not in written["agents"]
    assert (written["sessions"], written["load_user_memory"]) == (None, False)
    assert (written["pr_marker"], written["pr_labels"]) == (False, [])
    assert paths["project"].read_bytes() == before["project"]


@pytest.mark.browser
def test_unshared_storage_scope(tmp_path, monkeypatch, pds) -> None:
    monkeypatch.setattr(config, "BASE", None)
    monkeypatch.setattr(machine_settings, "BASE", None)
    project = registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        page.goto(f"{base}/config?project={project.id}#token=t")
        pds.group(page, "agents")
        expect(page.locator("#storage-note")).to_contain_text("This Mac only: project settings stay local")
        expect(pds.select(page, "Layer").locator('p-select-option[value="project"]')).to_contain_text("this Mac only")
        expect(pds.select(page, "Layer").locator('p-select-option[value="global"]')).to_have_attribute("disabled", "")
        expect(pds.select(page, "Layer").locator('p-select-option[value="machine"]')).to_have_count(0)
        expect(page.locator("#scope-note")).to_contain_text("No shared settings location")
        page.get_by_label("Agent sessions at once in one project").fill("3")
        page.locator("#save").click()
        expect(pds.modal(page)).to_contain_text("on this Mac only (no shared repository is set up)")
        pds.answer(page, "Keep editing")
        pds.group(page, "this-machine")
        for key, value in {
            "channel": "minor",
            "update_when_idle": "true",
            "update_while_paused": "true",
            "curate_after_merge": "on",
            "curate_when_idle": "on",
            "sessions": "4",
            "update_check_hours_owlbear": "3",
        }.items():
            field = page.locator(f"#machine-{key}")
            expect(field).to_have_attribute("disabled", "")
            expect(field).to_have_js_property("value", value)


def _option(page, pds, label: str) -> Any:
    """The option that clears the shown layer's value in the select labelled *label*."""
    return pds.select(page, label).locator('p-select-option[value="inherit"]')


def _in_use(page, row: str) -> Any:
    """The in-use line of the setting row *row*."""
    return page.locator(f"#{row} p-text[size='xs']").filter(has_text="in use")


@pytest.mark.browser
def test_preview_and_clear_controls_follow_the_shown_layer(store, pds, monkeypatch) -> None:
    """#809: the line under a setting says what saving the shown layer would give, from the layers as they are saved
    and that layer's own edits; another layer's edits never show there."""
    builder = {"max_rounds": 3, "last_round_at": 1, "ask_owner_at": 4}
    glob = GLOBAL | {"pr_labels": ["m"], "agents": {"builder": GLOBAL["agents"]["builder"] | builder}}
    final = {"max_rounds": 2, "last_round_at": 1, "ask_owner_at": 3}
    _layered(store, monkeypatch, glob, {"sessions": 4, "pr_marker": False, "final_review": final})
    with settings_page(store, pds) as page:
        sessions, line = page.get_by_label(SESSIONS), _in_use(page, "set-sessions")
        sessions.fill("")
        expect(line).to_have_text("in use: 2, from global")
        sessions.fill("6")
        expect(line).to_have_text("in use: 6, from this project")
        pds.pick(page, "Layer", "global")
        expect(line).to_have_text("in use: 4, from this project")
        results = page.evaluate("""async () => {
          const { state, drafts } = await import("/assets/page/config/state.mjs");
          const { preview } = await import("/assets/page/config/layers.mjs");
          const results = [];
          for (const [layer, key, value, path] of [
            ["global", "sessions", "7", "sessions"],
            ["global", "pr_labels", "", "pr_labels"],
            ["global", "builder.max_findings", "5", "final_review.max_findings"],
            ["project", "pr_marker", "", "pr_marker"]
          ]) {
            state.layer = layer;
            drafts[layer][key] = value;
            results.push(preview(path));
            delete drafts[layer][key];
          }
          state.layer = "global";
          return results;
        }""")
        assert results == [
            {"value": 4, "from": "project"},
            {"value": [], "from": "default"},
            {"value": 5, "from": "builder"},
            {"value": True, "from": "global"},
        ]
        sessions.fill("")
        expect(sessions).to_have_attribute("placeholder", "recommended (2)")
        sessions.fill("2")
        expect(page.locator("#set-sessions p-text[color='warning']")).to_have_count(0)
        expect(_option(page, pds, "Model for builder")).to_have_text("recommended (gpt-6.3-astra)")
        expect(_option(page, pds, "Effort for builder")).to_have_text("recommended (xhigh)")
        expect(page.locator("#set-agents-builder").get_by_role("button", name="Clear override")).to_be_visible()
        expect(page.get_by_label("Rounds at most, final review")).to_have_attribute("placeholder", "builder (3)")
        pds.group(page, "checks")
        expect(_option(page, pds, "Merge method")).to_have_text("recommended (squash)")
        expect(page.get_by_label(LABELS)).to_have_attribute("placeholder", "recommended (none)")
        pds.pick(page, "Layer", "project")
        expect(page.locator("main p-text[color='warning']")).to_have_count(0)
        expect(page.get_by_label(LABELS)).to_have_attribute("placeholder", "inherit (m)")


def memory_restrictions_keep_saved_values_while_global_is_drafted(page, pds) -> None:
    purge = page.get_by_label(MEMORY_LABELS["purge_days"])
    pds.pick(page, "Layer", "project")
    expect(purge).to_be_disabled()
    expect(purge).to_have_value("7")
    expect(page.locator("#set-memory-purge_days")).to_contain_text("Edit on Global")
    pds.pick(page, "Layer", "global")
    purge.fill("8")
    pds.pick(page, "Layer", "project")
    expect(purge).to_have_value("7")
    pds.pick(page, "Layer", "global")
    rows = page.locator("main p-table-row[data-setting]:visible")
    pds.pick(page, "Show", "set")
    expect(rows).to_have_count(1)
    expect(page.locator("#set-memory-purge_days")).to_be_visible()
    pds.pick(page, "Show", "all")


@pytest.mark.browser
def test_the_curator_threshold_shows_read_only_with_its_value_off_global(store, pds, monkeypatch) -> None:
    """#809: every layer shows the curator's threshold; one that can't hold it shows the saved value read-only, with
    its in-use line and source. A direct address focuses the row; Global's unsaved edit stays Global's."""
    _layered(store, monkeypatch, GLOBAL | {"memory": {"purge_days": 7}}, {})
    with settings_page(store, pds) as page:
        threshold = page.get_by_label("Curator's confidence threshold in percent (50 to 100)")
        row, line = page.locator("#set-curator_threshold"), _in_use(page, "set-curator_threshold")
        url = page.url.split("#")[0]
        pds.group(page, "overview")
        page.goto(f"{url}#set-memory-outstanding_boost")
        expect(page).to_have_url(f"{url}#memory")
        expect(_in_use(page, "set-memory-outstanding_boost")).to_have_text("in use: 0.1 (recommended)")
        expect(page.get_by_label(MEMORY_LABELS["outstanding_boost"])).to_be_disabled()
        expect(page.locator("#set-memory-outstanding_boost")).to_be_focused()
        page.goto(f"{url}#set-curator_threshold")
        expect(row).to_be_focused()  # the disabled field can't take the focus
        expect(threshold).to_be_disabled()
        expect(threshold).to_have_value("95")
        expect(line).to_have_text("in use: 95 (recommended)")
        expect(row).to_contain_text("Edit on Global")
        memory_restrictions_keep_saved_values_while_global_is_drafted(page, pds)
        expect(threshold).to_be_enabled()
        expect(row).not_to_contain_text("Edit on Global")
        threshold.fill("90")
        _saved(page, pds, "Save Global settings", "Global")
        pds.pick(page, "Layer", "project")
        expect(threshold).to_be_disabled()
        expect(threshold).to_have_value("90")
        expect(line).to_have_text("in use: 90, from global")
        expect(row).to_contain_text("Edit on Global")
        pds.pick(page, "Layer", "global")
        threshold.fill("95")
        expect(line).to_have_text("in use: 95, from global")
        pds.pick(page, "Layer", "project")
        expect(threshold).to_have_value("90")
        expect(line).to_have_text("in use: 90, from global")
        expect(page.locator("#pending")).to_contain_text("Global: 1 more unsaved")  # Global's edit is kept


INSTRUCTIONS, SKILLS = "Your instructions in Delivery steps", "Your skills in Delivery steps"
LABELS = "Labels, comma-separated; none for no labels"
MEMORY = "Copilot Memory in Delivery sessions"
USER_KEYS = ("load_user_instructions", "load_user_skills", "load_user_memory")


def _saved(page, pds, button: str, whose: str) -> None:
    page.locator(".bar").get_by_role("button", name=button).click()
    pds.answer(page, button)
    suffix = "" if whose == "Global" else " They apply to the next session."
    expect(page.locator("#status")).to_have_text(f"Saved {whose} settings.{suffix}")


def _saved_by_keyboard(page, pds, button: str, whose: str) -> None:
    """As _saved, and the save's dialog holds the keyboard focus until it closes, then gives it back to the bar."""
    page.locator(".bar").get_by_role("button", name=button).click()
    expect(pds.modal(page)).to_be_visible()
    inside = "document.activeElement?.closest('p-modal') !== null"
    page.wait_for_function(inside, timeout=5000)
    for _ in range(6):  # the page behind is inert
        page.keyboard.press("Tab")
        assert page.evaluate(f"{inside} || document.activeElement === document.body")
    pds.answer(page, button)
    suffix = "" if whose == "Global" else " They apply to the next session."
    expect(page.locator("#status")).to_have_text(f"Saved {whose} settings.{suffix}")
    page.wait_for_function("document.activeElement?.closest('.bar') !== null", timeout=5000)


@pytest.mark.browser
def test_guardrail_controls_serialize(local_store, pds, monkeypatch) -> None:
    monkeypatch.setattr(config, "BASE", config.BASE.model_copy(update=dict.fromkeys(USER_KEYS)))
    with settings_page(local_store, pds) as page:
        pds.group(page, "guardrails")
        for key in USER_KEYS:
            expect(_in_use(page, f"set-{key}")).to_have_text("in use: off (recommended)")
        for label, value in ((INSTRUCTIONS, "on"), (SKILLS, "off"), (MEMORY, "on")):
            pds.pick(page, label, value)
            big_enough(pds.select(page, label).get_by_role("combobox"))
        _saved_by_keyboard(page, pds, "Save project settings", "this-project's")
        expect(page.locator("#user-config p-text[color='error']")).to_have_count(0)
    saved = local_store.read_config()
    assert [getattr(saved, key) for key in USER_KEYS] == [True, False, True]


ACCOUNT = "GitHub account: a login, or repository-owner"
FALLBACK = "maba-pag (gh has no account for the owner acme)"


@pytest.mark.browser
@pytest.mark.timeout(90)  # one walk through both layers, a reload and the error state takes about 40 s
def test_the_github_account_shows_the_account_it_resolves_to_in_each_layer(store, pds, monkeypatch, fake_gh) -> None:
    """A recommended or explicit repository-owner resolves to the account for the origin."""
    monkeypatch.setattr(config, "BASE", config.BASE.model_copy(update={"github_account": None}))
    with settings_page(store, pds) as page:
        url, row = page.url.split("#")[0], page.locator("#set-github_account")
        pds.group(page, "overview")
        page.goto(f"{url}#set-github_account")
        expect(page).to_have_url(f"{url}#checks")
        field = page.get_by_label(ACCOUNT)
        expect(field).to_be_focused()
        expect(row).to_contain_text(f"in use: {FALLBACK} (recommended)")
        pds.pick(page, "Layer", "global")
        big_enough(field)
        field.fill("repository-owner")
        expect(_in_use(page, "set-github_account")).to_have_text(f"in use: {FALLBACK}, from global")
        expect(page.locator("#pending")).to_have_text("Unsaved: GitHub account: no override → repository-owner.")
        _saved_by_keyboard(page, pds, "Save Global settings", "Global")
        pds.pick(page, "Layer", "project")
        expect(field).to_have_attribute("placeholder", "inherit (repository-owner)")
        field.fill("octo-writer")
        expect(_in_use(page, "set-github_account")).to_have_text("in use: octo-writer, from this project")
        _saved(page, pds, "Save project settings", "this-project's")

        page.reload()
        opened(page, pds, "checks")
        expect(field).to_have_value("octo-writer")
        expect(_in_use(page, "set-github_account")).to_have_text("in use: octo-writer, from this project")
        field.fill("")
        expect(_in_use(page, "set-github_account")).to_have_text(f"in use: {FALLBACK}, from global")
        _saved(page, pds, "Save project settings", "this-project's")
        expect(_in_use(page, "set-github_account")).to_have_text(f"in use: {FALLBACK}, from global")

        fake_gh.set({"github.com": {"boecht": "success"}}, {"github.com": "boecht"})
        page.reload()
        opened(page, pds, "checks")
        expect(_in_use(page, "set-github_account")).to_contain_text(
            "in use: repository-owner: AccountMissing: github account: "
            "gh holds no account acme or maba-pag on github.com"
        )
    layers = (store.read_config(), read_layer(store.global_path, config.GlobalLayer))
    assert [layer.github_account for layer in layers] == [None, "repository-owner"]


def _fresh(tmp_path: Path, remote: Path) -> Store:
    second = tmp_path / "fresh"
    subprocess.run(["git", "clone", "-q", str(remote), str(second)], check=True, capture_output=True)  # noqa: S603, S607
    return Store(tmp_path / "fresh-store", data_repo.DataRepo(second), "this-project")


@pytest.mark.browser
def test_settings_save_waits_for_publication(store, tmp_path, monkeypatch, shared_repo, pds) -> None:
    """While a save runs, no earlier notice stands as its outcome; once it settles, the offered retry is taken."""
    refuse_config_once(monkeypatch, store)
    with settings_page(store, pds) as page:
        held = hold_first(page, "**/api/next/config/project", "PUT", fetch=False)
        page.get_by_label("Rounds at most, builder").fill("4")
        page.locator("#save").click()
        pds.modal(page).get_by_role("button", name="Save project settings").click()
        page.wait_for_function("() => document.querySelector('#save')?.loading === true")
        expect(page.locator("#status")).to_have_text("Saving…")
        expect(page.locator("#error")).to_be_hidden()  # nothing offers a retry the running save would ignore
        with page.expect_response("**/api/next/config/project") as written:
            held[0][0].fallback()
        assert written.value.json()["write_notice"], written.value.json()
        expect(page.locator("#error")).to_be_visible()
        expect(page.locator("#pending")).to_contain_text("Rounds at most: no override → 4")
        expect(page.locator("#status")).to_have_text("")
        assert page.evaluate("() => document.querySelector('#save').loading") is False
        page.locator("#save").click()  # the offered retry carries no new edit and is taken
        pds.modal(page).get_by_role("button", name="Save project settings").click()
        expect(page.locator("#error")).to_be_hidden()
        expect(page.locator("#status")).to_have_text("Saved this-project's settings. They apply to the next session.")
        expect(page.locator("#pending")).to_have_text("No unsaved edits.")
    fresh = _fresh(tmp_path, shared_repo[1]).read_config()
    assert fresh.agents["builder"].max_rounds == 4
    assert fresh.prefs is None


@pytest.fixture
def store_with_priced_models(store, monkeypatch):
    cache = prices(200_000, 200, 1000, prices(1_000_000, 200, 1000))
    cache.cache_write_price = cache.long_context.cache_write_price = 250
    cache.long_context.cache_read_price = 20
    opus = prices(200_000, 300, 1500, prices(1_000_000, 300, 1500, hour=800), hour=800)
    opus.cache_read_price = opus.long_context.cache_read_price = 30
    opus.cache_write_price = opus.long_context.cache_write_price = 375
    unknown = prices(200_000, 0, 0, prices(1_000_000, 0, 0))
    unknown.input_price = unknown.long_context.input_price = None
    crossing = prices(200_000, 200, 1000, prices(1_000_000, 400, 1000))
    crossing.cache_read_price, crossing.long_context.cache_read_price = 20, 10
    crossing.cache_write_price = crossing.long_context.cache_write_price = 250
    monkeypatch.setattr(
        model_choices,
        "_read",
        lambda: [
            offered_model("cache-only", ["low", "high"], tiers=cache),
            offered_model("claude-opus-5.5", ["low", "high"], tiers=opus),
            offered_model("unpriced", None, tiers=unknown),
            offered_model("crossing", None, tiers=crossing),
        ],
    )
    return store


RANKS = """async () => {
  const { levels, arrows } = await import("/assets/page/config/cost.mjs");
  const base = { input: 2, output: 8, cache: 1, cache_write: 3, cache_write_1h: 4 };
  const up = (key) => ({ ...base, [key]: base[key] + 1 });
  const [cheap, middle, dear] = [base, up("output"), { ...base, input: 9, output: 9 }];
  return {
    equal: levels([base, { ...base }]),
    single: ["cache", "cache_write", "cache_write_1h"].map((key) => levels([base, up(key)])),
    three: levels([middle, dear, cheap]),
    repeated: levels([cheap, { ...cheap }, middle]),
    unknown: levels([null, cheap, middle]),
    crossing: levels([{ ...base, input: 2, output: 1 }, { ...base, input: 1, output: 2 }]),
    arrows: [0, 1, 2].map(arrows),
  };
}"""


@pytest.mark.browser
def test_cost_arrows_rank_every_rate_and_leave_models_efforts_and_rates_unmarked(store_with_priced_models, pds) -> None:
    with settings_page(store_with_priced_models, pds) as page:
        row = page.locator("#set-agents-builder")
        tier = row.locator("p-segmented-control-item")
        pds.pick(page, "Model for builder", "cache-only")  # only its long tier's cache read is higher
        expect(tier.and_(page.locator("[value=long]"))).to_have_text("1M\u00a0\u2191")
        expect(tier.and_(page.locator("[value=default]"))).to_have_text("200k")
        for label in ("Model for builder", "Effort for builder"):
            options = pds.select(page, label).locator("p-select-option")
            expect(options).not_to_have_count(0)
            assert not any("\u2191" in said for said in options.all_inner_texts()), label
        rates = row.locator("p-table-cell").nth(1)  # under the model it prices
        expect(rates).to_contain_text("in 200 \u00b7 out 1,000 \u00b7 cache 10 \u00b7 cache write 250")
        expect(rates).not_to_contain_text("\u2191")
        pds.pick(page, "Model for builder", "claude-opus-5.5")  # its tiers are priced equally
        expect(tier).to_have_text(["200k", "1M"])
        expect(row).not_to_contain_text("\u2191")
        pds.pick(page, "Model for builder", "unpriced")
        expect(tier).to_have_text(["200k", "1M"])
        expect(row).not_to_contain_text("\u2191")
        expect(rates).to_contain_text("not known")
        pds.pick(page, "Model for builder", "crossing")  # each tier is higher in one rate
        expect(tier).to_have_text(["200k\u00a0\u2191", "1M\u00a0\u2191"])
        ranks = page.evaluate(RANKS)
    assert ranks == {
        "equal": [0, 0], "single": [[0, 1]] * 3, "three": [1, 2, 0], "repeated": [0, 0, 1], "unknown": [0, 0, 1],
        "crossing": [1, 1], "arrows": ["", "\u00a0\u2191", "\u00a0\u2191\u2191"],
    }  # fmt: skip


MEMORY_LABELS = {
    "outstanding_boost": "Boost an outstanding rating adds to a lesson's score",
    "purge_days": "Days a deleted entry waits before its file can be removed",
    "preflight_cap": "Lessons a session is told to read, at most",
    "preflight_budget": "Character budget for the first-message lesson list",
}
MEMORY_VALUES = {
    "outstanding_boost": 0.25,
    "purge_days": 14,
    "preflight_cap": 3,
    "preflight_budget": 1500,
}


@pytest.mark.browser
def test_every_memory_value_is_saved_to_global_exactly_and_shown_again_after_a_reload(store, pds, monkeypatch) -> None:
    """Global overrides preserve the owner's decimals and zero, and blank clears the saved value."""
    _layered(store, monkeypatch, GLOBAL, {})
    with settings_page(store, pds) as page:
        url = page.url.split("#")[0]
        pds.pick(page, "Layer", "global")
        pds.group(page, "memory")
        for field, value in {
            "outstanding_boost": 0.1,
            "purge_days": 30,
            "preflight_cap": 5,
            "preflight_budget": 8000,
        }.items():
            expect(page.get_by_label(MEMORY_LABELS[field])).to_have_attribute("placeholder", f"recommended ({value})")
        for field, label in MEMORY_LABELS.items():
            page.get_by_label(label).fill(str(MEMORY_VALUES[field]))
        expect(page.locator("#groups a[href='#memory'] p-tag")).to_have_text("4 unsaved")
        expect(page.locator("#groups a[href='#guardrails'] p-tag")).to_have_count(0)
        expect(page.locator("#pending")).to_contain_text(f"{MEMORY_LABELS['preflight_cap']}: no override → 3")
        _saved(page, pds, "Save Global settings", "Global")
        assert json.loads(store.global_path.read_text())["memory"] == MEMORY_VALUES

        page.goto(f"{url}&layer=global#memory")  # a reload shows what the file holds
        for field, label in MEMORY_LABELS.items():
            expect(page.get_by_label(label)).to_have_value(str(MEMORY_VALUES[field]))

        page.get_by_label(MEMORY_LABELS["purge_days"]).fill("0")  # zero is a value, not an unset one
        page.get_by_label(MEMORY_LABELS["preflight_cap"]).fill("")  # blank clears it again
        expect(page.locator("#pending")).to_contain_text(f"{MEMORY_LABELS['purge_days']}: 14 → 0")
        expect(page.locator("#pending")).to_contain_text(f"{MEMORY_LABELS['preflight_cap']}: 3 → no override")
        _saved(page, pds, "Save Global settings", "Global")
    assert json.loads(store.global_path.read_text())["memory"] == MEMORY_VALUES | {
        "purge_days": 0,
        "preflight_cap": None,
    }


@pytest.mark.browser
def test_a_refused_memory_save_keeps_the_typed_values_and_says_why(store, pds, monkeypatch) -> None:
    _layered(store, monkeypatch, GLOBAL, {})
    before = store.global_path.read_bytes()
    with settings_page(store, pds) as page:
        pds.pick(page, "Layer", "global")
        pds.group(page, "memory")
        wrong = page.get_by_label(MEMORY_LABELS["preflight_cap"])
        wrong.fill("0")  # the cap is at least 1
        page.get_by_label(MEMORY_LABELS["preflight_budget"]).fill("1200")
        page.locator(".bar").get_by_role("button", name="Save Global settings").click()
        pds.answer(page, "Save Global settings")
        expect(page.locator("#error")).to_be_visible()
        expect(page.locator("#error")).to_contain_text("preflight_cap")
        expect(wrong).to_have_value("0")
        expect(page.get_by_label(MEMORY_LABELS["preflight_budget"])).to_have_value("1200")
        expect(page.locator("#groups a[href='#memory'] p-tag")).to_have_text("2 unsaved")
    assert store.global_path.read_bytes() == before


@pytest.mark.browser
@pytest.mark.timeout(120)
def test_older_other_project_values_cannot_replace_a_newer_read(local_store, pds, tmp_path):
    beta = registry.register(clone(tmp_path / "beta"))
    other = Store.open(Path(beta.path))
    other.config_path.write_text(json.dumps({"format": CONFIG_FORMAT, "agents": {"builder": {"minutes": 20}}}))
    held = []

    def before_goto(page):
        nonlocal held
        held = hold_first(page, f"**/p/{beta.id}/api/next/config")

    with settings_page(local_store, pds, before_goto=before_goto) as page:
        until(page, lambda: held)
        assert held[0][1].json()["settings"]["agents"]["builder"]["minutes"] == 20
        other.config_path.write_text(json.dumps({"format": CONFIG_FORMAT, "agents": {"builder": {"minutes": 45}}}))
        page.get_by_label("Minutes per session, builder").fill("50")
        _saved(page, pds, "Save project settings", "this-project's")
        pds.group(page, "overview")
        expect(page.locator("#across-table")).to_contain_text("beta: 45")
        held[0][0].fulfill(response=held[0][1])
        page.evaluate("() => import('/assets/page/config/main.mjs')")
        expect(page.locator("#across-table")).to_contain_text("beta: 45")


def big_enough(target) -> None:
    box = target.bounding_box()
    assert box is not None
    assert box["width"] >= 24, box
    assert box["height"] >= 24, box


def rates(page: Page):
    return page.locator("#set-agents-builder p-table-cell").nth(1)


@pytest.mark.browser
@pytest.mark.timeout(120)
def test_an_unread_layer_names_its_file_and_failed_models_keep_the_last_list(store, monkeypatch, pds) -> None:
    _layered(store, monkeypatch, {"agents": {"builder": {"model": "m1"}}}, {})
    monkeypatch.setattr(
        model_choices, "_read", lambda: [offered_model("m1", ["low", "medium"], tiers=prices(200_000, 7, 15))]
    )
    with settings_page(store, pds) as page:
        said = errors(page)
        expect(rates(page)).to_contain_text("in 7 ")
        prior = store.config_path.read_text()
        store.config_path.write_text(json.dumps({"format": CONFIG_FORMAT, "sessions": 0}))
        with page.expect_response("**/api/next/config") as read:
            page.reload()
        assert read.value.status == 409
        detail = read.value.json()["detail"]
        assert str(store.config_path) in detail
        expect(page.locator("#error")).to_have_text(detail)
        expect(page.locator("#groups")).to_have_count(0)
        page.evaluate("() => import('/assets/page/config/main.mjs')")

        def fail():
            message = "the CLI is gone"
            raise RuntimeError(message)

        store.config_path.write_text(prior)
        monkeypatch.setattr(model_choices, "_read", fail)
        page.reload()
        pds.group(page, "agents")
        expect(page.locator("#models-note")).to_have_text(
            "Models as last read; reading them again failed (RuntimeError: the CLI is gone)."
        )
        expect(rates(page)).to_contain_text("in 7 ")
        assert said == ["Failed to load resource: the server responded with a status of 409 (Conflict)"]


@pytest.mark.browser
def test_settings_say_machine_state_could_not_be_read_and_read_it_again(tmp_path: Path, monkeypatch, pds) -> None:
    a = registry.register(clone(tmp_path / "alpha"))
    with browsing(monkeypatch, pds) as (page, base):
        page.add_init_script("window.machineListenersAsked = 0; window.machineListenersDone = [];")

        def observe(route):
            response = route.fetch()
            body = response.text()
            end = "  await readMachine();\n  show();"
            assert body.count(end) == 1
            body = body.replace(
                end,
                "  const observed = ++window.machineListenersAsked;\n"
                + end
                + "\n  window.machineListenersDone.push(observed);",
            )
            route.fulfill(response=response, body=body)

        def busy(route):
            if route.request.method == "GET":
                route.fulfill(status=503, json={"detail": "the machine host is busy"})
            else:
                route.fallback()

        page.route("**/assets/page/config/main.mjs", observe)
        page.route("**/api/next/machine", busy)
        page.goto(f"{base}/config?project={a.id}#token=t")
        expect(page.locator("#across-unread")).to_contain_text("could not be read")
        pds.group(page, "this-machine")
        unread = page.locator("#machine-unread")
        expect(unread).to_contain_text("Could not read machine state")
        expect(unread).to_contain_text("tries again when machine state changes")
        page.unroute("**/api/next/machine", busy)
        page.evaluate("document.dispatchEvent(new Event('owlbear-machine'))")
        expect(page.locator("#machine-login")).to_contain_text("Start at login")
        expect(unread).to_have_count(0)
        page.route("**/api/next/machine", busy)
        page.evaluate("document.dispatchEvent(new Event('owlbear-machine'))")
        stale = page.locator("#machine-stale")
        expect(stale).to_contain_text("Could not read machine state again")
        expect(page.locator("#machine-login")).to_contain_text("Start at login")
        page.unroute("**/api/next/machine", busy)
        page.evaluate("document.dispatchEvent(new Event('owlbear-machine'))")
        expect(stale).to_have_count(0)
        late_machine_read_keeps_the_newer_read(page)


def late_machine_read_keeps_the_newer_read(page) -> None:
    held = hold_first(page, "**/api/next/machine", fetch=False)
    page.evaluate("document.dispatchEvent(new Event('owlbear-machine'))")
    until(page, lambda: held)
    observed = page.evaluate("window.machineListenersAsked")
    page.evaluate("document.dispatchEvent(new Event('owlbear-machine'))")
    page.wait_for_function("(n) => window.machineListenersDone.includes(n+1)", arg=observed)
    held[0][0].abort()
    page.wait_for_function("(n) => window.machineListenersDone.includes(n)", arg=observed)
    expect(page.locator("#machine-stale")).to_have_count(0)


@pytest.mark.browser
def test_settings_say_a_failed_read_of_the_shared_repository_whole(
    tmp_path: Path, monkeypatch, pds, shared_repo, whole_error
) -> None:
    shared = shared_repo[0]
    monkeypatch.setenv(data_place.VIEW, str(shared))
    a = registry.register(clone(tmp_path / "alpha"))
    stderr, stdout = f"fatal: {shared / '.git' / 'index'} cannot be read\n{whole_error}", "OUT begins\nOUT ends"
    real = data_repo._git  # noqa: SLF001 - the repository's own Git calls are the boundary
    read = ("status", "--porcelain", "--", ".", f":(exclude)*/{data_repo.MEMORY}/*")

    def git(cwd, *args, until=None, **options):
        if args[:1] != ("status",):
            return real(cwd, *args, until=until, **options)
        return subprocess.CompletedProcess(["git", *args], 128, f"{stdout}\n", f"{stderr}\n")

    monkeypatch.setattr(data_repo, "_git", git)
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        page.goto(f"{base}/config?project={a.id}#token=t")
        notice = page.locator("#error")
        expect(notice).to_be_visible()
        failed = f"CalledProcessError: Command '{['git', *read]}' returned non-zero exit status 128."
        why = f"{failed}\nstderr:\n{stderr}\nstdout:\n{stdout}"
        assert notice.text_content().strip() == f"The shared settings repository {shared} cannot be read: {why}"
        assert said == []


def _remove_old_runtime_during_save(page, pds, whole_error):
    pds.group(page, "agents")
    held = hold_first(page, "**/config/project", "PUT", fetch=False)
    page.get_by_role("button", name="Save project settings").click()
    pds.answer(page, "Save project settings")
    until(page, lambda: held)
    pds.group(page, "this-machine")
    page.get_by_role("button", name="Remove the old runtime").click()
    pds.answer(page, "Remove it")
    expect(page.locator("#error")).to_have_text(f"VersionError: {whole_error}\na note on the failure")
    expect(page.locator("#error")).to_be_hidden()
    return held[0][0]


@pytest.mark.browser
def test_settings_say_why_the_old_runtime_stays_whole(tmp_path: Path, monkeypatch, pds, whole_error) -> None:
    a = registry.register(clone(tmp_path / "alpha"))
    kept = local_home.root() / local_home.VERSIONS / "legacy-c1c1c1c1c1c1"
    kept.mkdir(parents=True)
    error = versions.VersionError(whole_error)
    error.add_note("a note on the failure")

    def refusing(_path):
        raise error

    monkeypatch.setattr(versions, "legacy", lambda: [kept])
    monkeypatch.setattr(leases, "unpinned", list)
    monkeypatch.setattr(versions, "keep_data", refusing)
    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        page.goto(f"{base}/config?project={a.id}#token=t")
        page.evaluate("async () => { await import('/assets/page/config/main.mjs'); }")
        notice = page.locator("#error")
        pds.group(page, "agents")
        page.get_by_label("Minutes per session, builder").fill("50")
        saving = _remove_old_runtime_during_save(page, pds, whole_error)
        page.route(
            "**/api/next/config",  # the refused save's one reload
            lambda route: route.fulfill(status=503, json={"detail": "the settings layers could not be read"}),
            times=1,
        )
        saving.fulfill(status=409, json={"detail": "the settings changed since this page loaded them"})
        expect(notice).to_have_text(
            f"VersionError: {whole_error}\na note on the failure\n\n"
            "The settings changed since this page loaded them\n\nThe settings layers could not be read"
        )
        assert said == [
            "Failed to load resource: the server responded with a status of 409 (Conflict)",
            "Failed to load resource: the server responded with a status of 409 (Conflict)",
            "Failed to load resource: the server responded with a status of 503 (Service Unavailable)",
        ]
        pds.group(page, "agents")
        expect(page.get_by_label("Minutes per session, builder")).to_have_value("50")

        saving = _remove_old_runtime_during_save(page, pds, whole_error)
        saving.fulfill(status=503, json={"detail": "the project settings could not be saved"})
        expect(notice).to_be_visible()
        expect(notice).to_have_text(
            f"VersionError: {whole_error}\na note on the failure\n\nThe project settings could not be saved"
        )
        retry = _remove_old_runtime_during_save(page, pds, whole_error)
        retry.continue_()
        expect(page.locator("#status")).to_contain_text("Saved alpha's settings")
        expect(notice).to_be_visible()
        expect(notice).to_have_text(f"VersionError: {whole_error}\na note on the failure")
        assert said[3:] == [
            "Failed to load resource: the server responded with a status of 409 (Conflict)",
            "Failed to load resource: the server responded with a status of 503 (Service Unavailable)",
            "Failed to load resource: the server responded with a status of 409 (Conflict)",
        ]
    assert kept.is_dir()


@pytest.mark.browser
def test_settings_show_failed_models_and_global_s_machine_settings_whole(
    tmp_path: Path, monkeypatch, pds, whole_error
) -> None:
    a = registry.register(clone(tmp_path / "alpha"))
    failed = f"RuntimeError: {whole_error}"
    unreadable = f"the global settings are unreadable: {whole_error}"

    def fail(*_args, **_kwargs):
        raise RuntimeError(whole_error)

    monkeypatch.setattr(model_choices, "_read", fail)

    def machine(route):
        body = route.fetch().json()
        body["resolved"]["notice"] = unreadable
        route.fulfill(json=body)

    with browsing(monkeypatch, pds) as (page, base):
        said = errors(page)
        page.route(f"{base}/api/next/machine", lambda r: machine(r) if r.request.method == "GET" else r.fallback())
        page.goto(f"{base}/config?project={a.id}#token=t")
        page.evaluate("() => import('/assets/page/config/main.mjs')")
        pds.group(page, "agents")
        models = page.locator("#models-note")
        expect(models).to_have_js_property(
            "textContent", f"Could not read the offered models ({failed}); type a model name."
        )
        pds.group(page, "this-machine")
        notice = page.locator("#machine-notice")
        expect(notice).to_be_visible()
        assert notice.text_content() == unreadable
        assert said == []
