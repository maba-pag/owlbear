"""Format 13 on the real entrypoints: legacy preferences carry once; owner saves and clears stick (R15)."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github.provider import MergeMethod
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import readiness
from owlbear_delivery_next.settings import config, profile
from owlbear_delivery_next.settings.config import CONFIG_FORMAT as F
from owlbear_delivery_next.settings.config import Prefs
from owlbear_delivery_next.state_store.store import Store

AUTH = {"authorization": "Bearer t"}
LEGACY = {
    profile.METHOD: ProfileEntry(state="known", value="squash", evidence="default"),
    profile.DELETE: ProfileEntry(state="known", value="no", evidence=f"{profile.CONFIRMED}; owner"),
    profile.POLL: ProfileEntry(state="known", value="20", evidence="allowed: 20 or 45"),
    profile.WINDOW: ProfileEntry(state="known", value="0", evidence=f"{profile.CONFIRMED}; owner"),
    profile.ASK: ProfileEntry(state="known", value="no", evidence=f"{profile.CONFIRMED}; owner"),
}  # the five legacy values: an enum, a default, false, zero, and a confirmed false
CARRIED = Prefs(
    merge_method=MergeMethod.SQUASH,
    delete_remote_branch=False,
    ci_poll_seconds=20,
    ci_start_window_seconds=0,
    ask_before_merge=False,
)
FORMAT_12 = {
    "format": 12,
    "spotter": {"mode": "learning", "steer_share": 20, "intervention_cap": 3, "verbose": "off", "looks": ["hand-off"]},
    "agents": {
        "spotter": {"model": "gpt-6-luna", "effort": "medium"},
        "builder": {"model": "gpt-6-luna", "effort": "medium"},
    },
    "widths": [1600],
    "sessions": 3,
    "pr_labels": ["ready"],
    "pr_marker": True,
}


class Host:
    repo = None  # no clone
    wake = SimpleNamespace(set=lambda: None)
    maintenance = None
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106


@pytest.fixture
def no_network(monkeypatch) -> None:
    monkeypatch.setattr(config, "BASE", None)
    monkeypatch.setattr(profile, "detect", lambda _repo, _gh, previous: previous or Profile())
    monkeypatch.setattr(readiness, "check", lambda *_a, **_k: [])


def reopen(root: Path, tmp_path: Path) -> Store:
    return Store(tmp_path / "store", DataRepo(root), "shop-site")


def seeded(root: Path, tmp_path: Path) -> Store:
    store = reopen(root, tmp_path)
    store.write_profile(Profile(entries=LEGACY))
    store.config_path.parent.mkdir(parents=True, exist_ok=True)
    store.config_path.write_text(json.dumps(FORMAT_12))
    return store


def started(store: Store, root: Path) -> None:
    assert not [c for c in readiness.ready(store, root, carry=True) if not c.ok]


def owner_save(store: Store, edit) -> None:
    c = TestClient(api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers=AUTH)
    first = c.get("/api/next/config").json()
    r = c.put("/api/next/config/project", json={"rev": first["project_rev"], "layer": edit(first["project"])})
    assert r.status_code == 200, r.text


def fresh_clone(remote: Path, tmp_path: Path, name: str = "fresh") -> Store:
    second = tmp_path / name
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with remote/second operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(remote), str(second)], check=True, capture_output=True
    )
    return Store(tmp_path / f"{name}-store", DataRepo(second), "shop-site")


@pytest.mark.usefixtures("no_network")
def test_a_format_12_upgrade_carries_once_and_owner_saves_nulls_and_clears_survive_restarts(shared_repo, tmp_path):
    root, remote = shared_repo
    store = seeded(root, tmp_path)

    started(store, root)
    layer = store.read_config()

    assert layer.format == F
    assert layer.prefs == CARRIED
    assert layer.prefs_imported is True
    assert "spotter" not in layer.model_dump()
    assert "spotter" not in layer.agents
    assert layer.agents["builder"].model == "gpt-6-luna"
    assert (layer.widths, layer.sessions, layer.pr_labels, layer.pr_marker) == ([1600], 3, ["ready"], True)
    started(reopen(root, tmp_path), root)  # a restart fills nothing again
    assert reopen(root, tmp_path).read_config() == layer

    def edit(project: dict) -> dict:
        return project | {
            "agents": project["agents"] | {"builder": {"model": "gpt-6-luna", "effort": "high"}},
            "prefs": project["prefs"] | {"ci_poll_seconds": None},
        }

    owner_save(store, edit)
    restarted = reopen(root, tmp_path)
    started(restarted, root)
    got = restarted.read_config()

    assert "spotter" not in got.model_dump()
    assert "spotter" not in got.agents
    assert got.prefs == CARRIED.model_copy(update={"ci_poll_seconds": None})
    assert got.prefs_imported is True
    assert got.agents["builder"].effort == "high"
    fresh = fresh_clone(remote, tmp_path).read_config()
    assert (fresh.format, fresh.agents["builder"].effort, fresh.prefs.ci_poll_seconds) == (F, "high", None)

    owner_save(restarted, lambda project: project | {"prefs": None})  # an owner clear of all of them
    started(reopen(root, tmp_path), root)
    cleared = reopen(root, tmp_path).read_config()
    assert (cleared.prefs, cleared.prefs_imported) == (None, True)
    assert fresh_clone(remote, tmp_path, "cleared").read_config().prefs is None
