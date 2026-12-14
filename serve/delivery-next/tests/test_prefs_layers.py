"""Preferences resolve across saved layers and code recommendations."""

import pytest

from owlbear_delivery_next.github.provider import MergeMethod
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer, Prefs, resolve


@pytest.fixture
def no_base(monkeypatch):
    monkeypatch.setattr(config, "BASE", None)


@pytest.mark.usefixtures("no_base")
def test_preferences_without_overrides_resolve_from_code():
    empty = resolve(None, Layer())
    assert empty.prefs == Prefs(
        merge_method=MergeMethod.SQUASH,
        ci_poll_seconds=20,
        ask_before_merge=False,
        delete_remote_branch=False,
        ci_start_window_seconds=300,
    )
    assert {empty.sources[f"prefs.{k}"] for k in Prefs.model_fields} == {"default"}


@pytest.mark.usefixtures("no_base")
def test_project_over_machine_over_global_per_preference():
    glob = GlobalLayer(prefs=Prefs(merge_method=MergeMethod.REBASE, ci_poll_seconds=30, ask_before_merge=False))
    here = MachineLayer(prefs=Prefs(ci_poll_seconds=45))
    project = Layer(prefs=Prefs(merge_method=MergeMethod.SQUASH))
    out = resolve(glob, project, here)
    assert out.prefs == Prefs(
        merge_method=MergeMethod.SQUASH,
        ci_poll_seconds=45,
        ask_before_merge=False,
        delete_remote_branch=False,
        ci_start_window_seconds=300,
    )
    assert out.sources["prefs.merge_method"] == "project"
    assert out.sources["prefs.ci_poll_seconds"] == "machine"
    assert out.sources["prefs.ask_before_merge"] == "global"
    assert out.sources["prefs.delete_remote_branch"] == "default"
    assert out.sources["prefs.ci_start_window_seconds"] == "default"
