"""Machine settings resolve from this machine or Global, and startup catches up the shared repository."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.local_system.slots import Slots
from owlbear_delivery_next.machine_host import curation, versions
from owlbear_delivery_next.machine_host.auto_update import Auto
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.settings.config import GlobalLayer, MachineValues
from owlbear_delivery_next.state_store import machine_settings, registry
from owlbear_delivery_next.state_store.store import Store, StoreError, read_layer

pytestmark = pytest.mark.usefixtures("default_curation_source")

LOCAL = registry.Settings(
    channel="major", update_when_idle=False, update_while_paused=True, curate_after_merge="paused",
    curate_when_idle="off", sessions=3,
)  # fmt: skip


@pytest.fixture
def no_base(monkeypatch):
    monkeypatch.setattr(machine_settings, "BASE", None)


def _git(root, *args: str) -> str:
    if (Path(root) / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    return subprocess.run(  # noqa: S603 - _git callers build fixture Git add/branch/clone/commit argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _committed(shared: DataRepo, layer: GlobalLayer) -> None:
    shared.global_path.write_text(layer.model_dump_json())
    _git(shared.root, "add", "-A")
    _git(shared.root, "commit", "-qm", "global")
    _git(shared.root, "push", "-q")


def _clone(tmp_path, shared_repo) -> DataRepo:
    """Another machine's checkout of the shared repository."""
    second = tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(shared_repo[1]), str(second))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        _git(second, "config", key, value)
    return DataRepo(second)


def _local(settings: registry.Settings = LOCAL) -> None:
    with registry.locked():
        registry.save(registry.Machine(settings=settings))


def _catch_up(monkeypatch, shared: DataRepo | None) -> list[str]:
    monkeypatch.setenv(data_repo.VIEW, str(shared.root) if shared else "")
    said: list[str] = []
    Machine.catch_up_settings(SimpleNamespace(say=said.append))
    return said


@pytest.mark.usefixtures("no_base")
def test_each_setting_is_this_machine_s_else_global_s_else_recommended():
    glob = MachineValues(channel="major", sessions=6)
    got = machine_settings.resolve(registry.Settings(sessions=2, update_when_idle=False), glob)
    assert got.model_dump(include=set(machine_settings.FIELDS)) == {
        "channel": "major",
        "sessions": 2,
        "update_when_idle": False,
        "update_while_paused": True,
        "curate_after_merge": "on",
        "curate_when_idle": "on",
        "update_check_hours_owlbear": 3,
    }
    assert got.sources == dict.fromkeys(machine_settings.FIELDS, "default") | {
        "channel": "global",
        "sessions": "machine",
        "update_when_idle": "machine",
    }
    assert got.shared == glob.model_dump()
    empty = machine_settings.resolve(registry.Settings(), None)
    assert empty.sources == dict.fromkeys(machine_settings.FIELDS, "default")


@pytest.mark.usefixtures("no_base")
def test_update_check_interval_resolves_from_the_machine_then_global_then_code():
    key = "update_check_hours_owlbear"
    glob = MachineValues(update_check_hours_owlbear=6)
    got = machine_settings.resolve(registry.Settings(update_check_hours_owlbear=3), glob)
    assert (got.update_check_hours_owlbear, got.sources[key]) == (3, "machine")
    inherited = machine_settings.resolve(registry.Settings(), glob)
    assert (inherited.update_check_hours_owlbear, inherited.sources[key]) == (6, "global")
    fallback = machine_settings.resolve(registry.Settings(), MachineValues())
    assert (fallback.update_check_hours_owlbear, fallback.sources[key]) == (3, "default")


@pytest.mark.usefixtures("no_base")
def test_without_shared_settings_machine_uses_the_recommended_channel_switches_and_limit(monkeypatch):
    monkeypatch.setenv(data_repo.VIEW, "")  # no shared repository: no Global either
    assert versions.update_channel() == "minor"
    job = curation.Curation(Slots(lambda: 1), shared=lambda: None, paused=lambda: False)
    assert job.allowed("merge")
    assert job.allowed("idle")
    assert Machine._sessions(SimpleNamespace(total=4)) == 4  # noqa: SLF001
    assert Auto(SimpleNamespace(paused=False, say=lambda _line: None)).permitted()


@pytest.mark.usefixtures("no_base")
def test_startup_leaves_current_global_settings_unchanged(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    glob = GlobalLayer(machine=MachineValues.model_validate(LOCAL.model_dump()))
    _committed(shared, glob)
    head = _git(shared.root, "rev-parse", "HEAD")

    assert _catch_up(monkeypatch, shared) == []

    assert read_layer(shared.global_path, GlobalLayer) == glob
    assert _git(shared.root, "status", "--porcelain") == ""
    assert _git(shared.root, "rev-parse", "HEAD") == head
    resolved = machine_settings.current()
    assert (resolved.channel, resolved.sessions, resolved.sources["channel"]) == ("major", 3, "global")


def test_the_global_reader_refuses_unversioned_settings(shared_repo):
    shared = DataRepo(shared_repo[0])
    shared.global_path.write_text("{}")
    with pytest.raises(StoreError, match=r"unsupported format 0; restore a versioned state file"):
        read_layer(shared.global_path, GlobalLayer)


def test_without_a_shared_repository_this_machine_keeps_its_own(monkeypatch):
    _local()
    assert _catch_up(monkeypatch, None) == []
    assert registry.load().settings == LOCAL


@pytest.mark.usefixtures("no_base")
def test_startup_logs_the_unsaved_edit_of_global_and_keeps_local_settings(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(machine=MachineValues(sessions=6)))
    shared.global_path.write_text("{ not json")
    _local()

    [line] = _catch_up(monkeypatch, shared)

    assert registry.load().settings == LOCAL
    assert "not saved" in line


@pytest.mark.usefixtures("no_base")
def test_a_global_save_leaves_unrelated_staged_work_untouched(shared_repo, tmp_path):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(machine=MachineValues(sessions=3)))
    (shared.root / "elsewhere.txt").write_text("the owner's")
    _git(shared.root, "add", "elsewhere.txt")
    store = Store(tmp_path / "store", shared, "project")
    assert not store.save(
        shared.global_path,
        GlobalLayer,
        lambda layer: layer.model_copy(update={"machine": MachineValues(sessions=None)}),
        "global",
    )

    assert json.loads(_git(shared.root, "show", "HEAD:config.json"))["machine"]["sessions"] is None
    assert _git(shared.root, "status", "--porcelain") == "A  elsewhere.txt"
    assert _git(shared.root, "show", "--name-only", "--format=", "HEAD") == "config.json"


@pytest.mark.usefixtures("no_base")
def test_an_owner_edit_never_gives_way(shared_repo, tmp_path, monkeypatch):
    first = DataRepo(shared_repo[0])
    _committed(first, GlobalLayer(sessions=2))
    second = _clone(tmp_path, shared_repo)
    _committed(first, GlobalLayer(machine=MachineValues(sessions=6)))
    edited = GlobalLayer(sessions=9).model_dump_json()
    second.global_path.write_text(edited)

    [line] = _catch_up(monkeypatch, second)

    assert second.global_path.read_text() == edited
    assert "not saved" in line


@pytest.mark.usefixtures("no_base")
def test_a_failed_git_probe_keeps_head_and_reports_its_error(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(sessions=2))
    head = _git(shared.root, "rev-parse", "HEAD")
    real = DataRepo.git
    for probe in ("fetch", "status", "rev-list"):
        with monkeypatch.context() as m:
            m.setattr(DataRepo, "git", lambda self, *a, until=None, p=probe: real(self, *a, until=until)
                      if a[0] != p else subprocess.CompletedProcess(a, 128, "", "broken"))  # fmt: skip
            [line] = _catch_up(monkeypatch, shared)
        assert _git(shared.root, "rev-parse", "HEAD") == head, probe
        assert "broken" in line, probe


@pytest.mark.usefixtures("no_base")
def test_startup_reports_a_branch_without_an_upstream(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _git(shared.root, "branch", "--unset-upstream")
    [line] = _catch_up(monkeypatch, shared)
    assert "tracks no upstream" in line
    assert not shared.global_path.exists()


@pytest.mark.usefixtures("no_base")
def test_a_committed_global_deletion_stays_deleted_and_an_unsaved_deletion_stops_sync(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(sessions=3))
    shared.global_path.unlink()
    [line] = _catch_up(monkeypatch, shared)
    assert "not saved" in line
    _git(shared.root, "add", "-A")
    _git(shared.root, "commit", "-qm", "the owner deletes Global")
    _git(shared.root, "push", "-q")

    assert _catch_up(monkeypatch, shared) == []
    assert not shared.global_path.exists()


@pytest.mark.usefixtures("no_base")
def test_startup_brings_a_stale_shared_checkout_current(shared_repo, tmp_path, monkeypatch):
    first = DataRepo(shared_repo[0])
    _committed(first, GlobalLayer(sessions=2))
    second = _clone(tmp_path, shared_repo)
    _committed(first, GlobalLayer(sessions=4))

    assert _catch_up(monkeypatch, second) == []

    assert _git(second.root, "rev-parse", "HEAD") == _git(first.root, "rev-parse", "HEAD")
    assert _git(second.root, "status", "--porcelain") == ""


@pytest.mark.usefixtures("no_base")
def test_startup_leaves_an_unset_global_machine_section_unset(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(sessions=2))
    _catch_up(monkeypatch, shared)
    assert read_layer(shared.global_path, GlobalLayer).machine is None


@pytest.mark.usefixtures("no_base")
def test_an_owner_s_staged_edit_never_gives_way(shared_repo, tmp_path, monkeypatch):
    first = DataRepo(shared_repo[0])
    _committed(first, GlobalLayer(sessions=2))
    second = _clone(tmp_path, shared_repo)
    owners = GlobalLayer(sessions=7).model_dump_json()
    second.global_path.write_text(owners)
    _git(second.root, "add", "config.json")
    second.global_path.write_text(GlobalLayer(sessions=3).model_dump_json())
    _committed(first, GlobalLayer(machine=MachineValues(sessions=6)))

    [line] = _catch_up(monkeypatch, second)

    assert _git(second.root, "show", ":config.json") == owners
    assert "not saved" in line


@pytest.mark.usefixtures("no_base")
def test_an_owner_s_staged_deletion_of_global_is_never_undone(shared_repo, monkeypatch):
    shared = DataRepo(shared_repo[0])
    _committed(shared, GlobalLayer(sessions=2))
    _git(shared.root, "rm", "-q", "--cached", "config.json")

    [line] = _catch_up(monkeypatch, shared)

    assert _git(shared.root, "status", "--porcelain").splitlines() == ["D  config.json", "?? config.json"]
    assert "not saved" in line


@pytest.mark.usefixtures("no_base")
def test_every_start_takes_in_what_another_machine_changed_in_global(shared_repo, tmp_path, monkeypatch):
    first = DataRepo(shared_repo[0])
    _committed(first, GlobalLayer(machine=MachineValues(sessions=3)))
    second = _clone(tmp_path, shared_repo)
    _committed(first, GlobalLayer(machine=MachineValues(sessions=None)))

    _catch_up(monkeypatch, second)

    assert machine_settings.current().sessions == 4
