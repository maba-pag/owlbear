"""Stored preferences, parked Spotter settings and the settings format gate."""

import json
import re

import pytest

from owlbear_delivery_next.settings.config import CONFIG_FORMAT, Layer
from owlbear_delivery_next.state_store.store import StoreError, read_layer


def _written(tmp_path, data: dict, fmt: int) -> object:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"format": fmt, **data}))
    return path


def test_current_preferences_remain_when_parked_spotter_settings_are_ignored(tmp_path):
    prefs = {"merge_method": "squash", "delete_remote_branch": False}
    path = _written(tmp_path, {"prefs": prefs, "spotter": {"mode": "off"}}, CONFIG_FORMAT)
    before = path.read_bytes()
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
    with pytest.raises(StoreError, match=re.escape(f"state of {path} is unreadable")):
        read_layer(path, Layer)
    assert path.read_bytes() == before
