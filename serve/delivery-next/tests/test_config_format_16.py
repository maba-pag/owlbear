"""Parked and unknown settings in layers and the machine registry."""

import json

import pytest

from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.settings.config import CONFIG_FORMAT, GlobalLayer, Layer, MachineLayer, MachineValues
from owlbear_delivery_next.state_store import registry
from owlbear_delivery_next.state_store.store import StoreError, read_layer


def _file(tmp_path, data: dict) -> object:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"format": CONFIG_FORMAT, **data}))
    return path


def test_current_global_keeps_project_and_machine_values_when_parked_spotter_is_ignored(tmp_path):
    machine = {"channel": "minor", "sessions": 3, "retro_after_change": "on", "enrolled_chats": ["/w"]}
    path = _file(tmp_path, {"spotter": {"switch": "on"}, "machine": machine, "sessions": 2})
    before = path.read_bytes()
    glob = read_layer(path, GlobalLayer)
    assert (glob.format, glob.sessions, glob.machine) == (23, 2, MachineValues(channel="minor", sessions=3))
    assert "spotter" not in glob.model_dump()
    assert path.read_bytes() == before


@pytest.mark.parametrize("model", [Layer, MachineLayer])
def test_a_project_or_this_machine_s_layer_reads_current_settings_without_parked_keys(tmp_path, model):
    layer = read_layer(_file(tmp_path, {"spotter": {"switch": "off"}, "sessions": 2}), model)
    assert (layer.format, layer.sessions) == (23, 2)
    assert "spotter" not in layer.model_dump()


def test_a_current_layer_naming_a_budget_is_refused(tmp_path):
    with pytest.raises(StoreError, match=r"unknown field machine\.spotter_budget"):
        read_layer(_file(tmp_path, {"machine": {"spotter_budget": 5}}), GlobalLayer)


def _machine_json(data: dict) -> None:
    path = local_home.root() / registry.MACHINE
    path.write_text(json.dumps(data))


def test_a_current_machine_file_or_a_save_naming_a_budget_is_refused():
    _machine_json({"format": 9, "settings": {"spotter_budget": 5}})
    with pytest.raises(registry.RegistryError):
        registry.load()
    with pytest.raises(ValueError, match="spotter_budget"):
        registry.Settings.model_validate({"spotter_budget": 5})
    _machine_json({"format": 9, "settings": {"retro_run_credit_limit": 3, "update_when_idle": True}})
    assert registry.load().settings == registry.Settings(update_when_idle=True)
