"""Historical Spotter settings still migrate before the live layer drops them."""

import json

import pytest

from owlbear_delivery_next.settings import config, migrations
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer
from owlbear_delivery_next.state_store.layers import update_layer
from owlbear_delivery_next.state_store.store import StoreError, read_layer

RECORD = dict.fromkeys(
    ("hand_off_fitness", "course_and_constraints", "outside_state_changes", "irreversible_harm"), "record"
)


def _written(tmp_path, data: dict, name: str = "config", fmt: int = 11) -> object:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"format": fmt, **data}))
    return path


@pytest.mark.parametrize(("switch", "expected"), [(True, {"switch": "on", **RECORD}), (False, {"switch": "off"})])
def test_the_watcher_switch_becomes_the_spotter_switch_and_its_role_moves(tmp_path, switch, expected):
    agent = {"model": "gpt-6-luna", "effort": "medium"}
    path = _written(tmp_path, {"watcher": switch, "agents": {"watcher": agent}})
    before = path.read_bytes()
    migrated = migrations.spotter_switched(migrations.spotter_renamed(json.loads(before)))
    assert migrated["spotter"] == expected
    assert migrated["agents"] == {"spotter": agent}
    assert "watcher" not in migrated
    layer = read_layer(path, GlobalLayer)
    assert (layer.format, layer.agents) == (config.CONFIG_FORMAT, {})
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before
    update_layer(path, GlobalLayer, lambda g: g.model_copy(update={"sessions": 2}))
    saved = json.loads(path.read_bytes())
    assert saved["sessions"] == 2
    assert "spotter" not in saved
    assert "spotter" not in saved["agents"]


def test_an_unset_watcher_switch_stays_unset_in_every_layer(tmp_path):
    for model in (GlobalLayer, MachineLayer, Layer):
        path = _written(tmp_path, {"watcher": None}, model.__name__)
        assert "spotter" not in migrations.spotter_renamed(json.loads(path.read_bytes()))
        assert "spotter" not in read_layer(path, model).model_dump()


KEPT = {"steer_share": 20, "intervention_cap": 3, "verbose": "on", "verbose_until": "2026-12-31",
        "looks": ["hand-off", "sample"], "sample_rate": 5}  # fmt: skip


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("off", {"switch": "off"}), ("learning", {"switch": "on", **RECORD}), ("live", {"switch": "on"}),
     (None, {})],
)  # fmt: skip
@pytest.mark.parametrize("model", [GlobalLayer, Layer])  # Machine's layer migrates through Layer's chain
def test_each_old_mode_migrates_in_every_layer_and_keeps_the_other_values(tmp_path, mode, expected, model):
    path = _written(tmp_path, {"spotter": {"mode": mode, **KEPT}}, model.__name__, 13)
    before = path.read_bytes()
    assert migrations.spotter_switched(json.loads(before))["spotter"] == KEPT | expected
    layer = read_layer(path, model)
    assert layer.format == config.CONFIG_FORMAT
    assert "spotter" not in layer.model_dump()
    assert path.read_bytes() == before


@pytest.mark.parametrize("mode", ["typo", "Learning", "on", False, True, ["live"]])
def test_an_unknown_mode_is_refused_never_guessed_into_a_switch(tmp_path, mode):
    path = _written(tmp_path, {"spotter": {"mode": mode, "looks": ["plan"]}}, "Layer", 13)
    with pytest.raises(StoreError, match=f"cannot be migrated to format {config.CONFIG_FORMAT}"):
        read_layer(path, Layer)


def test_a_layer_without_a_mode_or_a_spotter_migrates_unchanged(tmp_path):
    for data in ({"spotter": {"looks": ["plan"]}}, {"sessions": 2}):
        path = _written(tmp_path, data, fmt=13)
        before = path.read_bytes()
        assert migrations.spotter_switched(json.loads(before)) == {"format": 13, **data}
        layer = read_layer(path, Layer)
        assert "spotter" not in layer.model_dump()
        assert layer.sessions == data.get("sessions")
        assert path.read_bytes() == before
