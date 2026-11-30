"""Retro's job in the machine host (#715): leases per paid call, recovery, triggers, eligibility and pruning."""

import asyncio
import dataclasses
import fcntl
import gzip
import json
import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tests import retro_fixture as syn

from owlbear_decisions import new_id
from owlbear_delivery_next.change_contracts.decision_records import BriefDecision
from owlbear_delivery_next.change_contracts.models import Brief, Change, Criterion, Exit, Inputs, Names, Outcome, Review
from owlbear_delivery_next.improvement import (
    assumptions,
    cases,
    chatlogs,
    retro_evidence,
    retro_judge,
    retro_regrade,
    retro_store,
    retro_units,
    spotter,
)
from owlbear_delivery_next.improvement import retro_proposals as props
from owlbear_delivery_next.local_system import codebase, maintenance
from owlbear_delivery_next.local_system.slots import Slots
from owlbear_delivery_next.machine_host import cases_job, retro_inputs, retro_job
from owlbear_delivery_next.machine_host.auto_update import IDLE_FOR
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.machine_host.retro_inputs import pinned
from owlbear_delivery_next.machine_host.retro_job import LINGERING, RetroJob, Seams
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import spotter_look
from owlbear_delivery_next.state_store import machine_settings
from owlbear_delivery_next.state_store.store import Store


def _owner(*, closed=False):
    return maintenance.Maintenance(Slots(lambda: 2, closed=closed), boot=lambda: 10.0, observe=lambda *_: False)


def test_a_dead_owners_retro_lease_reloads_held_with_its_slot():
    owner = _owner()
    assert owner.slots.take("retro", "retro:b-2", 1, 1) == 1
    owner.begin("retro", "retro:b-2", "retro", "")
    restarted = _owner(closed=True)
    restarted.slots.open()
    assert restarted.holding("retro") == ["retro"]
    assert restarted.slots.take("retro", "retro:b-3", 1, 1) == 0


class Dead(BaseException):
    """The host died here: nothing after it runs, no ``finally`` of the job's own included."""


def _die(*_a, **_k):
    raise Dead


def _evidence(message):
    return json.loads(message.split("```json\n")[-1].rsplit("\n```", 1)[0])


class Asker:
    """``retro_review.asked``: each call costs *cost* credits and grades every record it is shown, finding nothing."""

    def __init__(self, cost=1.0, during=None):
        self.cost, self.during, self.seen, self.messages = cost, during, [], []

    async def __call__(self, message, meter, _role, *, agent, seconds):
        assert seconds == 60.0
        self.seen.append(agent)
        self.messages.append(message)
        if self.during:
            self.during(len(self.seen))
        share = meter.part()
        share.call(self.cost)
        share.ended(self.cost, confirmed=True)
        grades = [{"record": r["id"], "grade": "worth-it"} for r in _evidence(message).get("records", ())]
        return json.dumps({"findings": [], "grades": grades})


@pytest.fixture
def said(monkeypatch):
    """The machine's settings as the job reads them, its limit and its roles."""
    found = SimpleNamespace(retro_after_change="off", retro_when_idle="off", enrolled_chats=[], limit=125.0)
    monkeypatch.setattr(machine_settings, "current", lambda: found)
    monkeypatch.setattr(cases_job, "limits", lambda: {"retro": found.limit})
    monkeypatch.setattr(retro_job, "session", lambda _agent: (None, 60.0))
    return found


def _job(asker, state=None, *, restarted=False, projects=None):
    state = state or SimpleNamespace(paused=False, fence="", idle=False)
    slots = Slots(lambda: 1, closed=restarted)
    owner = maintenance.Maintenance(slots, boot=lambda: 10.0, observe=lambda *_: False)  # its leases reloaded
    slots.open()
    seams = Seams(
        fenced=lambda: state.fence,
        paused=lambda: state.paused,
        asked=asker,
        idle=lambda: state.idle,
        projects=lambda: projects or {},
    )
    return RetroJob(slots, seams, owner)


SECRET = "ghp_" + "b" * 36
SHOWN = {"title": "a case", "body": "the look said nothing"}


def _runs():
    return list(retro_store.run_states().values())


@pytest.mark.parametrize("source", ["queued", "restored", "restored-unsettled"])
@pytest.mark.usefixtures("said")
def test_legacy_synthetic_work_is_ended_without_a_paid_call(source):
    if source == "queued":
        with retro_store.locked():
            retro_store.append("requests.jsonl", {"id": "legacy", "by": "owner", "synthetic": "large"})
    else:
        retro_store.run_event("legacy-run", "opened", unit="syn:large", provenance="synthetic", trigger="button",
                              limit=5.0)  # fmt: skip
        if source == "restored-unsettled":
            retro_store.run_event("legacy-run", "inflight", batch="old")

    job = _job(asker := Asker(), restarted=source != "queued")
    job.tick(0.0)

    [run] = _runs()
    result = (
        "stopped: unknown spend after an interruption"
        if source == "restored-unsettled"
        else (f"refused: {retro_store.SYNTHETIC_RETIRED}")
    )
    assert (run["result"], asker.seen, retro_store.queued()) == (
        result, [], [])  # fmt: skip
    if source == "restored-unsettled":
        assert run["known"] is False


def _large():
    return syn.specs("large")[0]


def _chat(tmp_path, sid, *, quiet_days=2):
    """A chat log of *sid* in the enrolled folder, quiet for *quiet_days*."""
    folder = tmp_path / "enrolled"
    folder.mkdir(exist_ok=True)
    log = chatlogs.state() / sid / "events.jsonl"
    log.parent.mkdir(parents=True)
    (log.parent / "workspace.yaml").write_text(f"cwd: {folder}\n")
    said = [("user.message", "fix the export"), ("assistant.message", "Fixed; the export tests pass.")]
    log.write_text("".join(json.dumps({"type": t, "data": {"content": c}}) + "\n" for t, c in said))
    at = (datetime.now(UTC) - timedelta(days=quiet_days)).timestamp()
    os.utime(log, (at, at))
    return str(folder)


def _finished_change(tmp_path, *, events=None, records=None):
    """A finished Change of project p1, finished after Retro started, with one captured session and one record of it."""
    retro_store.update(lambda t: t.update(watermark=(datetime.now(UTC) - timedelta(days=1)).isoformat()))
    place, sid = str(tmp_path / "wt" / "fix-it"), "s-build"
    chatlogs.root().mkdir(parents=True, exist_ok=True)
    (chatlogs.root() / "manifest.jsonl").write_text(
        json.dumps({"event": "started", "session": sid, "worktree": place, "role": "builder"}) + "\n"
    )
    folder = retro_units.folder(sid)
    folder.mkdir(parents=True)
    events = (
        events
        if events is not None
        else [
            {"id": "c" if t == "assistant.message" else "u", "type": t, "data": {"content": c}}
            for t, c in [("user.message", "add the week column"), ("assistant.message", "Added; the tests pass.")]
        ]
    )
    log = "".join(json.dumps(e) + "\n" for e in events)
    (folder / "log.jsonl.gz").write_bytes(gzip.compress(log.encode()))
    (folder / "sidecar.json").write_text(json.dumps({"session": sid, "provisional": False, "outputs": []}))
    record = {"id": "rec-c", "at": "2026-01-01T00:00:00+00:00", "look": "plan", "call": "c", "cutoff": 20}
    record |= {"category": "none", "project": "p1", "change": "fix-it", "step": "build", "session": sid}
    records = records if records is not None else [record]
    for r in records:
        card = r.pop("card", {})
        r.update(session=sid, step="build", project="p1", change="fix-it", provenance="real")
        (spotter.root() / "cards" / f"{r['id']}.json.gz").write_bytes(gzip.compress(json.dumps(card).encode()))
    (spotter.root() / "records-2026-01-01.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    change = Change(
        slug="fix-it",
        finished_at=datetime.now(UTC),
        names=Names(worktree=place),
        brief=Brief(outcome="a week column in the export", criteria=[Criterion(id="c1", text="weeks are ISO")]),
        reviews=[
            Review(
                commit="abc",
                tree="abc-tree",
                inputs=Inputs(),
                brief=0,
                verdict="fix",
                findings=["the week starts on Sunday"],
            )
        ],
        outcome=Outcome(exit=Exit.DONE, at=datetime.now(UTC)),
    )
    st = Store(tmp_path / "p1", name="p1")
    with st.lock(change.slug) as lock:
        st.write(lock, change)
    return {"p1": (st, None)}


def _large_change(tmp_path):
    """A real Change whose captured session has enough fixture events for two judging batches."""
    spec = _large()
    events, _ = syn.events(spec)
    return _finished_change(tmp_path, events=events, records=syn.records(spec))


def _large_chat(tmp_path, sid):
    """An enrolled chat with enough fixture events for two judging batches."""
    folder, spec = _chat(tmp_path, sid), _large()
    events, _ = syn.events(spec)
    log = chatlogs.state() / sid / "events.jsonl"
    log.write_text("".join(json.dumps(event) + "\n" for event in events))
    at = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(log, (at, at))
    records = syn.records(spec)
    for r in records:
        card = r.pop("card")
        r.update(session=sid, step="chat", provenance="real")
        (spotter.root() / "cards" / f"{r['id']}.json.gz").write_bytes(gzip.compress(json.dumps(card).encode()))
    (spotter.root() / "records-2026-01-01.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    retro_store.update(lambda t: t.update(watermark=(datetime.now(UTC) - timedelta(days=3)).isoformat()))
    return folder


def test_finished_change_journey(said, tmp_path):
    projects, said.retro_after_change = _finished_change(tmp_path), "on"
    st, _ = projects["p1"]
    with st.lock("fix-it") as lock:
        change = st.read("fix-it")
        change.brief.decisions.append(
            BriefDecision(id=new_id(), question="week start?", answer="Monday", origin="approved")
        )
        st.write(lock, change)
        for n in range(250):
            st.log(lock, "fix-it", {"event": "step", "n": n, "token": SECRET if n == 249 else ""})
    assert retro_evidence.plan("chg:p1:fix-it", projects)["judge_batches"] == 1

    job = _job(asker := Asker(), projects=projects)
    held = []
    asker.during = lambda _n: held.append(job.maintenance.holding("retro"))
    job.tick(0.0)

    [run] = _runs()
    assert (run["unit"], run["trigger"], run["result"]) == ("chg:p1:fix-it", "change", "judged")
    assert [g["grade"] for g in retro_store.grades(unit="chg:p1:fix-it")] == ["worth-it"]
    assert retro_store.units()["chg:p1:fix-it"]["revisions"][-1]["state"] == "judged"
    sent = _evidence(asker.messages[0])
    later = sent["parts"][0]["later"]
    assert "its brief: a week column" in later
    assert "finding: the week starts on Sunday" in later
    assert "decision (approved): week start? -> Monday" in sent["parts"][0]["later"]
    lines = sent["activity"].splitlines()
    assert ('"n": 249' in lines[-1], SECRET in sent["activity"]) == (True, False)
    assert len(lines) <= retro_evidence.EVENTS
    assert len(json.dumps(sent["activity"])) - 2 <= retro_evidence.ACTIVITY
    assert len(asker.messages) == 1
    assert len(held) == 1
    assert held[0]
    assert job.maintenance.holding("retro") == []
    again = _owner(closed=True)
    assert again.holding("retro") == []
    assert [(s["kind"], s["state"]) for s in again.read()["sessions"]] == [("retro", "released")]


# Interruptions, gates F1, H1 and J2


@pytest.mark.parametrize("when", ["after its session, before its settled line", "during its session"])
@pytest.mark.usefixtures("said")
def test_a_call_interrupted_unsettled_ends_its_run_stopped_on_restore_and_nothing_more_is_asked(when, tmp_path):
    projects = _large_change(tmp_path)
    first = Asker()
    job = _job(first, projects=projects)
    retro_store.request("owner", change="p1:fix-it")
    with pytest.MonkeyPatch.context() as dying:
        if when == "during its session":
            first.during = _die
            dying.setattr(job, "_released", lambda _lease: False)  # dead: its lease is never finished
        else:
            dying.setattr(retro_store, "keep", _die)
        with pytest.raises(Dead):
            job.tick(0.0)

    again = _job(later := Asker(), restarted=True, projects=projects)
    again.tick(1.0)

    [run] = _runs()
    assert (run["result"], later.seen) == ("stopped: unknown spend after an interruption", [])
    assert run["known"] is False
    [rev] = retro_store.units()["chg:p1:fix-it"]["revisions"]
    assert rev["state"] == "stopped"
    assert again.lingering() is (when == "during its session")
    assert again.working() == ([LINGERING] if again.lingering() else [])


@pytest.mark.usefixtures("said")
def test_a_run_whose_host_stopped_after_its_end_before_its_revision_settled_leaves_it_as_the_run_ended(tmp_path):
    projects = _large_change(tmp_path)
    retro_store.request("owner", change="p1:fix-it")
    real = retro_units.settle

    def dies_settling_its_end(uid, rev, state, **fields):
        if state == "judged":
            raise Dead
        real(uid, rev, state, **fields)

    with pytest.MonkeyPatch.context() as dying:
        dying.setattr(retro_units, "settle", dies_settling_its_end)
        with pytest.raises(Dead):
            _job(Asker(), projects=projects).tick(0.0)

    _job(Asker(), restarted=True, projects=projects).tick(1.0)
    [rev] = retro_store.units()["chg:p1:fix-it"]["revisions"]
    assert (rev["state"], rev["result"]) == ("judged", "judged")


def test_a_button_retry_owns_the_revision_it_takes_again_so_a_stop_before_settling_leaves_it_as_the_retry_ended(
    said, tmp_path
):
    projects, said.retro_after_change = _finished_change(tmp_path), "on"

    def breaks(_n):
        raise RuntimeError

    _job(Asker(during=breaks), projects=projects).tick(0.0)
    retro_store.request("owner", change="p1:fix-it")
    real = retro_units.settle

    def dies_settling_its_end(uid, rev, state, **fields):
        if state == "judged":
            raise Dead
        real(uid, rev, state, **fields)

    with pytest.MonkeyPatch.context() as dying:
        dying.setattr(retro_units, "settle", dies_settling_its_end)
        with pytest.raises(Dead):
            _job(Asker(), projects=projects).tick(1.0)
    _job(Asker(), restarted=True, projects=projects).tick(2.0)

    first, retry = _runs()
    assert (first["result"] != "judged", retry["result"]) == (True, "judged")
    [rev] = retro_store.known()["chg:p1:fix-it"]["revisions"]
    assert (rev["state"], rev["run"]) == ("judged", retry["id"])


def _historical_correction(tmp_path):
    spec = _large()
    events, _ = syn.events(spec)
    records = syn.records(spec) + [
        {"id": f"tool-{n}", "look": "sample", "category": "none", "cutoff": n, "call": e["data"]["toolCallId"]}
        for n, e in enumerate(events, 1)
        if e["type"] == "tool.execution_complete"
    ]
    projects = _finished_change(tmp_path, events=events, records=records)
    retro_store.request("owner", change="p1:fix-it")
    _job(Asker(), projects=projects).tick(0.0)
    originals = retro_store.lines("grades.jsonl")
    for grade in originals:
        grade.pop("evidence_contract", None)
        grade["cutoff"] += 1000  # the historical live callback coordinate, not the persisted moment
    (retro_store.place() / "grades.jsonl").write_text("".join(json.dumps(g) + "\n" for g in originals))
    historical = (retro_store.place() / "grades.jsonl").read_bytes()
    return projects, originals, historical, retro_store.known()


def test_a_run_interrupted_between_settled_calls_resumes_on_what_is_left_of_its_limit(said, tmp_path):
    projects, originals, historical, before = _historical_correction(tmp_path)
    said.limit, said.retro_when_idle = 0.5, "on"
    retro_regrade.queue("owner", "chg:p1:fix-it", projects)
    _job(Asker(), projects=projects).tick(0.0)
    assert "automatic correction held: no grades corrected" in _runs()[-1]["result"]
    _job(held := Asker(), SimpleNamespace(paused=False, fence="", idle=True), restarted=True, projects=projects).tick(
        1.0
    )
    assert (len(_runs()), held.seen, (retro_store.place() / "grades.jsonl").read_bytes()) == (2, [], historical)
    said.limit = 1.5
    first, calls = Asker(), []
    real = retro_store.run_event

    def dies_at_the_second_call(run, event, **fields):
        calls.extend([event] if event == "inflight" else [])
        if len(calls) == 2:
            raise Dead
        real(run, event, **fields)

    retro_regrade.queue("owner", "chg:p1:fix-it", projects)
    with pytest.MonkeyPatch.context() as dying:
        dying.setattr(retro_store, "run_event", dies_at_the_second_call)
        with pytest.raises(Dead):
            _job(first, projects=projects).tick(0.0)

    _job(later := Asker(), restarted=True, projects=projects).tick(1.0)

    _, _, run = _runs()
    assert (first.seen, later.seen) == (["retro"], ["retro"])  # the first batch replayed, not asked again
    assert run["result"] == "stopped: an answer was cut off at the credit limit"
    assert (run["spent"], run["calls"]) == (2.0, 2)
    assert retro_store.known() == before  # correcting grades never settles the original unit again
    remaining = retro_regrade.plan("chg:p1:fix-it", projects)["corrections"]
    assert 0 < len(remaining) < len(originals)
    assert (retro_store.place() / "grades.jsonl").read_bytes().startswith(historical)
    state = SimpleNamespace(paused=False, fence="", idle=False)
    idle = _job(asker := Asker(), state, projects=projects)
    idle.tick(2.0)
    assert (len(_runs()), asker.seen, retro_store.queued()) == (3, [], [])
    state.idle = True
    idle.tick(3.0)
    _, _, _, corrected = _runs()
    assert (
        corrected["id"] != run["id"],
        corrected["trigger"],
        corrected["mode"],
        corrected["limit"],
        corrected["rev"],
    ) == (True, "idle", "correct-grades", said.limit, run["rev"])
    assert set(corrected["records"]) == set(remaining)
    assert {r["id"] for message in asker.messages for r in _evidence(message)["records"]} == set(remaining)
    assert retro_regrade.plan("chg:p1:fix-it", projects)["records"] == 0
    assert retro_store.known() == before
    assert (retro_store.place() / "grades.jsonl").read_bytes().startswith(historical)
    idle.tick(4.0)
    assert (len(_runs()), len(retro_store.grades()), props.folded()) == (4, len(originals), {})


# Eligibility at the call, gate J3


@pytest.mark.parametrize(
    ("change", "why"),
    [("unenrolled", "it is not an enrolled chat"), ("resumed", "it is active again; it is taken once it is quiet")],
)
def test_a_chat_unenrolled_or_resumed_while_its_run_waits_for_a_slot_is_refused_unread(
    said, tmp_path, monkeypatch, change, why
):
    said.enrolled_chats = [_chat(tmp_path, "c1")]
    job = _job(asker := Asker())
    assert job.slots.take("retro", "other", 1, 1) == 1
    real = job.slots.take

    def take(share, key, *args, **kwargs):
        got = real(share, key, *args, **kwargs)
        if key.startswith("retro:open") and not got:  # queued behind "other": changed, then granted
            if change == "unenrolled":
                said.enrolled_chats = []
            else:
                os.utime(chatlogs.state() / "c1" / "events.jsonl")
            job.slots.give("retro", "other")
        return got

    monkeypatch.setattr(job.slots, "take", take)
    retro_store.request("owner", chat="c1")
    job.tick(0.0)

    [run] = _runs()
    assert (run["result"], asker.seen) == (f"refused: {why}", [])
    assert not retro_units.folder("c1").exists()
    assert "chat:c1" not in retro_store.known()


def test_a_judged_chat_whose_log_was_replaced_by_a_shorter_one_is_not_read_again(said, tmp_path):
    said.enrolled_chats, said.retro_when_idle = [_chat(tmp_path, "c1")], "on"
    retro_store.update(lambda t: t.update(watermark=(datetime.now(UTC) - timedelta(days=3)).isoformat()))
    job = _job(asker := Asker(), SimpleNamespace(paused=False, fence="", idle=True))
    job.tick(0.0)
    taken = retro_units.fingerprint("c1")
    log = chatlogs.state() / "c1" / "events.jsonl"
    log.write_text(json.dumps({"type": "user.message", "data": {"content": "hi"}}) + "\n")
    at = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(log, (at, at))
    job.tick(1.0)
    retro_store.request("owner", chat="c1")
    job.tick(2.0)

    runs = _runs()
    assert [r["result"] for r in runs][1:] == [
        "refused: its log is shorter than revision r1 took: it was replaced, and a replaced chat is not read again"
    ]
    assert (len(asker.seen), retro_units.fingerprint("c1")) == (1, taken)
    assert [r["rev"] for r in retro_store.known()["chat:c1"]["revisions"]] == ["r1"]


def test_the_button_never_reads_one_of_owlbears_own_sessions(said, tmp_path):
    said.enrolled_chats = [_chat(tmp_path, "c2")]
    chatlogs.root().mkdir(parents=True, exist_ok=True)
    with (chatlogs.root() / "manifest.jsonl").open("a") as out:
        out.write(json.dumps({"event": "started", "session": "c2", "worktree": "/w"}) + "\n")
    retro_store.request("owner", chat="c2")
    _job(asker := Asker()).tick(0.0)

    [run] = _runs()
    assert run["result"].startswith("refused: ")
    assert (asker.seen, retro_units.folder("c2").exists()) == ([], False)


# Triggers, switches, the fence, drain and an unconfirmed end, gate H8


def test_idle_means_no_other_work_for_a_while_retros_own_run_aside():
    m = SimpleNamespace(auto=SimpleNamespace(mono=lambda: 10_000.0, last_use=0.0), updating=False, ending=False)
    m.slots, m.paused, m.lock, m.say, m.projects, m.work = Slots(lambda: 1), False, threading.Lock(), str, {}, []
    m.maintenance = maintenance.Maintenance(m.slots, boot=lambda: 10.0, observe=lambda *_: False)
    m.busy = lambda: m.work
    job = RetroJob.attach(m, str)
    m.work = ["p: builder of x"]
    assert not job.seams.idle()
    m.work, job.running = ["Retro: chat:c1"], "chat:c1"
    assert job.seams.idle()
    m.auto.last_use = 10_000.0 - IDLE_FOR + 1
    assert not job.seams.idle()


@pytest.mark.parametrize(
    "case",
    [("off", False, True, False), ("on", True, True, False), ("paused", True, True, True), ("on", False, False, False)],
)
def test_chats_are_looked_for_only_when_their_switch_allows_it_and_owlbear_is_idle(said, monkeypatch, case):
    switch, paused, idle, looked = case
    said.retro_when_idle, seen = switch, []
    monkeypatch.setattr(retro_units, "due_chats", lambda *_a, **_k: seen.append("looked") or [])
    _job(Asker(), SimpleNamespace(paused=paused, fence="", idle=idle)).tick(0.0)
    assert bool(seen) is looked


def test_a_late_record_whose_grade_only_run_failed_waits_for_the_button_and_later_ones_are_graded_again(said, tmp_path):
    said.retro_after_change, projects = "on", _finished_change(tmp_path)
    job = _job(asker := Asker(), projects=projects)
    job.tick(0.0)
    late = {"id": "rec-d", "at": "2026-01-01T00:01:00+00:00", "look": "plan", "call": "c", "cutoff": 2}
    late |= {"category": "none", "project": "p1", "change": "fix-it", "step": "build", "session": "s-build"}
    with (spotter.root() / "records-2026-01-01.jsonl").open("a") as out:
        out.write(json.dumps(late) + "\n")

    def broken(_n):
        msg = "the session broke"
        raise RuntimeError(msg)

    asker.during = broken
    job.tick(1.0)
    job.tick(2.0)
    assert [(r["mode"], r["result"].split(":")[0]) for r in _runs()] == [("judge", "judged"), ("grade-only", "stopped")]
    asker.during = None
    retro_store.request("owner", change="p1:fix-it")
    job.tick(3.0)
    assert [(r["mode"], r["trigger"], r["result"]) for r in _runs()][2:] == [("grade-only", "button", "judged")]
    assert "rec-d" in retro_store.graded()
    with (spotter.root() / "records-2026-01-01.jsonl").open("a") as out:
        out.write(json.dumps(late | {"id": "rec-e"}) + "\n")
    job.tick(4.0)
    job.tick(5.0)
    assert [(r["mode"], r["trigger"], r["result"]) for r in _runs()][3:] == [("grade-only", "change", "judged")]


class Reviewer(Asker):
    """Grades every record wrong; its review calls fail while *broken*."""

    def __init__(self):
        super().__init__()
        self.broken = False

    async def __call__(self, message, meter, role, *, agent, seconds):
        await super().__call__(message, meter, role, agent=agent, seconds=seconds)
        if agent == "retro-review":
            if self.broken:
                msg = "the review session broke"
                raise RuntimeError(msg)
            return json.dumps({"verdict": "survive", "why": "it holds", "risks": [], "publishable": SHOWN})
        grades = [
            {"record": r["id"], "grade": "wrong", "call": "hand-off-fitness"} for r in _evidence(message)["records"]
        ]
        return json.dumps({"findings": [], "grades": grades})


def test_a_chats_grade_only_run_stopped_in_review_is_finished_by_the_button_without_grading_again(said, tmp_path):
    said.enrolled_chats, said.retro_when_idle = [_chat(tmp_path, "c4")], "on"
    retro_store.update(lambda t: t.update(watermark=(datetime.now(UTC) - timedelta(days=3)).isoformat()))
    job = _job(asker := Reviewer(), SimpleNamespace(paused=False, fence="", idle=True))
    job.tick(0.0)
    late = {"id": "rec-e", "at": "2026-01-01T00:01:00+00:00", "look": "handoff", "call": "e", "cutoff": 2}
    with (spotter.root() / "records-2026-01-01.jsonl").open("a") as out:
        out.write(json.dumps(late | {"category": "none", "step": "chat", "session": "c4"}) + "\n")
    asker.broken = True
    job.tick(1.0)
    job.tick(2.0)
    assert [(r["mode"], r["result"].split(":")[0]) for r in _runs()] == [("judge", "judged"), ("grade-only", "stopped")]
    assert ("rec-e" in retro_store.graded(), len(props.due_reviews())) == (True, 1)
    asker.broken, graded = False, asker.seen.count("retro")

    retro_store.request("owner", chat="c4")
    job.tick(3.0)

    assert [(r["mode"], r["trigger"], r["result"]) for r in _runs()][2:] == [("grade-only", "button", "judged")]
    assert (asker.seen.count("retro"), props.due_reviews()) == (graded, [])
    assert [(p["kind"], p["state"], p["verdict"]) for p in props.proposals()] == [
        ("spotter-case", "waiting", "survive")
    ]


@pytest.mark.usefixtures("said")
def test_the_button_runs_while_paused_and_switched_off_but_never_through_the_fence(tmp_path):
    state = SimpleNamespace(paused=True, fence="curation is running", idle=False)
    job = _job(asker := Asker(), state, projects=_finished_change(tmp_path))
    rid = retro_store.request("owner", change="p1:fix-it")
    job.tick(0.0)
    assert ([r["id"] for r in retro_store.queued()], asker.seen, _runs()) == ([rid], [], [])
    state.fence = ""
    job.tick(1.0)
    [run] = _runs()
    assert (run["trigger"], run["result"], retro_store.queued()) == ("button", "judged", [])


@pytest.mark.usefixtures("said")
def test_drain_cancels_the_running_call_and_keeps_how_its_run_ended(monkeypatch, tmp_path):
    started = threading.Event()

    async def slow(_message, meter, _role, **_kw):
        share = meter.part()
        share.call(1.0)
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            share.ended(1.0, confirmed=True)

    monkeypatch.setattr(retro_job, "EVERY", 0.01)
    job, stopping = _job(slow, projects=_finished_change(tmp_path)), threading.Event()
    retro_store.request("owner", change="p1:fix-it")
    job.start(stopping, time.monotonic)
    assert started.wait(10)
    stopping.set()
    assert job.drain(10)
    [run] = _runs()
    assert (run["result"], run["spent"]) == ("stopped: OwlBear stopped", 1.0)
    assert not job.lingering()


@pytest.mark.parametrize("unit", ["large", "short"])  # its first call of several, its only call
@pytest.mark.usefixtures("said")
def test_an_unconfirmed_runtime_end_keeps_its_lease_and_ends_the_run_stopped(unit, tmp_path):
    projects = _large_change(tmp_path) if unit == "large" else _finished_change(tmp_path)
    job = _job(asker := Asker(during=lambda _n: spotter_look.UNENDED.get().append("retro-session")), projects=projects)
    retro_store.request("owner", change="p1:fix-it")
    job.tick(0.0)
    [run] = _runs()
    assert (run["result"], asker.seen) == ("stopped: runtime end unconfirmed", ["retro"])
    assert job.working() == [LINGERING]
    retro_store.request("owner", chat="another-chat")
    job.tick(1.0)
    assert (len(_runs()), len(retro_store.queued())) == (1, 1)  # no Retro call starts until Maintenance recovers it


@pytest.mark.parametrize("site", ["a role cannot be read", "a runtime's end is not confirmed", "the judge fails"])
@pytest.mark.usefixtures("said")
def test_a_retro_run_keeps_its_whole_reason(monkeypatch, whole_error, site, tmp_path):
    names, told = whole_error.splitlines(), []
    if site == "a role cannot be read":
        monkeypatch.setattr(retro_inputs, "session", lambda _agent: (_ for _ in ()).throw(ValueError(whole_error)))
    elif site == "the judge fails":

        def failing(_work):
            error = RuntimeError(whole_error)
            error.add_note("the runtime said more after the error")
            raise error

        monkeypatch.setattr(retro_judge, "run", failing)
    job = _job(Asker(during=lambda _n: spotter_look.UNENDED.get().extend(names)), projects=_finished_change(tmp_path))
    job.seams = dataclasses.replace(job.seams, say=told.append)
    retro_store.request("owner", change="p1:fix-it")
    job.tick(0.0)
    [run] = _runs()
    if site == "a role cannot be read":
        assert (run["result"], told) == (f"refused: ValueError: {whole_error}", [])
        return
    if site == "the judge fails":
        assert (run["unit"], run["trigger"], run["calls"], run["spent"], run["result"]) == (
            "chg:p1:fix-it",
            "button",
            0,
            0.0,
            f"failed: RuntimeError: {whole_error}\nthe runtime said more after the error",
        )
        return
    reason = f"the end of Retro sessions was not confirmed: {', '.join(names)}"
    [lease] = job.maintenance.read()["sessions"]
    assert (lease["reason"], told) == (reason, [f"Retro: {reason}; no Retro call starts until Maintenance recovers it"])


NOTE = "it was read while being rewritten"


def _noted(exc: Exception) -> Exception:
    exc.add_note(NOTE)
    return exc


@pytest.mark.parametrize("site", ["the Change", "the chat's log", "the due units", "Retro's manifest"])
@pytest.mark.usefixtures("said")
def test_a_button_run_whose_read_fails_keeps_the_whole_error_in_its_result(tmp_path, monkeypatch, whole_error, site):
    whole = f"{whole_error}\n{NOTE}"
    projects, request = _finished_change(tmp_path), {"change": "p1:fix-it"}
    st = projects["p1"][0]
    job = _job(Asker(), projects=projects)
    if site == "the Change":
        found = st.read
        reads = iter([found, lambda _s: (_ for _ in ()).throw(_noted(ValueError(whole_error)))])

        def read(slug):  # read once as due, then unreadable at the call
            return next(reads)(slug)

        st.read = read
        expected = f"refused: it cannot be read (ValueError: {whole})"
    elif site == "the chat's log":
        monkeypatch.setattr(machine_settings.current(), "enrolled_chats", [_chat(tmp_path, "c1")])
        request, log = {"chat": "c1"}, chatlogs.state() / "c1" / "events.jsonl"
        assert job.slots.take("retro", "other", 1, 1) == 1
        real = job.slots.take

        def take(share, key, *args, **kwargs):
            got = real(share, key, *args, **kwargs)
            if key.startswith("retro:open") and not got:  # due, then its log went while the run waited for a slot
                log.unlink()
                job.slots.give("retro", "other")
            return got

        monkeypatch.setattr(job.slots, "take", take)
        expected = f"refused: its log cannot be read (FileNotFoundError: [Errno 2] No such file or directory: '{log}')"
    elif site == "the due units":
        st.slugs = lambda: (_ for _ in ()).throw(_noted(OSError(whole_error)))
        expected = f"refused: OSError: {whole}"
    else:
        manifest = chatlogs.root() / "manifest.jsonl"
        manifest.unlink()
        manifest.mkdir()  # a folder where the manifest's file belongs
        error = f"IsADirectoryError: [Errno 21] Is a directory: '{manifest}'"
        expected = f"failed: RetroError: Retro's manifest cannot be read: {error}"
    retro_store.request("owner", **request)
    job.tick(0.0)
    [run] = _runs()
    assert run["result"] == expected


def test_the_machine_waits_for_retros_running_run():
    now = datetime.now(UTC)
    m = Machine(HostRecord(url="http://x/", token=uuid.uuid4().hex, pid=1, started_at=now, code=codebase.CURRENT))
    try:
        m.retro.running = "syn:large"
        assert "Retro: syn:large" in m.left()
        assert "Retro: syn:large" in m.busy()
    finally:
        m.retro.running = ""
        m.stop_all()


def test_idle_chat_journey(said, tmp_path):
    said.retro_when_idle = "on"
    said.enrolled_chats = [_large_chat(tmp_path, "large-chat")]
    state = SimpleNamespace(paused=False, fence="", idle=False)
    asker = Asker(during=lambda n: n == 1 and setattr(state, "idle", False))  # a builder starts after its first call
    job = _job(asker, state)
    job.tick(0.0)
    assert (_runs(), asker.messages, retro_units.folder("large-chat").exists()) == ([], [], False)
    state.idle = True
    job.tick(1.0)
    [run] = _runs()
    assert (run["state"], run["why"], run["calls"], len(asker.seen)) == ("waiting", "OwlBear is not idle", 1, 1)
    assert len(asker.messages) == 1
    saved = retro_store.lines("batches.jsonl")
    assert saved
    assert retro_store.grades()

    job.tick(2.0)
    assert (retro_store.run_states()[run["id"]]["state"], len(asker.seen)) == ("waiting", 1)
    assert retro_store.lines("batches.jsonl") == saved

    state.idle = True
    job.tick(3.0)
    run = retro_store.run_states()[run["id"]]
    assert (run["result"], run["trigger"], run["calls"]) == ("judged", "idle", 2)
    assert run["unit"] == "chat:large-chat"
    assert len(asker.messages) == 2
    assert retro_store.units()["chat:large-chat"]["revisions"][-1]["state"] == "judged"


@pytest.mark.parametrize("restarted", [False, True])
def test_a_waiting_run_asks_nothing_more_once_an_assumption_it_rests_on_is_retired(said, tmp_path, restarted):
    said.retro_after_change = "on"
    projects = _large_change(tmp_path)
    state = SimpleNamespace(paused=False, fence="", idle=False)
    asker = Asker(during=lambda n: n == 1 and setattr(state, "paused", True))
    job = _job(asker, state, projects=projects)
    job.tick(0.0)
    assumptions.reset()
    state.paused = False
    (_job(asker, state, restarted=True, projects=projects) if restarted else job).tick(1.0)

    [run] = _runs()
    assert run["result"].startswith("refused: it rests on retired assumptions (retro-segments-1")
    assert len(asker.seen) == 1


# A paused run and the button, gate L3


def test_a_paused_automatic_run_waits_while_the_button_runs_and_is_taken_over_with_its_spend(said, tmp_path):
    said.retro_after_change = "on"
    projects = _large_change(tmp_path)
    said.enrolled_chats = [_chat(tmp_path, "other-chat")]
    state = SimpleNamespace(paused=False, fence="", idle=False)
    asker = Asker(during=lambda n: n == 1 and setattr(state, "paused", True))  # paused after its first call
    job = _job(asker, state, projects=projects)
    job.tick(0.0)
    [paused] = _runs()
    assert (paused["state"], paused["why"], paused["spent"], paused["calls"]) == (
        "waiting",
        "OwlBear is paused",
        1.0,
        1,
    )

    retro_store.request("owner", chat="other-chat")
    job.tick(1.0)
    other = next(r for r in _runs() if r["id"] != paused["id"])
    assert (other["result"], retro_store.run_states()[paused["id"]]["state"]) == ("judged", "waiting")

    state.fence = "curation is running"
    retro_store.request("owner", change="p1:fix-it")
    job.tick(2.0)
    assert len(retro_store.queued()) == 1
    state.fence = ""
    job.tick(3.0)
    run = retro_store.run_states()[paused["id"]]
    assert (run["result"], run["trigger"], run["spent"], run["calls"]) == ("judged", "button", 2.0, 2)
    assert (len(_runs()), state.paused) == (2, True)
    graded = retro_store.grades(unit="chg:p1:fix-it")
    assert len(graded) == len(_large()["records"])


# Pruning, gate H4


@pytest.mark.usefixtures("said")
def test_capture_pruning_journey(monkeypatch):
    remove = chatlogs.prune

    def prune(*args):
        with (retro_store.place() / "judged.lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return remove(*args)

    monkeypatch.setattr(chatlogs, "prune", prune)
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    for sid in ("s-find", "s-case", "s-prop", "c-two", "s-ctl", "s-rec", "s-pil", "s-correct"):
        retro_units.folder(sid).mkdir(parents=True)
        (retro_units.folder(sid) / "log.jsonl.gz").write_bytes(b"x")
    judged = [{"rev": "r1", "state": "judged"}]

    def unit(sid, kind="change", revisions=judged):
        return {"kind": kind, "sessions": [sid], "provenance": "real", "judged_at": old, "revisions": revisions}

    r1 = {"rev": "r1", "state": "judged", "sha256": retro_units.fingerprint("c-two")["sha256"]}
    found = {"chg:p:find": unit("s-find"), "chg:p:case": unit("s-case"), "chg:p:prop": unit("s-prop")}
    found |= {"chat:c-two": unit("c-two", "chat", [r1, {"rev": "r2", "state": "open"}]), "chg:p:ctl": unit("s-ctl")}
    found["chg:p:correct"] = unit("s-correct")
    retro_store.update(lambda t: t["units"].update(found))
    retro_store.add_findings(
        [{"id": "f1", "unit": "chg:p:find", "sessions": ["s-find"]}, {"id": "f2", "unit": "chg:p:prop"}]
    )
    assert props.file("k", ["f2"], kind="lesson")
    cases.place().mkdir(parents=True)
    (cases.place() / "c-1.json").write_text(json.dumps({"provenance": {"record": {"session": "s-case"}}}))
    made = {"c-2": {"record": {"session": "s-rec"}}, "c-3": {"pilot": {"session": "s-pil"}}, "c-4": {"synthetic": "s"}}
    for cid, prov in made.items():
        (cases.place() / f"{cid}.json").write_text(json.dumps({"id": cid, "provenance": prov}))
    grade = {
        "id": "rg-correct",
        "record": "r-correct",
        "unit": "chg:p:correct",
        "session": "s-correct",
        "grade": "wrong",
    }
    retro_store.add_grades([grade])
    retro_store.request_correction("owner", "p:correct", "r1", {"r-correct": "rg-correct"})
    assert pinned() == {"s-find", "s-case", "s-prop", "s-rec", "s-pil", "s-correct"}
    assert "c-two" not in retro_inputs.judged_sessions()

    _job(Asker()).tick(0.0)

    kept = sorted(p.name for p in retro_units.folder("s-ctl").parent.iterdir() if not p.name.startswith("."))
    assert kept == ["c-two", "s-case", "s-correct", "s-find", "s-pil", "s-prop", "s-rec"]
    retro_store.add_grades([grade | {"id": "rg-correct-persisted-event-1", "supersedes": "rg-correct"}])
    assert "s-correct" not in pinned()
    assert not retro_inputs.prune(lambda _line: None)
    assert not retro_units.folder("s-correct").exists()


@pytest.mark.usefixtures("said")
def test_a_pass_whose_units_cannot_be_read_keeps_the_whole_error() -> None:
    job, told = _job(Asker()), []
    job.seams = dataclasses.replace(job.seams, say=told.append)
    retro_store.place().mkdir(parents=True, exist_ok=True)
    (retro_store.place() / "units.json").write_text("{x")
    passes = iter([False, True])  # one pass, then stop
    stopping = SimpleNamespace(wait=lambda _s: next(passes))

    job.loop(stopping, lambda: 0.0)

    bad = "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    assert told == [f"Retro failed: RetroError: Retro's units.json cannot be read: JSONDecodeError: {bad}"]
