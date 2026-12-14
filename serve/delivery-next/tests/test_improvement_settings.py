"""Current settings files can still contain keys from the parked improvement subsystem."""

import json

from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import GlobalLayer, Layer
from owlbear_delivery_next.state_store.layers import update_layer
from owlbear_delivery_next.state_store.store import read_layer


def _written(tmp_path, data: dict) -> object:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"format": config.CONFIG_FORMAT, **data}))
    return path


def test_a_global_save_drops_parked_spotter_settings_and_role(tmp_path):
    agent = {"model": "gpt-6-luna", "effort": "medium"}
    path = _written(tmp_path, {"spotter": {"switch": "on"}, "agents": {"spotter": agent}})
    before = path.read_bytes()
    layer = read_layer(path, GlobalLayer)
    assert (layer.format, layer.agents) == (config.CONFIG_FORMAT, {})
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before
    update_layer(path, GlobalLayer, lambda g: g.model_copy(update={"sessions": 2}))
    saved = json.loads(path.read_bytes())
    assert saved["sessions"] == 2
    assert "spotter" not in saved
    assert "spotter" not in saved["agents"]


def test_a_parked_spotter_without_a_mode_is_ignored_without_rewriting(tmp_path):
    path = _written(tmp_path, {"spotter": {"looks": ["plan"]}})
    before = path.read_bytes()
    layer = read_layer(path, Layer)
    assert "spotter" not in layer.model_dump()
    assert layer.sessions is None
    assert path.read_bytes() == before
