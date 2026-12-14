"""Parked and unknown settings in layers and the machine registry."""

import json

import pytest

from owlbear_delivery_next.settings.config import CONFIG_FORMAT, GlobalLayer, Layer, MachineValues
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


def test_a_project_layer_reads_current_settings_without_parked_keys(tmp_path):
    layer = read_layer(_file(tmp_path, {"spotter": {"switch": "off"}, "sessions": 2}), Layer)
    assert (layer.format, layer.sessions) == (23, 2)
    assert "spotter" not in layer.model_dump()


def test_a_current_layer_naming_a_budget_is_refused(tmp_path):
    with pytest.raises(StoreError, match=r"unknown field machine\.spotter_budget"):
        read_layer(_file(tmp_path, {"machine": {"spotter_budget": 5}}), GlobalLayer)
