"""Preferences resolve across layers without code defaults."""

import pytest

from owlbear_delivery_next.github.provider import MergeMethod
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer, Prefs, SettingsUnset, resolve


@pytest.fixture
def no_base(monkeypatch):
    monkeypatch.setattr(config, "BASE", None)


@pytest.mark.usefixtures("no_base")
def test_unset_preferences_are_listed_and_refused_never_filled_from_code():
    empty = resolve(None, Layer())
    assert empty.prefs == Prefs()
    assert {f"prefs.{k}" for k in Prefs.model_fields} <= set(empty.missing)
    with pytest.raises(SettingsUnset, match=r"prefs\.merge_method"):
        empty.need("prefs.merge_method")


@pytest.mark.usefixtures("no_base")
def test_project_over_machine_over_global_per_preference():
    glob = GlobalLayer(prefs=Prefs(merge_method=MergeMethod.REBASE, ci_poll_seconds=30, ask_before_merge=False))
    here = MachineLayer(prefs=Prefs(ci_poll_seconds=45))
    project = Layer(prefs=Prefs(merge_method=MergeMethod.SQUASH))
    out = resolve(glob, project, here)
    assert out.prefs == Prefs(
        merge_method=MergeMethod.SQUASH, ci_poll_seconds=45, ask_before_merge=False, delete_remote_branch=None
    )
    assert out.sources["prefs.merge_method"] == "project"
    assert out.sources["prefs.ci_poll_seconds"] == "machine"
    assert out.sources["prefs.ask_before_merge"] == "global"
    assert "prefs.delete_remote_branch" in out.missing
    assert "prefs.ci_poll_seconds" not in out.missing
