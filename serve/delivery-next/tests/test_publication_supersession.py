"""A later settings save publishes the owner's current layer after a rejected push."""

import subprocess
from pathlib import Path

from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.settings.config import Layer
from owlbear_delivery_next.state_store.store import Store

from .test_config_pending_supersede import refuse_config_once

SHARED_CONFIG = "shop-site/config.json"


def clone(remote: Path, where: Path, name: str) -> Store:
    subprocess.run(  # noqa: S603 - Fixture Git clone argv with remote/where operands; no shell.
        [resolve_git_executable(), "clone", "-q", str(remote), str(where)], check=True, capture_output=True
    )
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        subprocess.run(  # noqa: S603 - Fixture Git config argv with key/value/where operands; no shell.
            [resolve_git_executable(), "-C", str(where), "config", key, value], check=True
        )
    return Store(where.parent / f"{name}-store", DataRepo(where), "shop-site")


def remote_bytes(remote: Path, rel: str) -> bytes:
    """Return empty only for an absent path in a successfully read remote tree."""

    def read(*args):
        return subprocess.run(  # noqa: S603 - Resolved Git runs fixture-owned ls-tree/show queries on its bare remote.
            [resolve_git_executable(), f"--git-dir={remote}", *args],
            check=True,
            capture_output=True,
        ).stdout

    if not read("ls-tree", "-z", "main", "--", rel):
        return b""
    return read("show", f"main:{rel}")


def widths(value: int):
    def change(cur: Layer) -> Layer:
        return cur.model_copy(update={"widths": [value]})

    return change


def test_a_later_settings_save_pushes_the_owners_current_layer(shared_repo, tmp_path, monkeypatch):
    root, remote = shared_repo
    owner = Store(tmp_path / "a-store", DataRepo(root), "shop-site")
    refuse_config_once(monkeypatch, owner)
    assert "saved and committed" in owner.save(owner.config_path, Layer, widths(1600), "first edit")
    assert "1 commit(s) not pushed" in owner.shared.pending()
    other = clone(remote, tmp_path / "b", "b")
    assert not other.config_path.exists()
    assert not remote_bytes(remote, SHARED_CONFIG)

    assert owner.save(owner.config_path, Layer, widths(1700), "second edit") == ""
    assert owner.shared.pending() == ""
    assert other.shared.pull() == ""
    assert other.read_config().widths == [1700]
    assert other.config_path.read_bytes() == remote_bytes(remote, SHARED_CONFIG) == owner.config_path.read_bytes()
