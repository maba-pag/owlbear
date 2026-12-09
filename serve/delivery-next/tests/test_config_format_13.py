"""Config format 13 and on: format 12 Spotter layers, the preferences and the Spotter's switch meet in one chain."""

import json

import pytest

from owlbear_delivery_next.settings import migrations
from owlbear_delivery_next.settings.config import Layer
from owlbear_delivery_next.state_store.store import StoreError, read_layer


def _written(tmp_path, data: dict, fmt: int) -> object:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"format": fmt, **data}))
    return path


def test_a_published_format_12_layer_keeps_its_spotter_values_and_starts_without_preferences(tmp_path):
    spotter = {"mode": "learning", "steer_share": 20, "intervention_cap": 3, "verbose": "off", "looks": ["hand-off"]}
    agents = {"spotter": {"model": "gpt-6-luna", "effort": "medium"}}
    path = _written(tmp_path, {"spotter": spotter, "agents": agents}, 12)
    before = path.read_bytes()
    migrated = migrations.spotter_switched(migrations.prefs_added(json.loads(before)))
    assert (migrated["spotter"]["switch"], migrated["spotter"]["hand_off_fitness"]) == ("on", "record")
    assert (migrated["spotter"]["steer_share"], migrated["spotter"]["intervention_cap"]) == (20, 3)
    assert migrated["agents"] == agents
    layer = read_layer(path, Layer)
    assert (layer.format, layer.prefs, layer.agents) == (23, None, {})
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before


def test_a_format_11_watcher_layer_gets_the_spotter_and_the_preferences_slot(tmp_path):
    agent = {"model": "gpt-6-luna", "effort": "low"}
    path = _written(tmp_path, {"watcher": False, "agents": {"watcher": agent}}, 11)
    before = path.read_bytes()
    migrated = migrations.spotter_switched(migrations.spotter_renamed(json.loads(before)))
    assert migrated["spotter"] == {"switch": "off"}
    assert migrated["agents"] == {"spotter": agent}
    layer = read_layer(path, Layer)
    assert (layer.format, layer.prefs, layer.agents) == (23, None, {})
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before


def test_an_existing_format_13_layer_keeps_its_preferences_and_its_mode_becomes_the_switch(tmp_path):
    prefs = {"merge_method": "squash", "delete_remote_branch": False}
    path = _written(tmp_path, {"prefs": prefs, "spotter": {"mode": "off"}}, 13)
    before = path.read_bytes()
    assert migrations.spotter_switched(json.loads(before))["spotter"] == {"switch": "off"}
    layer = read_layer(path, Layer)
    assert layer.format == 23
    assert layer.prefs is not None
    assert layer.prefs.merge_method == "squash"
    assert layer.prefs.delete_remote_branch is False
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before


@pytest.mark.parametrize("fmt", [14.5, 15.0, True, "15", "abc"])  # "abc" is malformed today: the same refusal
def test_a_config_layer_whose_format_is_not_an_integer_is_unreadable_and_kept(tmp_path, fmt):
    path = _written(tmp_path, {"spotter": {"mode": "off"}}, fmt)
    before = path.read_bytes()
    with pytest.raises(StoreError, match="state of config is unreadable"):
        read_layer(path, Layer)
    assert path.read_bytes() == before
