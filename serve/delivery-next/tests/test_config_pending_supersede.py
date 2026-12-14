import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store.store import Store

AUTH = {"authorization": "Bearer t"}


class Host:
    repo = None  # no clone
    wake = SimpleNamespace(set=lambda: None)
    maintenance = None
    record = HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106


def client(store: Store) -> TestClient:
    store.global_path = None
    return TestClient(api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers=AUTH)


def fresh_config(remote: Path, tmp_path: Path) -> Store:
    where = tmp_path / "fresh"
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with remote/where operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(remote), str(where)], check=True, capture_output=True
    )
    return Store(tmp_path / "fresh-store", DataRepo(where), "shop")


def refuse_config_once(monkeypatch, store: Store) -> None:
    real, refused = data_repo._git, []  # noqa: SLF001 - inject failure at the Git boundary, after commit

    def refuse(cwd, *args, **kwargs):
        if cwd == store.shared.root and args[:1] == ("push",) and len(refused) < 2:
            refused.append(args)
            return subprocess.CompletedProcess(args, 1, "", "remote refused")
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(data_repo, "_git", refuse)


def test_an_owner_clear_supersedes_a_refused_config_edit(shared_repo, tmp_path, monkeypatch):
    root, remote = shared_repo
    store = Store(tmp_path / "store", DataRepo(root), "shop")
    c = client(store)
    original = c.get("/api/next/config").json()
    refuse_config_once(monkeypatch, store)

    edited = c.put(
        "/api/next/config/project",
        json={
            "rev": original["project_rev"],
            "layer": original["project"] | {"agents": {"builder": {"effort": "low"}}},
        },
    )
    assert edited.status_code == 200
    assert "saved and committed" in edited.json()["unpublished"]
    assert "1 commit(s) not pushed" in store.shared.pending()

    current = c.get("/api/next/config").json()
    cleared = c.put(
        "/api/next/config/project",
        json={"rev": current["project_rev"], "layer": current["project"] | {"agents": {}}},
    )
    assert cleared.status_code == 200

    fresh = fresh_config(remote, tmp_path)
    assert fresh.read_config().agents == {}
