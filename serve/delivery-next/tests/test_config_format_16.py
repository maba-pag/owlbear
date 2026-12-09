"""Historical daily-budget migrations and parked settings in layers and the machine registry."""

import json

import pytest

from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.settings import migrations
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer, MachineValues
from owlbear_delivery_next.state_store import registry
from owlbear_delivery_next.state_store.store import StoreError, read_layer

LIMITS = {"look": 0.75, "retro": 20.0, "replay": 90.0}
SPOTTER = {"switch": "on", "steer_share": 0, "intervention_cap": 2, "verbose": "off", "looks": ["hand-off"],
           "hand_off_fitness": "record", "course_and_constraints": "record", "outside_state_changes": "record",
           "irreversible_harm": "record"}  # fmt: skip
MACHINE = {"channel": "minor", "sessions": 3, "spotter_budget": 50, "retro_budget": 20, "retro_verbose_cap": 5,
           "retro_after_change": "on", "enrolled_chats": ["/w"]}  # fmt: skip


def _file(tmp_path, data: dict) -> object:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


def test_a_format_15_global_drops_its_budgets_keeping_other_live_values(tmp_path):
    path = _file(tmp_path, {"format": 15, "spotter": SPOTTER, "machine": MACHINE, "sessions": 2})
    before = path.read_bytes()
    moved = migrations.daily_budgets_dropped(json.loads(before))
    assert moved["machine"] == {k: v for k, v in MACHINE.items() if k not in migrations.DAILY}
    assert moved["spotter"] == SPOTTER
    glob = read_layer(path, GlobalLayer)
    assert (glob.format, glob.sessions, glob.machine) == (23, 2, MachineValues(channel="minor", sessions=3))
    assert "spotter" not in glob.model_dump()
    assert path.read_bytes() == before


@pytest.mark.parametrize("sections", [{"machine": []}, {"machine": 0}])
def test_a_section_that_is_neither_a_mapping_nor_null_is_refused_never_replaced(tmp_path, sections):
    with pytest.raises(StoreError, match="cannot be migrated"):
        read_layer(_file(tmp_path, {"format": 15, **sections}), GlobalLayer)


def test_an_older_global_loads_through_the_whole_chain(tmp_path):
    raw = {"format": 13, "spotter": {"mode": "learning"}, "machine": MACHINE, "sessions": 2}
    assert migrations.spotter_switched(json.loads(json.dumps(raw)))["spotter"]["hand_off_fitness"] == "record"
    glob = read_layer(_file(tmp_path, raw), GlobalLayer)
    assert (glob.format, glob.sessions, glob.machine.sessions) == (23, 2, 3)
    assert "spotter" not in glob.model_dump()


@pytest.mark.parametrize("model", [Layer, MachineLayer])
def test_a_project_or_this_machine_s_layer_reads_old_settings_without_parked_keys(tmp_path, model):
    layer = read_layer(_file(tmp_path, {"format": 15, "spotter": {"switch": "off"}, "sessions": 2}), model)
    assert (layer.format, layer.sessions) == (23, 2)
    assert "spotter" not in layer.model_dump()


@pytest.mark.parametrize("bad", [-1, 1.5, "5", True, None])
def test_a_budget_the_format_never_allowed_is_refused_not_dropped(tmp_path, bad):
    path = _file(tmp_path, {"format": 15, "machine": {"retro_budget": bad}})
    if bad is None:
        assert read_layer(path, GlobalLayer).machine == MachineValues()  # null was allowed: dropped
        return
    with pytest.raises(StoreError, match="cannot be migrated"):
        read_layer(path, GlobalLayer)


@pytest.mark.parametrize(
    ("fmt", "said"),
    [(16, r"cannot be migrated to format 23"), (23, r"unknown field machine\.spotter_budget")],
)  # a format-16 layer is migrated first, so its refusal says so; the current format names the field
def test_a_format_16_or_later_layer_naming_a_budget_is_refused(tmp_path, fmt, said):
    with pytest.raises(StoreError, match=said):
        read_layer(_file(tmp_path, {"format": fmt, "machine": {"spotter_budget": 5}}), GlobalLayer)


def _machine_json(data: dict) -> None:
    path = local_home.root() / registry.MACHINE
    path.write_text(json.dumps(data))


@pytest.mark.parametrize("legacy", [5, "5", 5.0, True, None])
def test_a_format_7_machine_drops_its_budgets_from_its_settings_and_a_move_s_kept_values(legacy):
    budgets = dict.fromkeys(migrations.DAILY, legacy)
    _machine_json(
        {
            "format": 7,
            "settings": {"sessions": 2, "retro_after_change": "on", **budgets},
            "settings_moving": {"channel": "major", **budgets},
        }
    )
    machine = registry.load()
    assert (machine.settings, machine.settings_moving) == (registry.Settings(sessions=2),
                                                           registry.Settings(channel="major"))  # fmt: skip
    with registry.locked():
        registry.save(machine)
    assert json.loads((local_home.root() / registry.MACHINE).read_text())["format"] == 9


@pytest.mark.parametrize("bad", [-1, 1.5, "x"])
def test_a_format_7_budget_that_format_never_allowed_is_refused(bad):
    _machine_json({"format": 7, "settings": {"retro_budget": bad}})
    with pytest.raises(registry.RegistryError):
        registry.load()


def test_a_format_8_machine_or_a_save_naming_a_budget_is_refused():
    _machine_json({"format": 8, "settings": {"spotter_budget": 5}})
    with pytest.raises(registry.RegistryError):
        registry.load()
    with pytest.raises(ValueError, match="spotter_budget"):
        registry.Settings.model_validate({"spotter_budget": 5})
    _machine_json({"format": 8, "settings": {"retro_run_credit_limit": 3, "update_when_idle": True}})
    assert registry.load().settings == registry.Settings(update_when_idle=True)
