"""The memory values: Global overrides over the recommendations used by Delivery and Memory."""

import json

import pytest
from pydantic import ValidationError

from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import (
    GlobalLayer,
    Layer,
    MachineLayer,
    MemoryValues,
    resolve,
)
from owlbear_delivery_next.state_store.store import read_layer

NAMES = tuple(MemoryValues.model_fields)
TODAYS = {
    "outstanding_boost": 0.1,
    "purge_days": 30,
    "preflight_cap": 5,
    "preflight_budget": 2000,
}


def test_four_global_values_resolve_independently_of_the_separate_curator_threshold():
    assert set(NAMES) == set(TODAYS)
    assert "curator_threshold" in GlobalLayer.model_fields
    assert "curator_threshold" not in MemoryValues.model_fields
    eff = resolve(GlobalLayer(memory=MemoryValues(purge_days=7)), Layer())
    assert eff.memory.purge_days == 7
    assert eff.sources["memory.purge_days"] == "global"
    assert eff.memory.preflight_cap == 5  # the tests' layer under Global holds today's values
    assert eff.sources["memory.preflight_cap"] == "default"


@pytest.mark.parametrize("model", [Layer, MachineLayer])
def test_the_memory_values_are_global_only(model):
    with pytest.raises(ValidationError):
        model.model_validate({"memory": {"purge_days": 7}})


@pytest.mark.parametrize(
    ("name", "value", "ok"),
    [
        ("outstanding_boost", 0, True), ("outstanding_boost", 0.25, True), ("outstanding_boost", -0.1, False),
        ("outstanding_boost", float("nan"), False), ("outstanding_boost", float("inf"), False),
        ("outstanding_boost", "0.1", False), ("outstanding_boost", True, False),
        ("purge_days", 0, True), ("purge_days", 3650, True), ("purge_days", 3651, False), ("purge_days", -1, False),
        ("preflight_cap", 1, True), ("preflight_cap", 0, False),
        ("preflight_budget", 1, True), ("preflight_budget", 0, False),
    ],
)  # fmt: skip
def test_each_memory_value_keeps_to_its_bounds(name, value, ok):
    if ok:
        assert getattr(MemoryValues.model_validate({name: value}), name) == value
    else:
        with pytest.raises(ValidationError):
            MemoryValues.model_validate({name: value})


def test_reading_global_then_partial_and_complete_values_never_rewrites_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE", None)
    path = tmp_path / "config.json"
    original = json.dumps({"format": config.CONFIG_FORMAT, "curator_threshold": 90, "sessions": 2}).encode()
    path.write_bytes(original)
    glob = read_layer(path, GlobalLayer)
    eff = resolve(glob, Layer())
    assert (glob.format, glob.memory, glob.curator_threshold, glob.sessions) == (23, None, 90, 2)
    assert (eff.curator_threshold, eff.sessions) == (90, 2)
    assert eff.memory.model_dump() == (TODAYS | {"preflight_budget": 8000})
    assert {eff.sources[f"memory.{n}"] for n in NAMES} == {"default"}
    assert path.read_bytes() == original

    empty = resolve(None, Layer())
    assert empty.memory == eff.memory

    some = resolve(GlobalLayer(memory=MemoryValues(purge_days=0)), Layer())
    assert some.sources["memory.purge_days"] == "global"
    assert some.sources["memory.preflight_cap"] == "default"
    assert some.model_dump()["memory"]["purge_days"] == 0
    assert some.model_dump()["memory"]["preflight_cap"] == 5
    eff = resolve(GlobalLayer(memory=MemoryValues.model_validate(TODAYS)), Layer())
    assert eff.memory.model_dump() == TODAYS
    assert {eff.sources[f"memory.{n}"] for n in NAMES} == {"global"}
    assert path.read_bytes() == original
