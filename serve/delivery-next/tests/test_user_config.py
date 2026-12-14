"""The layered user-config switches and GitHub account."""

import json

import pytest

from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer, resolve
from owlbear_delivery_next.state_store.store import StoreError, read_layer

KEYS = ("load_user_instructions", "load_user_skills", "load_user_memory")


@pytest.fixture
def no_base(monkeypatch):
    monkeypatch.setattr(config, "BASE", None)


@pytest.mark.usefixtures("no_base")
def test_switches_without_an_override_are_off():
    got = resolve(None, Layer())
    assert [getattr(got, key) for key in KEYS] == [False, False, False]
    assert {got.sources[key] for key in KEYS} == {"default"}


@pytest.mark.usefixtures("no_base")
@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize(
    ("layers", "value", "source"),  # each layer's value: Global, this machine, the project; None inherits
    [
        ((False, None, None), False, "global"),
        ((True, None, None), True, "global"),
        ((False, True, None), True, "machine"),
        ((True, False, None), False, "machine"),
        ((False, True, False), False, "project"),
        ((False, None, True), True, "project"),
        ((None, None, True), True, "project"),
        ((None, False, None), False, "machine"),
    ],
)
def test_each_layer_sets_or_inherits_and_the_project_wins(key, layers, value, source):
    glob, machine, project = layers
    got = resolve(GlobalLayer(**{key: glob}), Layer(**{key: project}), MachineLayer(**{key: machine}))
    assert (getattr(got, key), got.sources[key]) == (value, source)
    assert got.model_dump()[key] is value


def test_a_layer_keeps_its_boolean_switches_and_leaves_memory_unset(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"format": config.CONFIG_FORMAT, "load_user_instructions": True, "load_user_skills": False})
    )
    for model in (Layer, MachineLayer, GlobalLayer):
        layer = read_layer(path, model)
        assert layer.format == config.CONFIG_FORMAT
        assert [getattr(layer, key) for key in KEYS] == [True, False, None]
    path.write_text(json.dumps({"format": config.CONFIG_FORMAT, "load_user_skills": "yes"}))
    with pytest.raises(StoreError):
        read_layer(path, Layer)


@pytest.mark.usefixtures("no_base")
def test_the_github_account_falls_back_to_repository_owner_and_the_project_wins():
    got = resolve(None, Layer())
    assert (got.github_account, got.sources["github_account"]) == ("repository-owner", "default")
    got = resolve(GlobalLayer(github_account="repository-owner"), Layer(), MachineLayer(github_account="maba-pag"))
    assert (got.github_account, got.sources["github_account"]) == ("maba-pag", "machine")
    got = resolve(GlobalLayer(github_account="repository-owner"), Layer(github_account="boecht"), MachineLayer())
    assert (got.github_account, got.sources["github_account"], got.model_dump()["github_account"]) == (
        "boecht", "project", "boecht"
    )  # fmt: skip


@pytest.mark.parametrize("value", ["", "-boecht", "boecht!", "a" * 40, "maba pag", "Repository-Owner "])
def test_a_github_account_that_is_neither_a_login_nor_the_rule_is_refused(tmp_path, value):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"format": config.CONFIG_FORMAT, "github_account": value}))
    with pytest.raises(StoreError):
        read_layer(path, Layer)
