"""Memory curation starts no run for a folder whose settings cannot be read.

The shared repository, its settings layers, this machine's settings and the slots are real; only the curator session
(``Curation(run=…)``) is recorded instead of started.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest
from owlbear_memory import MemoryCategory, MemoryEngine

from owlbear_delivery_next.change_contracts.memory_curation_tools import MemoryCurationResult
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.local_system.slots import Slots
from owlbear_delivery_next.machine_host import curation, curation_snapshots
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings.config import Layer, Prefs
from owlbear_delivery_next.state_store import work_block
from owlbear_delivery_next.state_store.curation_runs import FolderRun
from owlbear_delivery_next.state_store.store import update_layer

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("default_curation_source")
HELD = "a-change"


def unread(path: Path) -> str:
    return f"settings can't be read: state of {path} is unreadable: JSONDecodeError:"


def _pending(shared: DataRepo, folder: str, title: str) -> None:
    MemoryEngine(shared.root / folder / "memory").save(
        title=title, content=f"{title}: what to know", categories=[MemoryCategory.PROCESS], confidence=0.8,
        source_agent="builder", scope_agents=[],
    )  # fmt: skip


def _poll(shared: DataRepo, folder: str, seconds: int) -> None:
    prefs = Prefs(ci_poll_seconds=seconds)
    update_layer(shared.project_path(folder), Layer, lambda la: la.model_copy(update={"prefs": prefs}))


def _row(job: curation.Curation, folder: str) -> FolderRun:
    return job.load().folders[folder]


def _drained(job: curation.Curation) -> None:
    if w := job.worker:
        w.join(10)
        assert not w.is_alive(), "the curation queue did not drain"


class Curator:
    """The curator runtime: records each folder it is started for and judges nothing."""

    def __init__(self) -> None:
        self.folders: list[str] = []

    def __call__(self, cfg) -> Run:
        self.folders.append(cfg.memory.parent.name)
        return Run(cfg.session_id, ending="result", payload=MemoryCurationResult(summary="ok", entries=[]),
                   termination=Termination(confirmed=True))  # fmt: skip


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    """Two memory folders whose curation can start."""
    repo = DataRepo(shared_repo[0])
    for folder in ("a", "b"):
        (repo.root / folder / "memory").mkdir(parents=True)
    return repo


def test_only_the_unblocked_folder_curates_until_the_other_s_settings_can_be_read(shared) -> None:
    curator = Curator()
    job = curation.Curation(Slots(lambda: 1), shared=lambda: shared, run=curator)
    _poll(shared, "a", 20)  # both may run: each gets a finished run that saw its entry
    for folder in ("a", "b"):
        _pending(shared, folder, "First lesson")
    job.start(curation.ALL)
    _drained(job)
    seen = _row(job, "a").seen
    assert (sorted(curator.folders), len(seen)) == (["a", "b"], 1)

    path = shared.project_path("a")
    before = path.read_bytes()
    path.write_text("{not json")
    for folder in ("a", "b"):
        _pending(shared, folder, "Second lesson")
    assert job.nudge(None, "idle") == ["a", "b"]  # both due; A is refused at its turn
    _drained(job)
    job.start("a")
    _drained(job)
    job.start(curation.ALL)
    _drained(job)
    a = _row(job, "a")
    assert curator.folders == ["a", "b", "b", "b"]
    assert (a.state, a.seen, a.ended_at) == ("failed", seen, a.started_at)
    assert a.reason.startswith(unread(path))
    assert job.due("a")
    listed = {f["folder"]: f for f in job.read()["folders"]}
    assert (listed["a"]["blocked"], listed["b"]["blocked"]) == (a.reason, "")
    assert all(f["unset"] == [] for f in listed.values())  # the open v2.57 page still polls this field
    assert (curation_snapshots.refused(a), curation.legacy_uncertain(a)) == (True, False)
    after_restart = Curator()
    restarted = curation.Curation(Slots(lambda: 1), shared=lambda: shared, run=after_restart)
    assert (_row(restarted, "a").reason, restarted.lingering()) == (a.reason, False)
    restarted.start("b")
    _drained(restarted)
    assert after_restart.folders == ["b"]

    (shared.root / "c" / "memory").mkdir(parents=True)
    assert shared.project_path("a").exists()
    assert not shared.project_path("c").exists()
    for folder in ("a", "c"):
        _pending(shared, folder, "First lesson")
    job.start("a")
    job.start("c")
    _drained(job)
    blocked = {f["folder"]: f["blocked"] for f in job.read()["folders"]}
    assert (curator.folders[-1], _row(job, "c").state, blocked["a"], blocked["c"]) == ("c", "done", a.reason, "")

    path.write_bytes(before)
    assert job.queue == []  # A's refused request has left; no manual request waits
    assert job.nudge(None, "idle") == ["a"]
    _drained(job)
    assert (curator.folders[-1], _row(job, "a").state) == ("a", "done")


def test_a_layer_becoming_unreadable_while_waiting_refuses_curation_at_the_grant(shared, monkeypatch) -> None:
    slots, curator = Slots(lambda: 1), Curator()
    assert slots.take(HELD, "a-step", 1, 1) == 1  # a project's step holds the only slot
    waiting, take = threading.Event(), slots.take

    def observe(*args, **kwargs):
        granted = take(*args, **kwargs)
        if not granted:
            waiting.set()
        return granted

    monkeypatch.setattr(slots, "take", observe)
    job = curation.Curation(slots, shared=lambda: shared, run=curator)
    job.start("b")
    assert waiting.wait(5)
    shared.project_path("b").write_text("{not json")
    slots.give(HELD, "a-step")
    _drained(job)
    b = _row(job, "b")
    assert (curator.folders, b.state) == ([], "failed")
    assert b.reason.startswith(unread(shared.project_path("b")))
    assert slots.take(HELD, "after", 1, 1) == 1  # the refusal gave the slot back


def test_an_unreadable_global_refuses_every_folder_and_keeps_what_the_last_run_saw(shared) -> None:
    curator = Curator()
    job = curation.Curation(Slots(lambda: 1), shared=lambda: shared, run=curator)
    _pending(shared, "b", "First lesson")
    job.start("b")
    _drained(job)
    seen = _row(job, "b").seen
    assert len(seen) == 1

    shared.global_path.write_text("{not json")
    job.start("b")
    _drained(job)
    b = _row(job, "b")
    assert curator.folders == ["b"]
    assert (b.state, b.reason.startswith(work_block.UNREADABLE), b.seen) == ("failed", True, seen)
    assert (curation_snapshots.refused(b), b.ended_at == b.started_at) == (True, True)
    restarted = curation.Curation(Slots(lambda: 1), shared=lambda: shared, run=curator)
    assert (_row(restarted, "b").reason, restarted.lingering()) == (b.reason, False)
