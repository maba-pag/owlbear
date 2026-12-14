"""Settings read failures that prevent a project starting work."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import data_repo, local_home
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host.stop_routes import recovery_wait
from owlbear_delivery_next.state_store import machine_settings, registry, work_block
from owlbear_delivery_next.state_store.store import Store

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path)


def unreadable(text: str, name: Path) -> str:
    """How a settings layer named *name* that holds *text* is said: its whole JSON error."""
    try:
        json.loads(text)
    except ValueError as exc:
        return f"state of {name} is unreadable: {failure(exc)}"
    raise AssertionError(text)


def test_no_shared_repository_is_no_block_but_an_unreadable_layer_blocks_with_why_first(store):
    assert work_block.machine() == ""
    store.config_path.write_text("{not json")
    assert work_block.of_store(store) == unreadable("{not json", store.config_path)
    (local_home.root() / registry.MACHINE).write_text("{not json")
    try:
        registry.Machine.model_validate_json("{not json")
    except ValueError as exc:
        invalid = failure(exc)
    assert work_block.machine() == f"{local_home.root() / registry.MACHINE} is unreadable: {invalid}"


def test_an_unregistered_folder_checks_its_own_layer_without_blocking_its_neighbor(shared_repo):
    shared = DataRepo(shared_repo[0])
    project = shared.project_path("shop-site")
    project.parent.mkdir(exist_ok=True)
    project.write_text("{not json")
    assert work_block.of_folder(shared, "shop-site") == unreadable("{not json", project)
    assert work_block.of_folder(shared, "other-site") == ""
    project.unlink()
    assert work_block.of_folder(shared, "shop-site") == ""


def test_the_rerun_refusal_reports_the_full_settings_error(store):
    store.config_path.write_text("{not json")
    assert recovery_wait(work_block.of_store(store)) == (
        f"The settings can't be read ({unreadable('{not json', store.config_path)}); "
        "fix them on the Settings page to run the step again"
    )


def test_an_unreadable_global_blocks_with_its_reason(tmp_path: Path, shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    monkeypatch.setattr(data_repo, "locate", lambda: shared)
    registered = Store(tmp_path / "shop", shared, "shop-site")
    assert work_block.of_folder(shared, "shop-site") == work_block.of_store(registered) == ""
    assert work_block.of_folder(shared, "other-site") == ""
    shared.global_path.write_text("{ not json")
    resolved = machine_settings.current()
    said = unreadable("{ not json", shared.global_path)
    assert resolved.notice == f"the global settings are unreadable: StoreError: {said}"
    assert resolved.recommended is None
    assert resolved.model_dump(include=set(machine_settings.FIELDS)) == dict.fromkeys(machine_settings.FIELDS)
    assert resolved.sources == {}
    assert work_block.machine() == resolved.notice
    assert work_block.of_store(registered) == f"{said}; {resolved.notice}"
