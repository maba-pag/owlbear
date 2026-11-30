"""The project's Delivery database (TD-265)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from owlbear_delivery_next.change_contracts.inbox import IntentItem
from owlbear_delivery_next.change_contracts.models import Change
from owlbear_delivery_next.state_store import database
from owlbear_delivery_next.state_store.database import StoreError
from owlbear_delivery_next.state_store.store import Store

NOW = datetime(2026, 10, 18, 12, tzinfo=UTC)
WRITER = """
import sys
from pathlib import Path
from owlbear_delivery_next.change_contracts.models import Change
from owlbear_delivery_next.state_store.store import Store
store = Store(Path(sys.argv[1]))
with store.lock("c2") as lock:
    for n in range(60):
        store.write(lock, Change(slug="c2", profile_version=n))
        store.log(lock, "c2", {"event": "wrote", "n": n})
"""


def test_a_runner_and_the_host_write_at_once(tmp_path) -> None:
    store = Store(tmp_path)
    with store.lock("c1") as lock:
        store.write(lock, Change(slug="c1"))
    runner = subprocess.Popen([sys.executable, "-c", WRITER, str(tmp_path)])  # noqa: S603
    for n in range(60):
        store.put_inbox("c1", IntentItem(at=NOW, intent="pause" if n % 2 else "resume"))
        with store.lock("c1") as lock:
            store.log(lock, "c1", {"event": "host", "n": n})
    assert runner.wait(60) == 0
    assert (store.read("c2").profile_version, len(store.events("c2")), len(store.events("c1"))) == (59, 60, 60)
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone() == (60,)


@pytest.mark.parametrize("operation", ["read", "write"])
def test_a_failed_read_or_write_says_the_database_error_whole(tmp_path, operation) -> None:
    store = Store(tmp_path)
    store.slugs()
    with pytest.raises(StoreError) as refused, getattr(store.db, operation)() as db:
        db.execute("SELECT * FROM not_a_table")
    cause = refused.value.__cause__
    assert isinstance(cause, sqlite3.OperationalError)
    assert str(refused.value) == f"the Delivery database failed: OperationalError: {cause}"


def test_a_fold_whose_barrier_waits_does_not_hold_another_changes_write(tmp_path) -> None:
    store = Store(tmp_path)
    for slug in ("c1", "c2"):
        with store.lock(slug) as lock:
            store.write(lock, Change(slug=slug))
    entered, release = threading.Event(), threading.Event()

    def barrier(_before, after):
        entered.set()
        release.wait(10)
        return after

    def fold() -> None:
        with store.lock("c1") as lock:
            store.fold(lock, "c1", NOW, leave=barrier)

    folding = threading.Thread(target=fold)
    folding.start()
    assert entered.wait(10)
    try:
        writer = Store(tmp_path)  # another connection, as the runner's or a route's
        with writer.lock("c2") as lock:
            writer.write(lock, Change(slug="c2", profile_version=3))
        assert writer.read("c2").profile_version == 3
    finally:
        release.set()
        folding.join(10)


def test_a_store_on_a_network_disk_is_refused_before_anything_is_written(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(database, "_local_devices", set())
    monkeypatch.setattr(database.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(StoreError, match="not on a local disk"):
        Store(tmp_path / "fresh").slugs()
    assert not (tmp_path / "fresh" / database.DB).exists()
