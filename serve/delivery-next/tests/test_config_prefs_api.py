from pathlib import Path

import pytest

from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.state_store.store import Store

from .test_config_api import client
from .test_config_pending_supersede import refuse_config_once
from .test_data_repo import git

AUTH = {"authorization": "Bearer " + "t"}


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store")


def test_preferences_save_and_clear_an_override_back_to_the_recommendation(store, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE", None)
    c = client(store, tmp_path / "global" / "config.json", headers=AUTH)
    first = c.get("/api/next/config").json()
    layer = first["project"] | {"prefs": {"ci_poll_seconds": 45, "merge_method": "squash"}}
    raw = c.put("/api/next/config/project", json={"rev": first["project_rev"], "layer": layer})
    assert raw.status_code == 200
    saved = raw.json()
    assert store.read_config().prefs.ci_poll_seconds == 45
    assert saved["settings"]["prefs"]["ci_poll_seconds"] == 45
    assert saved["settings"]["sources"]["prefs.ci_poll_seconds"] == "project"
    assert saved["settings"]["prefs"]["ask_before_merge"] is False
    assert saved["settings"]["sources"]["prefs.ask_before_merge"] == "default"

    cleared = {"prefs": {"ci_poll_seconds": None, "merge_method": "squash"}}
    response = c.put("/api/next/config/project", json={"rev": saved["project_rev"], "layer": layer | cleared})
    assert response.status_code == 200
    again = response.json()
    assert again["settings"]["prefs"]["ci_poll_seconds"] == 20
    assert again["settings"]["prefs"]["merge_method"] == "squash"
    assert again["settings"]["sources"]["prefs.ci_poll_seconds"] == "default"
    assert again["settings"]["sources"]["prefs.merge_method"] == "project"
    assert store.read_config().prefs.ci_poll_seconds is None


@pytest.mark.parametrize("clearing", [False, True], ids=["edit", "clear"])
def test_a_refused_publication_of_an_edited_preference_stays_pending_until_published(
    shared_repo, tmp_path, monkeypatch, clearing
):
    monkeypatch.setattr(config, "BASE", None)
    root, remote = shared_repo
    store = Store(tmp_path / "store", data_repo.DataRepo(root), "shop-site")
    c = client(store, tmp_path / "global" / "config.json", headers=AUTH)
    first = c.get("/api/next/config").json()
    if clearing:
        response = c.put(
            "/api/next/config/project",
            json={"rev": first["project_rev"], "layer": first["project"] | {"prefs": {"ci_poll_seconds": 45}}},
        )
        assert response.status_code == 200
        first = response.json()
    refuse_config_once(monkeypatch, store)
    poll = None if clearing else 30
    layer = first["project"] | {"prefs": {"ci_poll_seconds": poll}}
    refused = c.put("/api/next/config/project", json={"rev": first["project_rev"], "layer": layer})
    assert refused.status_code == 200
    assert "saved and committed" in refused.json()["notice"]
    again = c.get("/api/next/config").json()
    retry = c.put("/api/next/config/project", json={"rev": again["project_rev"], "layer": layer})
    assert retry.status_code == 200
    assert not retry.json()["notice"]
    checkout = tmp_path / "fresh"
    git(tmp_path, "clone", "-q", str(remote), str(checkout))
    fresh = Store(tmp_path / "fresh-store", data_repo.DataRepo(checkout), "shop-site")
    assert fresh.read_config().prefs.ci_poll_seconds == poll
