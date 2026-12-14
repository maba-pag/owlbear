"""Preferences and role overrides through the real settings readers and writers."""

import json
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.commands import cli
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github.provider import MergeMethod
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.settings import migrations, profile, roles
from owlbear_delivery_next.settings.config import CONFIG_FORMAT, Layer, Prefs
from owlbear_delivery_next.state_store.store import (
    FormatTooNewError,
    Store,
    _parse,
    read_layer,
    update_layer,
)


@pytest.mark.parametrize("method", list(MergeMethod))
def test_every_merge_method_round_trips_through_the_real_writer_and_reader(tmp_path, method):
    path = tmp_path / "config.json"
    update_layer(path, Layer, lambda cur: cur.model_copy(update={"prefs": Prefs(merge_method=method)}))
    assert read_layer(path, Layer).prefs.merge_method is method


def test_a_command_line_role_override_publishes_and_a_fresh_clone_reads_it(shared_repo, tmp_path, monkeypatch):
    root, remote = shared_repo
    monkeypatch.setattr(cli.profile, "detect", lambda _r, _g, prev: prev or Profile())
    monkeypatch.setattr(cli.profile, "provider", lambda *_a: SimpleNamespace())
    store = Store(tmp_path / "store", DataRepo(root), "shop-site")
    out = cli.show_profile(store, tmp_path, [], [roles.parse("builder=m-cli:low")])
    assert "Notice:" not in out
    clone = tmp_path / "fresh"
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with clone/remote operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(remote), str(clone)], check=True, capture_output=True
    )
    fresh = Store(tmp_path / "fresh-store", DataRepo(clone), "shop-site")
    assert fresh.read_config().agents["builder"].model == "m-cli"


def test_the_profile_command_refuses_a_moved_preference_cleanly_and_records_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.profile, "detect", lambda _r, _g, prev: prev or Profile())
    monkeypatch.setattr(cli.profile, "provider", lambda *_a: SimpleNamespace())
    store = Store(tmp_path)
    args = SimpleNamespace(command="profile", runtime=None, repo=tmp_path, confirm=[(profile.POLL, "99")], role=None)
    assert cli.report(store, args) == 1
    assert "Settings page" in capsys.readouterr().err
    with pytest.raises(ValueError, match="Settings page"):
        cli.show_profile(store, tmp_path, [(profile.POLL, "99")])
    with pytest.raises(ValueError, match="Settings page"):
        profile.confirm(Profile(), profile.WINDOW, "30", datetime.now(UTC))
    assert store.read_profile() is None


@pytest.mark.parametrize(
    ("model", "producer", "reader", "forward"),
    [
        (Layer, 24, 23, migrations.CONFIG),
        (Layer, 23, 22, migrations.CONFIG),
        (Profile, 6, 5, migrations.PROFILE),
        (Profile, 5, 4, migrations.PROFILE),
    ],
    ids=["config-24-reader-23", "config-23-reader-22", "profile-6-reader-5", "profile-5-reader-4"],
)
def test_newer_config_or_profile_payload_is_refused_by_version_gate(model, producer, reader, forward):
    data = Layer(prefs=Prefs(ci_poll_seconds=20)) if model is Layer else Profile()
    raw = data.model_copy(update={"format": producer}).model_dump_json()
    with pytest.raises(FormatTooNewError):
        _parse(raw, model.__name__, model, reader, forward)


def test_an_older_settings_file_keeps_its_data_when_it_migrates_forward():
    old = json.dumps({"format": CONFIG_FORMAT - 1, "widths": [1280, 1600]})
    got = _parse(old, "config", Layer, CONFIG_FORMAT, migrations.CONFIG)
    assert got.format == CONFIG_FORMAT
    assert got.widths == [1280, 1600]
    assert got.prefs is None
