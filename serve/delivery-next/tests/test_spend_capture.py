"""Where spend is recorded from and what OwlBear's other records add (D-01M5XCDF6G60VG5GHTWF5QSSDE)."""

from __future__ import annotations

import contextlib
import contextvars
import itertools
import json
import logging
import threading
import time
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from owlbear_delivery_next.change_contracts.models import Change, Step, StepKind
from owlbear_delivery_next.change_contracts.spend import Spend
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.impeccable_runs import pack_job, pack_replay
from owlbear_delivery_next.improvement import cases, chatlogs, spotter
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.machine_host import project as machine_project
from owlbear_delivery_next.machine_host import serve
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.runtimes import sdk_spend, spend_logs, spend_reconcile, subagents
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.state_store import spend_ledger, spend_metrics, spend_shares
from owlbear_delivery_next.state_store.spend_ledger import Where
from owlbear_delivery_next.state_store.store import Lock, Store

from .test_machine_host import clone
from .test_update_steps import wait_for

UTC_ZONE = ZoneInfo("UTC")


def used(spent: float, model: str = "m1") -> dict:
    return {"credits": spent, "models": {model: {"credits": spent, "input": 10, "output": 2}}}


def total() -> float:
    assert spend_ledger.WRITER.settled(5)
    return round(sum(p["credits"] or 0 for p in spend_shares.derive(spend_ledger.lines())), 6)


def test_a_runner_spends_for_its_project_change_and_step(change_repo, monkeypatch) -> None:
    store = Store.open(change_repo)
    with store.lock("c1") as lock:
        store.write(lock, Change(slug="c1", step=Step(kind=StepKind.BUILD)))
    seen = []
    monkeypatch.setattr(runner, "_step", lambda *_a: seen.append(spend_ledger.where()))
    contextvars.copy_context().run(runner.main, ["c1", "--repo", str(change_repo)])
    clone = store.root.name
    assert seen == [Where(project=clone, name=change_repo.name, clone=clone, change="c1", step="build")]


def test_impeccable_work_spends_under_its_machine_job_name(tmp_path, monkeypatch) -> None:
    store = SimpleNamespace(root=tmp_path / "updates", name="owlbear", shared=SimpleNamespace())
    written = recorded(monkeypatch)

    def session(*_args):
        run = spend_ledger.where().job
        spend_ledger.started(run, run, agent="design-review", job="sdk-job-id", model="m1", before={})
        spend_ledger.ended(run, run, usage=used(0.3), ending="finished")

    monkeypatch.setattr(pack_replay, "_replay", session)
    pack_replay.replay(store)
    job = pack_job.Job(store)
    monkeypatch.setattr(job, "_steps", session)
    job._run(lambda: None)  # noqa: SLF001 - the job thread's own entry
    spent = {(p["project"], p["job"], p["credits"]) for p in spend_shares.derive(written)}
    assert spent == {("", "Impeccable replay", 0.3), ("", "Impeccable update", 0.3)}


@pytest.fixture
def project(tmp_path) -> Store:
    """A project whose Change spent in three sessions: s1 with its event kept, s2 with its event dropped, and one
    report with no session."""
    store = Store(tmp_path / "projects" / "0123456789abcdef", None, "shop")
    spend = Spend().plus(used(3.0), "s1").plus(used(2.0, "m2"), "s2").plus({"credits": 0.5}, "")
    store.write(Lock("c1"), Change(slug="c1", spend=spend))
    store.log(Lock("c1"), "c1", {"event": "step", "at": "2026-10-20T10:00:00+00:00", "session": "s1", "kind": "build",
                                 "usage": used(3.0), "ending": "result"})  # fmt: skip
    return store


@pytest.fixture
def shop(tmp_path) -> Store:
    """The same project with no Change, for the tests that need only its place."""
    return Store(tmp_path / "projects" / "0123456789abcdef", None, "shop")


def test_earlier_spend_is_imported_once_as_a_union_never_twice(project) -> None:
    spend_ledger.started("live", "s1", agent="builder", job="", model="m1", before={})  # the race: live first
    spend_ledger.ended("live", "s1", usage=used(3.0), ending="result")
    runtime_log("s2", checkpoint("2026-10-20T11:00:00Z", 2e9))
    manifest({"event": "started", "session": "s2", "kind": "build", "job": ""})
    assert spend_ledger.WRITER.settled(5)
    said = spend_reconcile.run([(project, None)])
    assert (said["state"], said["done"], said["sources"], said["imported"]["changes"]) == ("done", 3, 3, 3)
    assert said["imported"]["logs"] == 0  # the mark imported this pass already owns s2
    assert total() == 5.5  # the Change's own total: s1 once, s2's mark and the residual
    kinds = {(line["type"], line.get("session")) for line in spend_ledger.lines() if line["type"] != "start"}
    assert kinds == {("end", "s1"), ("event", "s1"), ("mark", "s2"), ("residual", "residual:0123456789abcdef:c1")}
    again = spend_reconcile.run([(project, None)])
    assert again["imported"] == {"changes": 0, "spotter": 0, "logs": 0}
    pieces = spend_shares.derive(spend_ledger.lines())
    rest = next(p for p in pieces if p["kind"] == "run" and p["session"].startswith("residual:"))
    assert (rest["project"], rest["agent"], rest["lo"], rest["uncertain"]) == ("shop", "", None, ["agent", "at"])


def test_legacy_spotter_looks_are_measured_only_when_reported_and_named_by_their_project(project) -> None:
    rec = {"project": project.root.name, "change": "c1", "step": "build", "model": "m1", "look": "hand-off"}
    looks = [
        rec | {"id": "a", "at": "2026-10-20T10:00:00+00:00", "credits": 0.5},  # the estimate: unknown
        rec | {"id": "b", "at": "2026-10-20T10:01:00+00:00", "credits": 0.07},
        rec | {"id": "c", "at": "2026-10-20T10:02:00+00:00", "credits": 0.0},  # skipped: no look ran
        rec | {"id": "d", "at": "2026-10-20T10:03:00+00:00", "credits": 0.3, "credits_known": False},
        rec | {"id": "e", "at": "2026-10-20T10:04:00+00:00", "credits": 0.2, "credits_known": True, "limit": 1.0,
               "stopped": "reached", "stopped_by": "look"},
        rec | {"id": "f", "at": "2026-10-20T10:05:00+00:00", "credits": 0.0, "credits_known": True,
               "sdk_sessions": ["s-f"]},  # a session that cost nothing is still a run
        rec | {"id": "g", "at": "2026-10-20T10:06:00+00:00", "credits": 0.0, "credits_known": True,
               "stopped": "reached", "stopped_by": "retro-run"},  # refused by its run's limit: no session
    ]  # fmt: skip
    records(*looks, day="2026-10-20")
    spend_reconcile.run([(project, None)])
    found = {p["run"]: p for p in spend_shares.derive(spend_ledger.lines()) if p["session"].startswith("look:")}
    assert {k: (p["kind"], p["credits"]) for k, p in found.items()} == {
        "look:a": ("unknown", None), "look:b": ("run", 0.07), "look:d": ("unknown", None), "look:e": ("run", 0.2),
        "look:f": ("run", 0.0),
    }  # fmt: skip
    assert {(p["project"], p["name"], p["agent"], p["job"]) for p in found.values()} == {
        ("shop", "shop", "spotter", "hand-off look")
    }
    assert (found["look:e"]["stopped"], found["look:e"]["stopped_by"], found["look:e"]["limit"]) == (
        "reached",
        "look",
        1.0,
    )


def look_record(rid: str, **spend: object) -> dict:
    """A Spotter record as the Spotter writes it today (``spotter.Record``), with its meter's *spend*."""
    rec = spotter.Record(id=rid, at="2026-10-28T09:00:00+00:00", project="0123456789abcdef", change="", step="chat",
                         session="chat-1", look="hand-off", call="c1", cutoff=3, probability=1.0,
                         model="m1")  # fmt: skip
    return asdict(rec) | spend


def records(*looks: dict, day: str = "2026-10-28", tail: bytes = b"") -> None:
    folder = local_home.root() / "spotter"
    folder.mkdir(exist_ok=True)
    (folder / f"records-{day}.jsonl").write_bytes("".join(json.dumps(rec) + "\n" for rec in looks).encode() + tail)


def manifest(*owners: dict) -> None:
    chatlogs.root().mkdir(parents=True, exist_ok=True)
    (chatlogs.root() / "manifest.jsonl").write_text("".join(json.dumps(owner) + "\n" for owner in owners))


def test_a_skipped_look_imports_nothing_and_unknown_or_zero_spend_still_counts(project) -> None:
    looks = [
        look_record("skip", skipped="paused: the machine is paused"),  # Pause, a fence or capacity: no session
        look_record("unread", sdk_sessions=["s-u"]),  # a session whose spend is not known
        look_record("lost", credits=0.3),  # spend reported, then not known, its session not named
        look_record("free", credits_known=True, sdk_sessions=["s-f"]),  # a session that cost nothing
    ]
    assert (looks[0]["credits"], looks[0]["credits_known"], looks[0]["sdk_sessions"]) == (0.0, False, [])
    records(*looks)
    spend_reconcile.run([(project, None)])
    found = {p["run"]: (p["kind"], p["credits"]) for p in spend_shares.derive(spend_ledger.lines())
             if p["session"].startswith("look:")}  # fmt: skip
    assert found == {"look:unread": ("unknown", None), "look:lost": ("unknown", None), "look:free": ("run", 0.0)}


@pytest.mark.parametrize("tail", ["whole", "cut character"])
def test_a_skipped_looks_line_an_earlier_pass_imported_is_taken_back_once(project, tail) -> None:
    """Withdraw only the skipped look, even when a partial UTF-8 tail follows the complete source records."""
    looks = [look_record("skip", skipped="capacity: a chat look is already running"), look_record("lost", credits=0.3)]
    cut = json.dumps(look_record("cut", note="déjà vu"), ensure_ascii=False).encode()
    records(*looks, tail=cut[: cut.index(b"\xc3") + 1] if tail == "cut character" else b"")
    earlier = {"type": "look", "at": "2026-10-28T09:00:00+00:00", "usage": {"error": "unknown"}, "agent": "spotter",
               "job": "hand-off look", "ending": "look", "sdk_sessions": [], "source": "import:spotter",
               "project": "shop", "name": "shop", "clone": "0123456789abcdef", "change": ""}  # fmt: skip
    spend_ledger.append([earlier | {"id": f"look:{x['id']}", "session": f"look:{x['id']}", "look": x["id"]}
                         for x in looks])  # fmt: skip
    assert spend_reconcile.run([(project, None)])["imported"]["spotter"] == 1
    assert spend_reconcile.run([(project, None)])["imported"]["spotter"] == 0
    found = {p["run"]: (p["kind"], p["credits"]) for p in spend_shares.derive(spend_ledger.lines())
             if p["session"].startswith("look:")}  # fmt: skip
    assert found == {"look:lost": ("unknown", None)}  # only the record that ran no look is taken back
    assert spend_metrics.query(spend_metrics.pieces(), tz=UTC_ZONE)["coverage"]["unknown"] == 1


def checkpoint(at: str, nano: float) -> str:
    snap = {"totalNanoAiu": nano, "modelMetrics": {"m1": {"totalNanoAiu": nano, "usage": {"inputTokens": 7,
            "outputTokens": 3}}}, "agentMetrics": {"main": {"totalNanoAiu": nano, "modelMetrics": {"m1": {
            "totalNanoAiu": nano, "usage": {"inputTokens": 7, "outputTokens": 3}}}}}}  # fmt: skip
    return json.dumps({"type": "session.usage_checkpoint", "timestamp": at, "data": {"accountingSnapshot": snap}})


def shutdown(at: str, nano: float) -> str:
    snap = json.loads(checkpoint(at, nano))["data"]["accountingSnapshot"]
    return json.dumps({"type": "session.shutdown", "timestamp": at, "data": {"accountingSnapshot": snap,
                       "totalNanoAiu": nano, "shutdownType": "routine"}})  # fmt: skip


def runtime_log(sid: str, *events: str) -> None:
    folder = Path.home() / ".copilot" / "session-state" / sid
    folder.mkdir(parents=True)
    (folder / "events.jsonl").write_text("".join(f"{e}\n" for e in ('{"type": "session.start"}', *events)))


def logged(sid: str, *events: str) -> None:
    """More of the runtime's log of *sid*, as it writes on."""
    with (Path.home() / ".copilot" / "session-state" / sid / "events.jsonl").open("a") as f:
        f.write("".join(f"{e}\n" for e in events))


def run_piece(rid: str) -> tuple[float | None, bool, str]:
    """A run's credits over its pieces, whether any is a lower bound, and its first piece's kind."""
    assert spend_ledger.WRITER.settled(5)
    pieces = [p for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == rid]
    spent = None if any(p["credits"] is None for p in pieces) else round(sum(p["credits"] for p in pieces), 6)
    return spent, any(p["incomplete"] for p in pieces), pieces[0]["kind"]


def test_a_killed_run_and_sessions_the_ledger_never_saw_are_read_from_the_runtimes_log(project) -> None:
    long_ago = (datetime.now(UTC) - timedelta(hours=4)).isoformat(timespec="seconds")
    spend_ledger.append([{"id": "start:k", "type": "start", "run": "k", "at": long_ago, "session": "killed",
                          "agent": "builder", "before": {}, "project": "shop", "change": "c1"}])  # fmt: skip
    runtime_log("killed", checkpoint("2026-10-27T01:00:00.123Z", 1.5e9))
    curator = "memory-curation-shop-1a2b3c4d"
    runtime_log(curator, checkpoint("2026-10-26T09:00:00Z", 0.5e9), checkpoint("2026-10-26T09:05:00Z", 0.8e9))
    owner = {
        "event": "started",
        "session": curator,
        "kind": "review",
        "role": "curator",
        "job": "memory-curation",
        "worktree": "/var/folders/x/owlbear-curation-x",  # a recorded path, never opened
    }
    manifest(owner)
    said = spend_reconcile.run([(project, None)])
    assert said["imported"]["logs"] == 2
    pieces = {p["run"]: p for p in spend_shares.derive(spend_ledger.lines()) if p["session"] in {"killed", curator}}
    killed = pieces["k"]
    assert (killed["kind"], killed["credits"], killed["ending"], killed["lo"], killed["source"]) == (
        "run", 1.5, "unconfirmed", "2026-10-27T01:00:00+00:00", "import:runtime-log"
    )  # fmt: skip
    [(rid, cur)] = [(k, p) for k, p in pieces.items() if k != "k"]
    assert (cur["project"], cur["agent"], cur["job"], cur["credits"], cur["lo"]) == (
        "shop", "curator", "memory-curation", 0.8, "2026-10-26T09:05:00+00:00"
    )  # fmt: skip
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 0  # unchanged logs are not read again
    assert rid.startswith("log:")
    assert (run_piece("k"), run_piece(rid)) == ((1.5, True, "run"), (0.8, True, "run"))
    logged("killed", shutdown("2026-10-27T01:05:00Z", 1.7e9))
    logged(curator, checkpoint("2026-10-26T09:10:00Z", 0.9e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 2
    assert (run_piece("k"), run_piece(rid)) == ((1.7, False, "run"), (0.9, True, "run"))
    assert total() == 8.1  # 5.5 from the Change, 1.7 killed, 0.9 curator
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 0


def test_a_reconcile_error_keeps_its_whole_text(tmp_path, monkeypatch, caplog, whole_error) -> None:
    """#895: a project's records and a source that fail are said in the pass's state, logged with their whole text."""

    def fails(*_args: object) -> None:
        raise RuntimeError(whole_error)

    monkeypatch.setattr(spend_reconcile, "_changes", fails)
    monkeypatch.setattr(spend_reconcile, "_looks", fails)
    store = Store(tmp_path / "projects" / "0123456789abcdef", None, "shop")
    with caplog.at_level(logging.WARNING, spend_reconcile.__name__):
        spend_reconcile.run([(store, None)])
    errors = spend_reconcile.state()["errors"]
    assert errors == [f"shop: RuntimeError: {whole_error}", f"spotter: RuntimeError: {whole_error}"]
    assert [r.getMessage() for r in caplog.records] == [f"spend reconcile: {e}" for e in errors]


class Paced:
    """The host's passes and waits as ``spend_reconcile`` runs them, each pass's begin and end kept, with two holds:
    the first wait until ``unheld`` (then every wait takes *short*), and a pass ``hold`` asks for until ``go``."""

    def __init__(self, monkeypatch, short: float) -> None:
        self.short, self.passes, self.waits = short, list[tuple[float, float]](), list[float]()
        self.hold, self.held, self.go, self.waiting, self.unheld = (threading.Event() for _ in range(5))
        real_run, real_pause = spend_reconcile.run, spend_reconcile.pause

        def run(projects: list) -> dict:
            begin = time.monotonic()
            if self.hold.is_set():
                self.hold.clear()
                self.held.set()
                self.go.wait(60)
            try:
                return real_run(projects)
            finally:
                self.passes.append((begin, time.monotonic()))

        def pause(stopping: threading.Event, seconds: float) -> bool:
            self.waits.append(seconds)
            if not self.unheld.is_set():
                self.waiting.set()
                self.unheld.wait(60)
            return real_pause(stopping, short)

        monkeypatch.setattr(spend_reconcile, "run", run)
        monkeypatch.setattr(spend_reconcile, "pause", pause)

    def held_pass(self) -> None:
        """The next pass, held until ``go``."""
        self.held.clear()
        self.go.clear()
        self.hold.set()
        assert self.held.wait(10)

    def release(self) -> None:
        self.unheld.set()
        self.go.set()


def a_start_only_run_with_its_log_and_a_pass_just_finished() -> None:
    """The ledger's start of run k over 3 hours ago, its runtime's log at 1.5 credits, and a pass that just ended."""
    spend_ledger.folder().mkdir(parents=True, exist_ok=True)
    just_now = datetime.now(UTC).isoformat(timespec="seconds")
    spend_reconcile.state_path().write_text(json.dumps({"state": "done", "finished": just_now}))
    long_ago = (datetime.now(UTC) - timedelta(hours=4)).isoformat(timespec="seconds")
    spend_ledger.append([{"id": "start:k", "type": "start", "run": "k", "at": long_ago, "session": "killed",
                          "agent": "builder", "before": {}}])  # fmt: skip
    runtime_log("killed", checkpoint("2026-10-27T01:00:00Z", 1.5e9))


def a_clone_whose_change_spent(path: Path) -> Path:
    """A clone whose Change saved 5.5 credits the ledger lacks, as the ``project`` fixture's."""
    repo = clone(path)
    store = Store.open(repo)
    with store.lock("c1") as lock:
        spend = Spend().plus(used(3.0), "s1").plus(used(2.0, "m2"), "s2").plus({"credits": 0.5}, "")
        store.write(lock, Change(slug="c1", spend=spend))
    return repo


def stop(host: threading.Thread) -> None:
    """The host's stop route, as ``owlbear stop``'s signal ends in the same shutdown; this process is not signalled."""
    if host.is_alive() and (record := serve.running()) is not None:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{record.url}api/next/stop", headers={"authorization": f"Bearer {record.token}"}, timeout=10)
        host.join(30)


@pytest.mark.timeout(120)  # a real host starts, passes several times and stops
def test_the_host_completes_the_ledger_at_its_start_and_after_each_pass_and_its_stop_waits_for_one(
    tmp_path, monkeypatch
) -> None:
    """AC-5: a host start alone imports a start-only run's log whatever the last pass's age; the next pass, an
    interval after the last one finished, imports what came since, a project registered meanwhile included; a stop
    waits for a pass in flight before the host's record goes."""
    monkeypatch.setattr(machine_project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)
    a_start_only_run_with_its_log_and_a_pass_just_finished()
    paced = Paced(monkeypatch, short=0.2)
    host = threading.Thread(target=serve.serve, kwargs={"run": True}, daemon=True)
    host.start()
    try:
        assert paced.waiting.wait(30)  # the start's pass ended; its wait is held
        assert (len(paced.passes), paced.waits) == (1, [spend_reconcile.AGAIN.total_seconds()])
        assert run_piece("k") == (1.5, True, "run")
        logged("killed", checkpoint("2026-10-27T01:05:00Z", 2e9))
        record = serve.running()
        assert record is not None
        shop, auth = a_clone_whose_change_spent(tmp_path / "shop"), {"authorization": f"Bearer {record.token}"}
        added = httpx.post(f"{record.url}api/next/projects", json={"path": str(shop)}, headers=auth, timeout=30)
        assert added.status_code == 200, added.text
        paced.unheld.set()
        assert wait_for(lambda: len(paced.passes) >= 2)
        assert (run_piece("k"), total()) == ((2.0, True, "run"), 7.5)  # the log's growth and the shop's 5.5
        paced.held_pass()
        time.sleep(3 * paced.short)  # a pass longer than the interval
        before = len(paced.passes)
        paced.go.set()
        assert wait_for(lambda: len(paced.passes) >= before + 3)
        gaps = [b - e for (_, e), (b, _) in itertools.pairwise(paced.passes)]
        assert [gap for gap in gaps if gap < paced.short] == []
        paced.held_pass()
        logged("killed", shutdown("2026-10-27T01:10:00Z", 2.5e9))
        stopping = threading.Thread(target=stop, args=(host,))
        stopping.start()
        host.join(1)
        assert (host.is_alive(), (local_home.root() / "host.json").exists()) == (True, True)
        paced.go.set()
        stopping.join(40)
        assert (host.is_alive(), (local_home.root() / "host.json").exists()) == (False, False)
        assert run_piece("k") == (2.5, False, "run")
    finally:
        paced.release()
        stop(host)


@pytest.mark.parametrize("arrival", ["before scan", "during scan"])
def test_a_live_look_and_its_spotter_record_are_counted_once_whatever_their_times(
    project, monkeypatch, arrival
) -> None:
    """The record predates its runtime; even lines arriving after the scan's snapshot replace that record."""
    rec = {"id": "x", "at": "2026-10-27T10:00:00+00:00", "credits": 0.2, "project": project.root.name, "model": "m1"}
    if arrival == "during scan":
        rec |= {"credits_known": True, "limit": 1.0, "stopped": "", "stopped_by": "", "sdk_sessions": ["look-sdk"]}
    records(rec, day="2026-10-27")
    place = Where(project="shop", name="shop")
    sid = "look-sdk" if arrival == "during scan" else "look-sdk-1"
    real = spend_ledger.lines

    def finish() -> None:
        spend_ledger.started("L", sid, agent="spotter", job="look", model="m1", before={}, place=place, look="x")
        spend_ledger.ended("L", sid, usage=used(0.2), ending="finished", place=place, look="x")
        assert spend_ledger.WRITER.settled(5)

    def snapshot_then_look_ends() -> list[dict]:
        seen = real()
        finish()
        return seen

    if arrival == "before scan":
        finish()
    else:
        monkeypatch.setattr(spend_reconcile.spend_ledger, "lines", snapshot_then_look_ends)
    assert spend_reconcile.run([(project, None)])["imported"]["spotter"] == (1 if arrival == "during scan" else 0)
    monkeypatch.setattr(spend_reconcile.spend_ledger, "lines", real)
    looks = [p for p in spend_shares.derive(spend_ledger.lines()) if p["role"] == "spotter"]
    assert [(p["run"], p["credits"]) for p in looks] == [("L", 0.2)]
    assert total() == 5.7
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}


def test_a_runtime_log_whose_lines_could_not_be_written_is_read_again(project, monkeypatch) -> None:
    """Sol's counterexample: the log's fingerprint was kept although its line was not, so no pass appended it."""
    long_ago = (datetime.now(UTC) - timedelta(hours=4)).isoformat(timespec="seconds")
    spend_ledger.append([{"id": "start:k", "type": "start", "run": "k", "at": long_ago, "session": "killed",
                          "agent": "builder", "before": {}, "project": "shop"}])  # fmt: skip
    runtime_log("killed", checkpoint("2026-10-27T01:00:00Z", 1.5e9))
    real = spend_ledger.append

    def failing(lines: list[dict]) -> list[dict]:
        return lines if any(x.get("source") == "import:runtime-log" for x in lines) else real(lines)

    monkeypatch.setattr(spend_ledger, "append", failing)
    first = spend_reconcile.run([(project, None)])
    assert (first["imported"].get("logs", 0), first["errors"]) == (0, ["logs: 1 line(s) not written"])
    monkeypatch.setattr(spend_ledger, "append", real)
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert [p["credits"] for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == "k"] == [1.5]


def step(usage: dict, *, billed: dict | None = None, ending: str = "result", limit: float | None = None):
    """A step's state as its teardown finds it: the usage Delivery's model check proved, and how it ended."""
    said: list[str] = []
    run = Run("s1", ending=ending, usage=usage, model_check="verified")

    def wrong(detail: str) -> None:
        said.append(detail)
        run.model_check, run.ending = "mismatch", "error"

    cfg = SimpleNamespace(model="m1", credit_limit=limit)
    st = SimpleNamespace(run=run, billed=billed if billed is not None else {}, cfg=cfg, spent={}, turn=False,
                         watch=subagents.Watch(allowed=True), gate=SimpleNamespace(wrong_model=wrong))  # fmt: skip
    return st, said


def tokens(**models: int) -> dict:
    return {"credits": float(sum(models.values())) / 10,
            "models": {m: {"credits": n / 10, "tokens": n} for m, n in models.items()}}  # fmt: skip


def test_a_final_read_where_another_model_grew_is_a_wrong_model_even_if_it_billed_before() -> None:
    """Sol's counterexample: a historical foreign model growing only in the final read stayed verified."""
    st, said = step(tokens(m1=10, other=5), billed=tokens(m1=2, other=5))
    sdk_spend.final(st, tokens(m1=12, other=7))
    assert (st.run.model_check, st.run.ending, said) == (
        "mismatch",
        "error",
        ["the usage names other, the step needs m1"],
    )
    assert st.spent == tokens(m1=12, other=7)  # the ledger still records every credit


def test_a_limit_reached_only_by_the_final_read_is_the_runs_stop() -> None:
    """Sol's counterexample: earlier 1 of a limit of 2, ending no-result; the final 2 was adopted without a stop."""
    st, _ = step(tokens(m1=10), ending="no-result", limit=2.0)
    sdk_spend.final(st, tokens(m1=20))
    assert (st.run.ending, st.run.usage["credits"], st.run.model_check) == ("credit-limit", 2.0, "verified")


def test_a_final_read_lower_than_an_earlier_one_leaves_the_earlier_to_the_ledger_as_a_lower_bound() -> None:
    """Copilot's review: an earlier 3 then a final 2 wrote 2 as complete, so the log never completed it."""
    st, _ = step(tokens(m1=30))
    sdk_spend.final(st, tokens(m1=20))
    assert (st.run.usage, st.spent) == (tokens(m1=30), tokens(m1=30) | {"incomplete": "lower final read"})


def test_a_final_read_while_the_turn_still_runs_is_a_lower_bound() -> None:
    st, _ = step(tokens(m1=10))
    st.turn = True  # its main turn's end was never seen: a call may still be billed
    sdk_spend.final(st, tokens(m1=20))
    assert (st.run.usage, st.spent) == (tokens(m1=20), tokens(m1=20) | {"incomplete": "turn running"})


def test_a_failed_final_read_keeps_the_proof_and_marks_the_ledgers_sample_incomplete(project) -> None:
    """Sol's counterexample: the earlier sample stood in as fully known; now it is a lower bound, completed later."""
    st, _ = step(tokens(m1=10))
    sdk_spend.final(st, {"error": "TimeoutError"})
    assert (st.run.usage, st.spent) == (tokens(m1=10), tokens(m1=10) | {"incomplete": "TimeoutError"})
    spend_ledger.started("r", "partial", agent="builder", job="", model="m1", before={})
    spend_ledger.ended("r", "partial", usage=st.spent, ending="result")
    assert spend_ledger.WRITER.settled(5)
    [piece] = [p for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == "r"]
    assert (piece["credits"], piece["incomplete"]) == (1.0, True)
    runtime_log("partial", checkpoint("2026-10-27T01:00:00Z", 1.5e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    [piece] = [p for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == "r"]
    assert (piece["credits"], piece["incomplete"], piece["source"]) == (1.5, True, "import:runtime-log")


def test_two_passes_at_once_import_each_line_once(project, monkeypatch) -> None:
    """Reconciliation running concurrently: a second pass while one runs does nothing, and the totals stay right."""
    real, entered, release = spend_reconcile._changes, threading.Event(), threading.Event()  # noqa: SLF001

    def slow(*args: object) -> list[dict]:
        entered.set()
        release.wait(5)
        return real(*args)

    monkeypatch.setattr(spend_reconcile, "_changes", slow)
    results: list[dict] = []
    first = threading.Thread(target=lambda: results.append(spend_reconcile.run([(project, None)])))
    first.start()
    assert entered.wait(5)
    second = spend_reconcile.run([(project, None)])  # the first holds the machine's pass lock
    assert second["state"] == "running"
    release.set()
    first.join(10)
    assert results[0]["imported"]["changes"] == 3
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}
    assert total() == 5.5


@pytest.mark.parametrize("retry", ["absent at snapshot", "running before scan"])
def test_a_pass_during_a_looks_retry_counts_each_session_once_and_the_look_once(project, monkeypatch, retry) -> None:
    """A retry can be absent from the snapshot or already running without a record; neither doubles its spend."""
    place = Where(project="shop", name="shop")
    spend_ledger.started("A", "look-a", agent="spotter", job="look", model="m1", before={}, place=place, look="x")
    spend_ledger.ended("A", "look-a", usage=used(0.1), ending="finished", place=place, look="x")
    if retry == "running before scan":
        spend_ledger.started("B", "look-b", agent="spotter", job="look", model="m1", before={}, place=place, look="x")
    assert spend_ledger.WRITER.settled(5)
    if retry == "running before scan":
        assert spend_reconcile.run([(project, None)])["imported"]["spotter"] == 0  # no record yet
    rec = {"id": "x", "at": "2026-10-27T10:00:00+00:00", "credits": 0.4, "credits_known": True,
           "sdk_sessions": ["look-a", "look-b"], "project": project.root.name,
           "model": "m1"}  # fmt: skip
    if retry == "absent at snapshot":
        rec |= {"limit": 1.0, "stopped": "", "stopped_by": ""}
    real = spend_ledger.lines

    def finish() -> None:
        if retry == "absent at snapshot":
            spend_ledger.started(
                "B", "look-b", agent="spotter", job="look", model="m1", before={}, place=place, look="x"
            )
        spend_ledger.ended("B", "look-b", usage=used(0.3), ending="finished", place=place, look="x")
        records(rec, day="2026-10-27")
        assert spend_ledger.WRITER.settled(5)

    def snapshot_then_retry_ends() -> list[dict]:
        seen = real()
        finish()
        return seen

    if retry == "absent at snapshot":
        records(rec, day="2026-10-27")  # already names B, whose own lines arrive during the scan
        monkeypatch.setattr(spend_reconcile.spend_ledger, "lines", snapshot_then_retry_ends)
    else:
        finish()
    assert spend_reconcile.run([(project, None)])["imported"]["spotter"] == (1 if retry == "absent at snapshot" else 0)
    monkeypatch.setattr(spend_reconcile.spend_ledger, "lines", real)
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}
    looks = [p for p in spend_shares.derive(spend_ledger.lines()) if p["role"] == "spotter"]
    assert sorted((p["run"], p["session"], p["credits"]) for p in looks) == [("A", "look-a", 0.1), ("B", "look-b", 0.3)]
    assert total() == 5.5 + 0.4  # the project's Change and the look


def test_a_run_whose_initial_and_final_reads_failed_is_recovered_from_its_runtimes_log(project) -> None:
    """Sol's counterexample: only usage marked incomplete was recovered, so an unread end stayed unknown for good."""
    spend_ledger.started("r", "unread", agent="builder", job="", model="m1", before=None)
    spend_ledger.ended("r", "unread", usage={"error": "TimeoutError"}, ending="result")
    assert run_piece("r") == (None, False, "unknown")
    chatlogs.root().mkdir(parents=True)  # Retro's manifest names the session too: it is left to its run
    (chatlogs.root() / "manifest.jsonl").write_text(json.dumps({"event": "started", "session": "unread",
                                                                 "kind": "build", "job": ""}) + "\n")  # fmt: skip
    runtime_log("unread", checkpoint("2026-10-27T01:00:00Z", 2e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("r") == (2.0, True, "run")  # its run, provisional: the session never said it shut down
    assert total() == 5.5 + 2.0


def test_later_checkpoints_raise_a_correction_until_the_session_shuts_down(project) -> None:
    """Sol's counterexample: every correction had one id, so checkpoints of 2 then 3 left 2, marked complete."""
    spend_ledger.started("r", "growing", agent="builder", job="", model="m1", before={})
    spend_ledger.ended("r", "growing", usage=used(1.0) | {"incomplete": "TimeoutError"}, ending="result")
    assert spend_ledger.WRITER.settled(5)  # the pass reads the run's lines
    runtime_log("growing", checkpoint("2026-10-27T01:00:00Z", 2e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("r") == (2.0, True, "run")
    logged("growing", checkpoint("2026-10-27T01:01:00Z", 3e9))  # the runtime was still stopping
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("r") == (3.0, True, "run")
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 0  # unchanged: not read again
    logged("growing", shutdown("2026-10-27T01:02:00Z", 3e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("r") == (3.0, False, "run")  # final now
    logged("growing", checkpoint("2026-10-27T01:03:00Z", 3e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 0  # a final run is not revisited
    assert run_piece("r") == (3.0, False, "run")


def test_a_correction_never_lowers_a_run_and_a_final_tie_beats_a_provisional_one() -> None:
    def end(usage: dict, n: int) -> dict:
        return {"id": f"end:r:{n}", "type": "end", "run": "r", "session": "s", "usage": usage}

    start = {"id": "start:r", "type": "start", "run": "r", "session": "s", "at": "2026-10-27T01:00:00+00:00"}
    lines = [start, end(used(3.0) | {"incomplete": "checkpoint"}, 1), end(used(2.0), 2), end({"error": "x"}, 3)]
    [run] = spend_shares.runs(lines)
    assert run["usage"] == used(3.0) | {"incomplete": "checkpoint"}
    [run] = spend_shares.runs([*lines, end(used(3.0), 4), end(used(3.0) | {"incomplete": "checkpoint"}, 5)])
    assert run["usage"] == used(3.0)


def test_a_recorded_end_after_log_checkpoints_dates_the_run_alone() -> None:
    def end(n: int, spent: float, at: str, **more: object) -> dict:
        return {"id": f"end:r:{n}", "type": "end", "run": "r", "session": "s", "at": at, "usage": used(spent)} | more

    start = {"id": "start:r", "type": "start", "run": "r", "session": "s", "at": "2026-10-01T20:00:00+00:00",
             "before": {}}  # fmt: skip
    log = {"source": "import:runtime-log", "ending": "unconfirmed"}
    first = end(1, 1.0, "2026-10-01T23:00:00+00:00", **log) | {"usage": used(1.0) | {"incomplete": "checkpoint"}}
    second = end(2, 2.0, "2026-10-02T01:00:00+00:00", **log) | {"usage": used(2.0) | {"incomplete": "checkpoint"}}
    assert len(spend_shares.runs([start, first, second])) == 2  # the run and its later checkpoint's continuation
    [run] = spend_shares.runs([start, first, second, end(3, 2.5, "2026-10-02T02:00:00+00:00", ending="result")])
    assert (run["at"], run["usage"], run["ending"]) == ("2026-10-02T02:00:00+00:00", used(2.5), "result")
    [piece] = spend_shares.derive([start, first, second, end(3, 1.5, "2026-10-02T02:00:00+00:00", ending="result")])
    assert (piece["credits"], piece["incomplete"], piece["lo"]) == (2.0, True, "2026-10-02T02:00:00+00:00")


def test_a_pass_during_a_looks_teardown_stays_provisional_until_its_runtime_stops(project) -> None:
    """The look's end line is queued before its runtime stops: a pass meanwhile reads a checkpoint, not the end."""
    place = Where(project="shop", name="shop")
    spend_ledger.started("L", "look-t", agent="spotter", job="look", model="m1", before={}, place=place, look="x")
    spend_ledger.ended("L", "look-t", usage=used(0.1) | {"incomplete": "unconfirmed"}, ending="unconfirmed",
                       place=place, look="x")  # fmt: skip
    assert spend_ledger.WRITER.settled(5)
    runtime_log("look-t", checkpoint("2026-10-27T01:00:00Z", 0.2e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("L") == (0.2, True, "run")
    logged("look-t", shutdown("2026-10-27T01:00:05Z", 0.25e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    assert run_piece("L") == (0.25, False, "run")
    looks = [p for p in spend_shares.derive(spend_ledger.lines()) if p["role"] == "spotter"]
    assert [(p["run"], p["credits"]) for p in looks] == [("L", 0.25)]


@pytest.mark.parametrize("reads", ["once", "as it grew"])
def test_a_logged_sessions_growth_across_midnight_is_dated_between_its_checkpoints(reads) -> None:
    """First reading a finished log and reading it as it grows must date the same high-water increments."""
    solo_manifest()
    runtime_log("solo", checkpoint("2026-10-01T22:00:00Z", 1e9))
    if reads == "as it grew":
        assert spend_reconcile.run([])["imported"]["logs"] == 1
    logged("solo", shutdown("2026-10-02T09:00:00Z", 3e9))
    assert spend_reconcile.run([])["imported"]["logs"] == (1 if reads == "as it grew" else 2)
    assert run_piece("log:solo") == (3.0, False, "run")  # final: no piece of it is a lower bound any more
    assert solo_pieces() == [
        ("2026-10-01T22:00:00+00:00", "2026-10-01T22:00:00+00:00", 1.0, [], False),
        ("2026-10-01T22:00:00+00:00", "2026-10-02T09:00:00+00:00", 2.0, ["at"], False),
    ]  # fmt: skip
    found = spend_metrics.pieces()

    def on(start: str, end: str) -> dict:
        totals = spend_metrics.query(found, tz=UTC_ZONE, start=date.fromisoformat(start), end=date.fromisoformat(end),
                                     agent="curator")["totals"]  # fmt: skip
        return {k: totals[k] for k in ("credits", "runs", "incomplete")}

    everything = spend_metrics.query(found, tz=UTC_ZONE, agent="curator")
    assert (everything["totals"]["credits"], everything["totals"]["runs"]) == (3.0, 1)
    assert everything["totals"]["uncertain_time"] == 2.0
    assert on("2026-10-01", "2026-10-02") == {"credits": 1.0, "runs": 1, "incomplete": 0}  # its first checkpoint
    assert on("2026-10-02", "2026-10-03")["credits"] == 0  # the growth may lie on Oct 1: never pinned to Oct 2
    assert on("2026-10-01", "2026-10-03")["credits"] == 3.0  # both days: all of it


def test_a_recorded_ending_keeps_its_time_whatever_the_logs_checkpoint_says(project) -> None:
    spend_ledger.started("r", "kept", agent="builder", job="", model="m1", before={})
    spend_ledger.ended("r", "kept", usage={"error": "TimeoutError"}, ending="result")
    assert spend_ledger.WRITER.settled(5)
    [end] = [x for x in spend_ledger.lines() if x["type"] == "end"]
    runtime_log("kept", checkpoint("2026-10-01T22:00:00Z", 2e9))
    assert spend_reconcile.run([(project, None)])["imported"]["logs"] == 1
    [piece] = [p for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == "r"]
    assert (piece["lo"], piece["hi"], piece["credits"]) == (end["at"], end["at"], 2.0)


def look_session(sid: str, look: str, *checkpoints: str) -> None:
    """A Spotter look's SDK session, noted in Retro's manifest as ``spotter_look`` notes it, and its runtime's log."""
    who = {"kind": "spotter", "role": "spotter", "job": "", "worktree": "/looks/look-x", "look": look}
    assert chatlogs.registered(sid, who)
    runtime_log(sid, *checkpoints)


def spotter_spend(found: list[dict] | None = None, by: str = "project") -> tuple[list[tuple], int, float]:
    """The Spotter's spend as the Metrics page shows it: its rows (label, credits, runs), runs and credits."""
    assert spend_ledger.WRITER.settled(5)
    said = spend_metrics.query(spend_metrics.pieces() if found is None else found, tz=UTC_ZONE, agent="spotter", by=by)
    rows = [(r["label"], r["credits"], r["runs"]) for r in said["rows"]]
    return rows, said["totals"]["runs"], said["totals"]["credits"]


def test_a_replay_look_only_the_manifest_names_is_recovered_once_under_an_unknown_project(project) -> None:
    """A crash lost the look's own lines and cases result; recover each retry as one run of the same look."""
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.1e9))
    look_session("spotter-b", "L1", checkpoint("2026-10-28T09:01:00Z", 0.2e9))
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 3, "spotter": 0, "logs": 2}
    assert spotter_spend() == ([("Project unknown", 0.3, 2)], 2, 0.3)
    [piece] = [p for p in spend_shares.derive(spend_ledger.lines()) if p["session"] == "spotter-a"]
    assert (piece["run"], piece["look"], piece["job"], piece["incomplete"]) == ("log:spotter-a", "L1", "look", True)
    looks = {(p["run"], p["look"], p["incomplete"]) for p in spend_shares.derive(spend_ledger.lines())
             if p["role"] == "spotter"}  # fmt: skip
    assert looks == {("log:spotter-a", "L1", True), ("log:spotter-b", "L1", True)}
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}
    assert spotter_spend() == ([("Project unknown", 0.3, 2)], 2, 0.3)


@pytest.mark.parametrize("order", ["start, end", "end, start"])
def test_a_recovered_look_sessions_own_lines_arriving_later_join_its_run(project, order) -> None:
    """The ledger's writer kept the look's lines and wrote them after a pass had recovered its session."""
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    spend_reconcile.run([(project, None)])
    assert spotter_spend()[1:] == (1, 0.3)

    def start() -> None:
        spend_ledger.started("R", "spotter-a", agent="spotter", job="look", model="m1", before={}, look="L1")

    def end() -> None:
        spend_ledger.ended("R", "spotter-a", usage=used(0.3), ending="finished", look="L1")

    for write in (start, end) if order == "start, end" else (end, start):
        write()
    assert spotter_spend() == ([("No project (this machine)", 0.3, 1)], 1, 0.3)  # where its own lines say it ran
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}
    assert spotter_spend()[1:] == (1, 0.3)


@pytest.mark.parametrize(("owner", "when", "label"), [
    ("record", "before recovery", "shop"),
    ("record", "after recovery", "shop"),
    ("cases run", "after recovery", "No project (this machine)"),
])  # fmt: skip
def test_a_known_owner_places_recovered_spend_through_the_metrics_cache(project, owner, when, label) -> None:
    """A record known before recovery owns its log; a later record or cases run must move cached spend."""

    def write_owner() -> None:
        if owner == "record":
            records(look_record("L1", credits=0.3, credits_known=True, sdk_sessions=["spotter-a"]))
        else:
            report = {"id": "L1", "sdk_sessions": ["spotter-a"], "credits": 0.3, "credits_known": True, "limit": 1.0,
                      "stopped": "", "stopped_by": ""}  # fmt: skip
            cases.append("runs.jsonl", {"id": "r-1", "kind": "regression", "looks": [report], "result": "passed"})

    if when == "before recovery":
        write_owner()
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    spend_reconcile.run([(project, None)])
    if when == "after recovery":
        assert spotter_spend() == ([("Project unknown", 0.3, 1)], 1, 0.3)
        write_owner()
        assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 1}
    assert spotter_spend() == ([(label, 0.3, 1)], 1, 0.3)
    assert spend_reconcile.run([(project, None)])["imported"] == {"changes": 0, "spotter": 0, "logs": 0}


def recorded(monkeypatch) -> list[dict]:
    """The lines the ledger's writer is given, in memory, in the order given."""
    written: list[dict] = []
    monkeypatch.setattr(spend_ledger, "put", written.append)
    return written


def spotter_view(lines: list[dict]) -> tuple[set[str], float, int]:
    """The Spotter's spend in *lines*: its projects, credits and runs."""
    pieces = [p for p in spend_shares.derive(lines) if p["role"] == "spotter"]
    spent = round(sum(p["credits"] or 0 for p in pieces), 6)
    return {p["project"] for p in pieces}, spent, len({p["run"] for p in pieces})


def test_a_looks_own_lines_written_before_its_recovery_keep_its_place(shop, monkeypatch) -> None:
    """Sol's counterexample: a pass snapshots the ledger, the writer then appends the look's own lines, and the pass
    appends its recovery after them: the recovered line's place and run overrode the look's own."""
    written, place = recorded(monkeypatch), Where.of(shop)
    places = {shop.root.name: place}
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    checked: dict = {}
    pending: dict = {}
    recovered = spend_logs.found([], places, checked, pending)  # its snapshot lacked the look's lines
    spend_ledger.started("R", "spotter-a", agent="spotter", job="look", model="m1", before={}, place=place, look="L1")
    spend_ledger.ended("R", "spotter-a", usage=used(0.3), ending="finished", place=place, look="L1")
    lines = [*written, *recovered]
    assert spotter_view(lines) == ({"shop"}, 0.3, 1)
    records(look_record("L1", credits=0.3, credits_known=True, sdk_sessions=["spotter-a"]))
    checked |= pending
    lines += spend_logs.found(lines, places, checked, {})  # the next pass, the log unchanged
    assert spotter_view(lines) == ({"shop"}, 0.3, 1)


def test_a_looks_delayed_start_after_two_recovered_checkpoints_is_one_run(shop, monkeypatch) -> None:
    """Sol's counterexample: the second checkpoint's continuation kept the recovered run's id and no place, so a
    delayed start alone made shop 0.1 in its run and Project unknown 0.2 in log:spotter-a."""
    written, place = recorded(monkeypatch), Where.of(shop)
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.1e9),
                 checkpoint("2026-10-28T09:20:00Z", 0.3e9))  # fmt: skip
    recovered = spend_logs.found([], {shop.root.name: place}, {}, {})
    assert len(recovered) == 2
    spend_ledger.started("R", "spotter-a", agent="spotter", job="look", model="m1", before={}, place=place, look="L1")
    lines = [*recovered, *written]  # its end never came
    assert spotter_view(lines) == ({"shop"}, 0.3, 1)
    pieces = sorted((p["run"], p["lo"], p["hi"], round(p["credits"], 6)) for p in spend_shares.derive(lines))
    assert pieces == [("R", "2026-10-28T09:00:00+00:00", "2026-10-28T09:00:00+00:00", 0.1),
                      ("R", "2026-10-28T09:00:00+00:00", "2026-10-28T09:20:00+00:00", 0.2)]  # fmt: skip


@pytest.mark.parametrize("order", ["recovered, end", "end, recovered"])
def test_a_looks_own_end_alone_keeps_the_agent_its_recovery_named(shop, monkeypatch, order) -> None:
    """Sol's counterexample: an own end line names no agent, and the recovered line's was dropped with its place, so
    the look's 0.3 credits fell out of the spotter agent's metrics."""
    written, place = recorded(monkeypatch), Where.of(shop)
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    recovered = spend_logs.found([], {shop.root.name: place}, {}, {})
    spend_ledger.ended("R", "spotter-a", usage=used(0.3), ending="finished", place=place, look="L1")  # its start lost
    lines = [*recovered, *written] if order == "recovered, end" else [*written, *recovered]
    assert spotter_spend(spend_shares.derive(lines)) == ([("shop", 0.3, 1)], 1, 0.3)


@pytest.mark.parametrize("order", ["start first", "start last"])
def test_a_looks_own_agent_wins_over_the_one_its_recovery_named(shop, monkeypatch, order) -> None:
    written, place = recorded(monkeypatch), Where.of(shop)
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    recovered = spend_logs.found([], {shop.root.name: place}, {}, {})
    spend_ledger.started("R", "spotter-a", agent="retro-review", job="", model="m1", before={}, place=place, look="L1")
    lines = [*written, *recovered] if order == "start first" else [*recovered, *written]
    assert {p["role"] for p in spend_shares.derive(lines)} == {"retro-review"}


def test_a_record_file_cut_inside_a_character_still_names_the_owners_of_its_whole_lines(shop) -> None:
    """CodeRabbit's review: a records file whose last line was cut inside a multibyte character raised out of the
    log source, so no session was recovered that pass."""
    rec = look_record("L1", credits=0.3, credits_known=True, sdk_sessions=["spotter-a"])
    cut = json.dumps(look_record("L2", note="déjà vu"), ensure_ascii=False).encode()
    records(rec, tail=cut[: cut.index(b"\xc3") + 1])
    look_session("spotter-a", "L1", checkpoint("2026-10-28T09:00:00Z", 0.3e9))
    found = spend_logs.found([], {shop.root.name: Where.of(shop)}, {}, {})
    assert [(x["project"], x["session"]) for x in found] == [("shop", "spotter-a")]


def changed(tmp_path: Path, spend: Spend, *events: dict) -> Store:
    store = Store(tmp_path / "projects" / "fedcba9876543210", None, "shop")
    store.write(Lock("c1"), Change(slug="c1", spend=spend))
    for e in events:
        store.log(Lock("c1"), "c1", e)
    return store


def test_a_step_stopped_at_its_credit_limit_before_the_ledger_is_a_reached_stop(tmp_path) -> None:
    """Copilot's review: its ending was kept, its stop not, so the stopped-only filter and its total left it out."""
    store = changed(tmp_path, Spend().plus(used(2.0), "s1"), {"event": "step", "at": "2026-10-20T10:00:00+00:00",
                    "session": "s1", "kind": "build", "usage": used(2.0), "ending": "credit-limit"})  # fmt: skip
    spend_reconcile.run([(store, None)])
    assert spend_ledger.WRITER.settled(5)
    [piece] = spend_shares.derive(spend_ledger.lines())
    assert (piece["stopped"], piece["stopped_by"], piece["limit"]) == ("reached", "session", None)
    stopped = spend_metrics.query(spend_metrics.pieces(), tz=UTC_ZONE, stopped=True)["totals"]
    assert (stopped["credits"], stopped["runs"]) == (2.0, 1)


def test_a_changes_unread_sessions_are_unknown_or_lower_bounds_until_their_logs_complete_them(tmp_path) -> None:
    """Copilot's review: s3, never read, vanished; s1's mark of 3, read again without success, counted as complete;
    and neither log was read for them."""
    spend = Spend().plus(used(3.0), "s1").plus({"error": "TimeoutError"}, "s1").plus({"error": "TimeoutError"}, "s3")
    unread = {"event": "step", "at": "2026-10-20T10:00:00+00:00", "session": "s3", "kind": "review",
              "usage": {"error": "TimeoutError"}, "ending": "result"}  # fmt: skip
    store = changed(tmp_path, spend, unread)
    assert spend_reconcile.run([(store, None)])["imported"]["changes"] == 2
    assert spend_ledger.WRITER.settled(5)

    def seen() -> dict:
        assert spend_ledger.WRITER.settled(5)
        return {p["session"]: (p["kind"], p["credits"], p["incomplete"], p["role"])
                for p in spend_shares.derive(spend_ledger.lines())}  # fmt: skip

    assert seen() == {"s1": ("run", 3.0, True, ""), "s3": ("unknown", None, False, "reviewer")}
    runtime_log("s1", shutdown("2026-10-20T10:30:00Z", 4e9))
    runtime_log("s3", shutdown("2026-10-20T10:40:00Z", 1.5e9))
    assert spend_reconcile.run([(store, None)])["imported"]["logs"] == 2
    assert seen() == {"s1": ("run", 4.0, False, ""), "s3": ("run", 1.5, False, "reviewer")}


def solo_pieces() -> list[tuple]:
    assert spend_ledger.WRITER.settled(5)
    return sorted((p["lo"], p["hi"], p["credits"], p["uncertain"], p["incomplete"])
                  for p in spend_shares.derive(spend_ledger.lines()) if p["run"] == "log:solo")  # fmt: skip


def solo_manifest() -> None:
    manifest({"event": "started", "session": "solo", "kind": "review", "role": "curator"})


@pytest.mark.parametrize("reads", ["once", "as it grew"])
def test_a_plateau_keeps_its_spend_on_the_day_it_was_first_reached(reads) -> None:
    """Sol's counterexample: 3 credits on Oct 1, then a shutdown of 3 on Oct 2, dated all 3 on Oct 2."""
    solo_manifest()
    runtime_log("solo", checkpoint("2026-10-01T22:00:00Z", 3e9))
    if reads == "as it grew":
        assert spend_reconcile.run([])["imported"]["logs"] == 1
    logged("solo", shutdown("2026-10-02T09:00:00Z", 3e9))
    spend_reconcile.run([])
    assert solo_pieces() == [("2026-10-01T22:00:00+00:00", "2026-10-01T22:00:00+00:00", 3.0, [], False)]
    found = spend_metrics.pieces()
    days = [spend_metrics.query(found, tz=UTC_ZONE, start=date(2026, 10, d), end=date(2026, 10, d + 1))["totals"]
            for d in (1, 2)]  # fmt: skip
    assert [d["credits"] for d in days] == [3.0, 0]


def test_a_shutdown_lower_than_a_checkpoint_keeps_the_higher_as_a_lower_bound() -> None:
    """Sol's counterexample: 3 credits, then a shutdown reporting 2 in the same quarter hour, recorded 2 as complete."""
    solo_manifest()
    runtime_log("solo", checkpoint("2026-10-01T10:00:00Z", 3e9), shutdown("2026-10-01T10:05:00Z", 2e9))
    assert spend_reconcile.run([])["imported"]["logs"] == 1
    assert solo_pieces() == [("2026-10-01T10:00:00+00:00", "2026-10-01T10:00:00+00:00", 3.0, [], True)]


def test_an_earlier_read_then_a_failed_one_is_a_lower_bound_until_the_log_completes_it(tmp_path) -> None:
    """Sol's counterexample: a step's event read 3, its resume's read failed; the event alone was imported, as complete,
    and the log was never read for it."""
    spend = Spend().plus(used(3.0), "s1").plus({"error": "TimeoutError"}, "s1")
    read = {"event": "step", "at": "2026-10-20T10:00:00+00:00", "session": "s1", "kind": "build", "usage": used(3.0),
            "ending": "result"}  # fmt: skip
    failed = read | {"at": "2026-10-20T11:00:00+00:00", "usage": {"error": "TimeoutError"}}
    store = changed(tmp_path, spend, read, failed)

    def s1() -> list[tuple]:
        assert spend_ledger.WRITER.settled(5)
        return [(p["lo"], p["hi"], p["credits"], p["incomplete"]) for p in spend_shares.derive(spend_ledger.lines())
                if p["session"] == "s1"]  # fmt: skip

    assert spend_reconcile.run([(store, None)])["imported"]["changes"] == 2  # its event and its lower-bound mark
    assert s1() == [("2026-10-20T10:00:00+00:00", "2026-10-20T10:00:00+00:00", 3.0, True)]
    runtime_log("s1", checkpoint("2026-10-20T10:00:00Z", 3e9), shutdown("2026-10-20T11:30:00Z", 4e9))
    assert spend_reconcile.run([(store, None)])["imported"]["logs"] >= 1
    assert s1() == [  # what the resume spent lies after the event, its time otherwise unknown
        ("2026-10-20T10:00:00+00:00", "2026-10-20T10:00:00+00:00", 3.0, False),
        ("2026-10-20T10:00:00+00:00", None, 1.0, False),
    ]  # fmt: skip
