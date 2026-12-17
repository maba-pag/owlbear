import importlib.util
import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import brief_review, chat_contract, failures
from owlbear_delivery_next.change_contracts.amend_tools import CandidateItem, CandidateResult, VerdictResult
from owlbear_delivery_next.change_contracts.amendment_records import Amending, Amendment
from owlbear_delivery_next.change_contracts.evidence import check_inputs, next_check
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, CheckResult, IntentItem
from owlbear_delivery_next.change_contracts.merge_records import Pullback
from owlbear_delivery_next.change_contracts.models import (
    VISUAL,
    Answer,
    Brief,
    Change,
    Criterion,
    Environment,
    ErrorKind,
    Exit,
    HandOver,
    Inputs,
    Intent,
    Names,
    Option,
    Outcome,
    Overlap,
    Part,
    PersonCheck,
    Plan,
    Question,
    Recipe,
    Step,
    StepKind,
    Stop,
    Task,
    VisualState,
    Waiting,
)
from owlbear_delivery_next.change_contracts.preparation import BASE, Preparation
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.visual_records import ShapingCapture, VisualResult
from owlbear_delivery_next.change_flow import (
    amending,
    brief_rounds,
    brief_starts,
    delivery_target,
    loop,
    worktree,
)
from owlbear_delivery_next.change_flow import asking as question_gate
from owlbear_delivery_next.change_flow.brief_tools import BriefDraft
from owlbear_delivery_next.change_flow.loop import StepResult, apply
from owlbear_delivery_next.change_flow.status import Activity, status
from owlbear_delivery_next.commands import cli, runner
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import codebase, local_home, processes
from owlbear_delivery_next.local_system.storage_io import open_lock
from owlbear_delivery_next.project_host import api, brief_routes, host, runner_end, session_slots
from owlbear_delivery_next.project_host.host import Host, RunnerRecord
from owlbear_delivery_next.runtimes import command_marks
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.settings.config import Layer
from owlbear_delivery_next.state_store import briefs, registry, step_pids, work_block
from owlbear_delivery_next.state_store import prepared as prepared_records
from owlbear_delivery_next.state_store.database import put_record
from owlbear_delivery_next.state_store.store import ACTIVITY_LIMIT, Store, StoreError
from owlbear_delivery_next.workflow_steps import check, disposable, engine, prepare, preparer, queue, sessions

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
DRAFT = {
    "title": "Greet", "outcome": "greet(name) says hello in the app package.",
    "criteria": ["greet('Ada') returns 'Hello, Ada!'"], "scope": ["packages/app"],
}  # fmt: skip


@pytest.fixture
def store(tmp_path):
    for args in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(  # noqa: S603 - Inline fixture Git init/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=tmp_path, check=True, capture_output=True
        )
    return Store.open(tmp_path)


class Fake:
    """Process seams: spawned runners stay alive until ended; ``tree`` files each process under its group or session."""

    def __init__(self, store, tmp_path):
        self.live, self.pid = set(), 100
        self.tree: dict[int, tuple[int, str]] | None = {}  # pid -> (group or session id, name); None: unlistable
        (tmp_path / "wt").mkdir(exist_ok=True)
        self.worktree = str(tmp_path / "wt")
        self.host = Host(store, tmp_path, spawn=self.spawn, members=self.members)
        self.host.alive = lambda pid, _created: pid in self.live

    def spawn(self, _slug):
        self.pid += 1
        self.live.add(self.pid)
        return RunnerRecord(pid=self.pid, created=1.0, started_at=NOW)

    def members(self, ids):
        if self.tree is None:
            msg = "the process table could not be listed: denied"
            raise processes.UnlistedError(msg)
        return {p: name for p, (i, name) in self.tree.items() if i in ids}


def save(store, change):
    with store.lock(change.slug) as lock:
        store.write(lock, change)


def asking(fake):
    plan = Plan(tasks=[Task(id="t1", title="greet", checks=["npm test"])])
    c = Change(slug="c1", plan=plan, step=Step(kind=StepKind.BUILD, task="t1"), names=Names(worktree=fake.worktree))
    return apply(
        c,
        StepResult(
            exit=Exit.ASK,
            question=Question(
                step=StepKind.BUILD, text="language?", headline="language?", parts=[Part(label="Context", text="greet")]
            ),
        ),
        NOW,
    )


def test_the_inbox_is_folded_before_a_waiting_change_is_skipped_and_one_runner_starts(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, asking(fake))
    assert fake.host.tick(NOW) == []
    store.put_inbox("c1", AnswerItem(at=NOW, question="q1", text="German"))
    assert fake.host.tick(NOW) == ["c1"]
    assert store.read("c1").outcome is None
    store.put_inbox("c1", IntentItem(at=NOW, intent="resume"))
    assert fake.host.tick(NOW) == []
    assert fake.host.runner("c1").pid == 101


def test_no_writer_starts_until_the_former_runner_and_its_processes_are_gone(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    assert fake.host.tick(NOW) == ["c1"]
    fake.live.clear()
    fake.tree = {4242: (101, "sleep"), 4243: (101, "copilot")}
    assert fake.host.tick(NOW) == []
    blocked = store.read("c1").blocked
    assert blocked.action == "End processes 4242, 4243"
    assert "4242 (sleep)" in status(store.read("c1"), Activity(host_up=True), NOW).line
    fake.tree = None
    assert fake.host.tick(NOW) == []
    reason = (
        "the step's processes could not be looked for: UnlistedError: the process table could not be listed: denied"
    )
    assert store.read("c1").blocked.reason == reason
    fake.tree = {}
    assert fake.host.tick(NOW) == ["c1"]
    assert store.read("c1").blocked is None


def logged(out: str, prefix: str) -> list[str]:
    """The host's log lines that start with *prefix*, each with every line of its text."""
    return re.findall(
        rf"^\d\d:\d\d:\d\dZ {re.escape(prefix)}(.*?)\n(?=\d\d:\d\d:\d\dZ |\Z)", out, re.MULTILINE | re.DOTALL
    )


@pytest.mark.parametrize(
    ("where", "said"),
    [
        ("pids", "the step's recorded processes could not be read: "),
        ("marks", "the step's command marks could not be read: "),
        ("table", "the step's processes could not be looked for: "),
        ("clear", "the check environment's processes could not be looked for: "),
        ("record", ""),
    ],
)
def test_a_blocked_or_unloadable_change_keeps_its_whole_error(  # noqa: PLR0913, PLR0917 - its fixtures
    store, tmp_path, monkeypatch, capsys, whole_error, where, said
):
    """Why no writer starts, or why a Change cannot be read, reaches its record and the host's log whole (#971)."""
    error = {"table": processes.UnlistedError, "record": StoreError}.get(where, OSError)(whole_error)
    error.add_note("a note added on the way up")

    def failing(*_args: object) -> None:
        raise error

    fake = Fake(store, tmp_path)
    if where == "clear":  # the environment is stopped before a stop when idle
        paused(fake, [True])
        environment(store, fake, monkeypatch, pids={900: 2.0}, pgid=900, ready_at=NOW, launched_at=NOW)
        fake.host.draining = lambda: True
        monkeypatch.setattr(check, "dispose", failing)
    else:
        save(store, asking(fake).model_copy(update={"outcome": None, "handle": "c7"}))
        assert fake.host.tick(NOW) == ["c1"]
        fake.live.clear()  # the runner ended: what it left is looked for
        seams = {"pids": (step_pids, "recorded"), "marks": (command_marks, "read"), "record": (store, "read")}
        if where == "table":
            fake.host.members = failing
        else:
            monkeypatch.setattr(*seams[where], failing)
    capsys.readouterr()
    assert fake.host.tick(NOW) == []
    whole = f"{said}{type(error).__name__}: {whole_error}\na note added on the way up"
    if where == "record":
        assert logged(capsys.readouterr().out, "c1: ") == [whole]
        c = client(store, fake)  # the Change's card and its refused detail say it whole too
        [row] = c.get("/api/next/changes").json()
        assert row["line"] == f"stopped: {whole}"
        assert row["reading"] == {"happened": "stopped", "do": [StoreError.action], "why": whole, "handle": "c7"}
        detail = c.get("/api/next/changes/c1")
        assert (detail.status_code, detail.json()["detail"]) == (409, whole)
        return
    assert store.read("c1").blocked.reason == whole
    assert logged(capsys.readouterr().out, "c1: no writer starts: ") == [whole]


def test_a_failed_pass_is_logged_and_noted_on_the_changes_page_whole_until_a_pass_succeeds(
    store, tmp_path, capsys, whole_error
):
    """The scheduler's failed pass reaches its log and the project's notes whole, and a passing one clears it (#971)."""
    fake = Fake(store, tmp_path)
    c = client(store, fake)
    error = RuntimeError(whole_error)
    error.add_note("a note added on the way up")
    seen = []

    def probe(_now: datetime) -> None:  # the first thing a pass does
        if not seen:
            seen.append("failing")
            fake.host.wake.set()
            raise error
        seen.append(c.get("/api/next/project").json())  # the next pass, before it ends
        fake.host.stopped.set()

    fake.host._probe = probe  # noqa: SLF001 - the pass's own first step fails
    fake.host.run()
    whole = f"RuntimeError: {whole_error}\na note added on the way up"
    assert seen == ["failing", {"notes": [f"The host's last pass failed: {whole}"]}]
    assert logged(capsys.readouterr().out, "pass failed: ") == [whole]
    assert (fake.host.failed, c.get("/api/next/project").json()) == ("", {"notes": []})


def test_a_settings_read_stop_keeps_both_persisted_reasons_and_their_http_views_whole(
    store, tmp_path, monkeypatch, capsys, whole_error
):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    error = StoreError(whole_error)
    error.add_note("a note added on the way up")

    def unreadable():
        raise error

    monkeypatch.setattr(store, "settings", unreadable)
    started = datetime.now(UTC)
    with store.lock("c1") as lock:
        c = store.read("c1")
        runner._step(store, lock, c, c.step, tmp_path)  # noqa: SLF001 - the real caught settings-read stop
    ended = datetime.now(UTC)
    c = store.read("c1")
    whole = f"StoreError: {whole_error}\na note added on the way up"
    assert (c.stop.reason, c.outcome.reason) == (whole, whole)
    assert (c.stop.kind, c.stop.action, c.stop.resume) == (ErrorKind.STATE, error.action, error.resume)
    assert c.outcome.exit == Exit.STOP
    assert started <= c.stop.at == c.outcome.at <= ended
    assert (store.events("c1"), capsys.readouterr().out) == ([], "")  # this caught stop emits no activity
    http = client(store, fake)
    listed, detail = http.get("/api/next/changes"), http.get("/api/next/changes/c1")
    assert (listed.status_code, detail.status_code) == (200, 200)
    assert listed.json()[0]["line"] == detail.json()["line"] == f"Build 1/1 · stopped: {whole}"
    assert listed.json()[0]["error"] is True
    assert detail.json()["recovery"]["reason"] == whole
    assert detail.json()["recovery"]["action"] == error.action
    assert detail.json()["recovery"]["at"] == c.stop.at.isoformat().replace("+00:00", "Z")
    assert detail.json()["activity"] == []


def test_a_profile_note_keeps_its_existing_log_once_per_changed_failure(store, tmp_path, monkeypatch, caplog):
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    c = client(store, fake)
    first, changed = StoreError("profile unreadable"), StoreError("profile changed and remains unreadable")
    for error in (first, changed):
        error.add_note("profile read context")
    current = [first]

    def read():
        if current[0] is not None:
            raise current[0]
        return Profile()

    monkeypatch.setattr(store, "read_profile", read)
    whole = f"StoreError: {first}\nprofile read context"
    for _ in range(2):
        assert c.get("/api/next/project").json() == {"notes": [f"The project profile could not be read: {whole}"]}

    def messages():
        return [r.getMessage() for r in caplog.records if r.name == "owlbear_delivery_next.project_host.project_notes"]

    assert messages() == [f"{store.root}: project profile could not be read: {whole}"]
    current[0] = changed
    c.get("/api/next/project").raise_for_status()
    current[0] = None
    assert c.get("/api/next/project").json() == {"notes": []}
    current[0] = changed
    c.get("/api/next/project").raise_for_status()
    assert messages()[1:] == [f"{store.root}: project profile could not be read: {failure(changed)}"] * 2
    assert store.slugs() == []  # logging does not depend on a probe or any Change being present


def test_recorded_pids_of_the_runner_block_until_gone(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    fake.host.tick(NOW)
    with store.lock("c1") as lock:
        store.log(lock, "c1", {"event": "pids", "at": NOW.isoformat(), "pids": {"777": 1.0}})
        for _ in range(ACTIVITY_LIMIT):  # a long step's later activity evicts the record from the log
            store.log(lock, "c1", {"event": "tool", "at": NOW.isoformat()})
    fake.live = {777}
    assert fake.host.tick(NOW) == []
    assert "777" in store.read("c1").blocked.action
    fake.live.clear()
    assert fake.host.tick(NOW) == ["c1"]


def test_a_read_only_copys_install_left_behind_blocks_until_gone(store, tmp_path):
    fake, ro = Fake(store, tmp_path), tmp_path / "c1.ro"
    ro.mkdir()
    c = asking(fake).model_copy(update={"outcome": None})
    c.step.started_at = NOW - timedelta(minutes=1)
    save(store, c)
    folder = store.root / "changes" / "c1"
    disposable.begin(folder, ro)
    with store.lock("c1") as lock:  # the install's leader, ended, as check.run journals it
        store.log(lock, "c1", {"event": "pids", "at": (NOW - timedelta(seconds=30)).isoformat(), "pids": {"900": 1.0}})
    fake.tree = {4242: (900, "copilot")}
    assert fake.host.tick(NOW) == []
    assert (store.read("c1").blocked.action, disposable.live(folder)) == ("End processes 4242", ro)
    fake.tree = {}
    assert fake.host.tick(NOW) == ["c1"]
    assert disposable.live(folder) is None


def test_a_merged_pr_is_observed_before_a_paused_waiting_change_is_skipped(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, asking(fake))
    store.put_inbox("c1", IntentItem(at=NOW, intent="pause"))
    assert fake.host.tick(NOW) == []
    fake.host.pr_states["c1"] = "merged"
    assert fake.host.tick(NOW) == ["c1"]
    assert store.read("c1").step.kind == StepKind.CLEANUP


def test_status_reads_the_host_lock_and_shows_host_down(store):
    save(store, Change(slug="c1", step=Step(kind=StepKind.BUILD)))
    record = host.HostRecord(
        url="http://127.0.0.1:9/",
        token="t",  # noqa: S106
        pid=os.getpid(),
        started_at=NOW,
        code=codebase.CURRENT,
    )
    (store.root / "host.json").write_text(record.model_dump_json())
    dir_fd = os.open(store.root, os.O_RDONLY)
    lock_fd = open_lock(dir_fd, blocking=False, name="host.lock")  # flock conflicts across open files in one process
    os.close(dir_fd)
    try:
        assert host.running(store).pid == os.getpid()
        assert "Delivery is not running" not in cli.show_status(store, NOW)
    finally:
        os.close(lock_fd)
    assert host.running(store) is None
    assert cli.show_status(store, NOW).splitlines() == [
        f"Delivery is not running — {cli.START}",
        "c1: Build · Delivery is not running",
        f"  next: Start Delivery ({cli.START})",
        "Models",
        "  planner: claude-opus-5.5 effort high",
        "  builder: gpt-6.3-astra effort xhigh",
        "  reviewer: gpt-6.1-sol effort xhigh",
        "  challenger: gpt-6.1-sol effort high",
        "  design-judge: claude-opus-5.5 effort high",
        "  preparer: claude-haiku-5.5 effort low",
        "  shaper: claude-opus-5.5 effort medium",
        "  picker: gpt-6.1-sol effort medium",
        "  curator: gpt-6.1-sol effort high",
        "  quality-judge: gpt-6.1-sol effort medium",
    ]


def raw(store, slug, text):
    with store.db.write() as db:
        put_record(db, slug, text)


def test_an_unloadable_change_is_reported_once_until_its_record_changes(store, tmp_path, capsys):
    fake = Fake(store, tmp_path)
    raw(store, "c1", '{"format": 0, "slug": 5}')
    for _ in range(3):
        assert fake.host.tick(NOW) == []
    assert capsys.readouterr().out.count("unsupported format 0; restore a versioned state file") == 1
    raw(store, "c1", '{"format": 0, "slug": 6, "x": 1}')
    fake.host.tick(NOW)
    assert capsys.readouterr().out.count("unsupported format 0; restore a versioned state file") == 1


def checking(**env):
    person = PersonCheck(id="preview", steps=["open the preview"])
    e = Environment(check="preview", command="npm run preview", directory=".", ready_url="http://127.0.0.1:{port}/")
    plan = Plan(tasks=[Task(id="t1", title="greet", done=True)])
    step = Step(kind=StepKind.CHECK, task="preview")
    return Change(slug="c1", plan=plan, checks=[person], step=step, env=e.model_copy(update=env))


def answered(c, at, *, passed=True, inputs=None, text="no greeting"):
    inputs = check_inputs(c, c.checks[0], {}) if inputs is None else inputs
    c.checks[0].answer = Answer(at=at, passed=passed, text=text, inputs=inputs)
    return c


@pytest.mark.parametrize(
    ("change", "live", "expected"),
    [
        (checking(), False, "launch"),
        (checking(), True, "launch"),  # spawned but never ready: relaunched, after disposal
        (checking(ready_at=NOW), True, "keep"),
        (checking(ready_at=NOW), False, "launch"),
        (answered(checking(ready_at=NOW), NOW - timedelta(minutes=1)), True, "settle"),  # given before a relaunch
        (answered(checking(ready_at=NOW), NOW, inputs=Inputs()), True, "keep"),  # stale inputs
        (checking(ready_at=NOW).model_copy(update={"step": Step(kind=StepKind.BUILD, task="t2")}), True, "dispose"),
        (checking(ready_at=NOW).model_copy(update={"finished_at": NOW}), True, "dispose"),
        (checking(ready_at=NOW).model_copy(update={"amending": Amending(id="A1")}), True, "dispose"),  # TD-185
        (Change(slug="c1"), True, None),
    ],
)
def test_check_environment_decisions(change, live, expected):
    assert check.action(change, live=live, paths={}) == expected


def test_a_failed_check_goes_back_to_build_with_the_owners_note_and_settles_no_later_round():
    c = answered(checking(ready_at=NOW), NOW, passed=False, text="  No greeting.\n\n" + "x" * 1979 + "\nTail")
    after = check.settle(c, NOW, {})
    assert (after.step.kind, after.step.task, after.plan.tasks[-1].origin) == (StepKind.BUILD, "t2", "person-check")
    assert after.plan.tasks[-1].detail == c.checks[0].answer.text
    again = after.model_copy(update={"step": Step(kind=StepKind.CHECK, task="preview"), "env": checking().env})
    assert check.action(again, live=False, paths={}) == "launch"


def test_a_passing_path_backed_answer_settles_against_current_fingerprints():
    c = checking(ready_at=NOW)
    c.checks[0].paths = ["src/a.ts"]
    answered(c, NOW, inputs=check_inputs(c, c.checks[0], {"src/a.ts": "f1"}))
    assert check.settle(c, NOW, {"src/a.ts": "f1"}).step.kind == StepKind.MERGE
    assert check.settle(c, NOW, {"src/a.ts": "f2"}).step == Step(kind=StepKind.CHECK, task="preview")


def test_a_file_added_under_a_covered_directory_voids_a_passing_answer():
    c = checking(ready_at=NOW)
    c.checks[0].paths = ["app"]
    answered(c, NOW, inputs=check_inputs(c, c.checks[0], {"app/main.ts": "f1"}))
    added = {"app/main.ts": "f1", "app/banner.ts": "f2"}
    assert next_check(c, added) is c.checks[0]
    assert check.action(c, live=True, paths=added) == "keep"


def test_a_runner_gone_without_an_exit_is_charged_once_and_the_second_stops(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    clock, spawn = [NOW], fake.host.spawn
    fake.host.spawn = lambda s: spawn(s).model_copy(update={"started_at": clock[0] + timedelta(seconds=1)})
    assert fake.host.tick(NOW) == ["c1"]
    for n in range(1, 3):
        fake.live.clear()
        clock[0] = NOW + timedelta(minutes=n)
        assert fake.host.tick(clock[0]) == (["c1"] if n == 1 else [])
        assert fake.host.tick(clock[0]) == []  # nothing is charged twice
    c = store.read("c1")
    assert (c.outcome.exit, c.outcome.cause) == (Exit.STOP, "liveness:build:runner-gone")
    assert c.stop.action == question_gate.RERUN
    assert "the runner ended without recording an exit" in c.stop.reason
    later = NOW + timedelta(hours=1)
    committed = apply(c, StepResult(exit=Exit.DONE), later)
    rec = RunnerRecord(pid=1, created=1.0, started_at=later - timedelta(seconds=5))
    assert not host.disappeared(committed, rec, later)
    late = rec.model_copy(update={"started_at": later + timedelta(seconds=1)})
    assert host.disappeared(committed, late, later)
    proposed = Amendment(id="A1", at=late.started_at, step="build", base=1, items=[])  # by this runner's worker
    assert not host.disappeared(committed.model_copy(update={"amendments": [proposed]}), late, later)
    earlier = proposed.model_copy(update={"at": later})  # one proposed before this runner started is not its exit
    assert host.disappeared(committed.model_copy(update={"amendments": [earlier]}), late, later)


def test_disposal_is_verified_over_recorded_pids_and_the_whole_group_without_its_leader():
    e = checking(pids={900: 2.0, 901: 2.0, 903: None}, pgid=900).env
    alive = {900: False, 901: None, 903: False}
    found = check.remaining(e, lambda p, _t: alive[p], lambda g, _leader: {902: "node"} if g == 900 else {})
    assert found == {901: "", 902: "node"}


def declare(store) -> Preparation:
    """The project's one declared and permitted test preparation: data-only."""
    none = Preparation(id="none", kind="data-only", seed="true", cleanup="true", isolation={"APP_ENV": "test"})
    assert (
        store.save(
            store.config_path,
            Layer,
            lambda layer: layer.model_copy(update={"preparations": [none]}),
            "setup",
        )
        == ""
    )
    return none


def prepared(store, check_id: str = "preview") -> None:
    """The check's declared data-only test copy, restored as the runner leaves it for the host's launch."""
    none = declare(store)
    prepare._write(store, "c1", prepare.Prepared(check=check_id, option=none, ready=True))  # noqa: SLF001


def environment(store, fake, monkeypatch, **env):
    store.write_profile(Profile(version=1))
    c = checking(**env)
    c.names.worktree = fake.worktree
    save(store, c)
    prepared(store, c.env.check)
    calls = {"dispose": [], "start": [], "left": []}

    def dispose(e):
        calls["dispose"].append(dict(e.pids))
        return calls["left"].pop(0) if calls["left"] else {}

    def ready(e, _proc, **_kw):
        calls["durable"] = store.read("c1").env  # the group is recorded before readiness is awaited
        return e.pids | {901: 2.0}

    def start(e, _root, _log, env=None, _pidfile=None):
        calls["start"].append(e.command)
        calls["env"] = env
        return Proc()

    monkeypatch.setattr(check, "dispose", dispose)
    monkeypatch.setattr(check, "start", start)
    monkeypatch.setattr(check, "ready", ready)
    monkeypatch.setattr(check, "created", lambda _pid: 2.0)
    monkeypatch.setattr(check, "taken", lambda e, _leader: e.pids)
    return calls


class Proc:
    pid = 900
    stdin = None
    returncode = None  # still running when its readiness wait ends


RECIPE = Recipe(check="preview", command="npm run preview", directory=".", ready_url="http://127.0.0.1:{port}/")


@pytest.fixture
def reusable(store, tmp_path, monkeypatch):
    """A check step in the store's own repository whose recipe launched at its HEAD; an agent run is recorded."""
    fake = Fake(store, tmp_path)
    environment(store, fake, monkeypatch)
    c = store.read("c1")
    c.names.worktree, c.env = str(tmp_path), None
    c.recipe = RECIPE.model_copy(update={"inputs": worktree.launch_inputs(tmp_path, ".")})
    save(store, c)
    agents = []
    monkeypatch.setattr(runner, "_agent", lambda *_a: agents.append("agent"))
    return fake, agents


def step(store, tmp_path) -> None:
    c = store.read("c1")
    with store.lock("c1") as lock:
        runner._step(store, lock, c, c.step, tmp_path)  # noqa: SLF001


def test_a_later_check_reuses_the_recipe_that_launched_without_an_agent(store, tmp_path, reusable):
    fake, agents = reusable
    step(store, tmp_path)
    after = store.read("c1")
    assert (agents, after.env.check, after.env.command, after.outcome.exit) == (
        [],
        "preview",
        "npm run preview",
        Exit.PENDING,
    )
    assert fake.host.tick(NOW) == []
    assert store.read("c1").env.ready_at is not None  # the host launched it as an agent's recipe


def _other_check(store, _tmp_path):
    c = store.read("c1")
    c.recipe = c.recipe.model_copy(update={"check": VISUAL})
    save(store, c)


def _launch_file(_store, tmp_path, name="package.json"):
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(f'{{"scripts": {{"preview": "vite preview {len(name)}"}}}}')
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "s"]):
        subprocess.run(  # noqa: S603 - Inline fixture Git add/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=tmp_path, check=True, capture_output=True
        )


def test_a_symlinked_launch_directory_is_read_at_its_target(store, tmp_path):
    _launch_file(store, tmp_path, "packages/web/package.json")
    (tmp_path / "preview").symlink_to("packages/web", target_is_directory=True)
    _launch_file(store, tmp_path, "README.md")
    before = worktree.launch_inputs(tmp_path, "preview")
    assert before == worktree.launch_inputs(tmp_path, "packages/web")
    _launch_file(store, tmp_path, "packages/web/vite.config.json")
    assert worktree.launch_inputs(tmp_path, "preview") not in {before, None}
    assert worktree.launch_inputs(tmp_path, "../outside") is None


@pytest.mark.parametrize("change", [_other_check, _launch_file])
def test_a_recipe_for_another_check_or_other_inputs_is_kept_as_context_and_an_agent_prepares(
    store, tmp_path, reusable, change
):
    _fake, agents = reusable
    change(store, tmp_path)
    previous = store.read("c1").recipe
    step(store, tmp_path)
    after = store.read("c1")
    assert (agents, after.recipe, after.env) == (["agent"], previous, None)
    told = runner.step_input.check(after, after.checks[0], tmp_path, [])
    assert (f"command `{previous.command}`" in told) == (previous.check == after.step.task)


def test_a_project_without_a_preparation_option_stops_and_neither_reuses_nor_prepares(store, tmp_path, reusable):
    _fake, agents = reusable
    assert (
        store.save(store.config_path, Layer, lambda layer: layer.model_copy(update={"preparations": []}), "setup") == ""
    )
    step(store, tmp_path)
    after = store.read("c1")
    assert (agents, after.env, after.outcome.exit, after.outcome.cause) == (
        [], None, Exit.STOP, "project-env:check:preparation-missing"
    )  # fmt: skip
    assert after.stop.action == question_gate.RERUN
    assert "No test preparation option is declared" in after.stop.reason


def test_a_failed_launch_forgets_the_recipe_so_an_agent_prepares_again(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    environment(store, fake, monkeypatch)
    c = store.read("c1")
    c.recipe = RECIPE
    save(store, c)
    monkeypatch.setattr(check, "ready", lambda _e, _proc, **_kw: None)
    assert fake.host.tick(NOW) == []
    after = store.read("c1")
    assert (after.recipe, after.env, after.outcome.exit) == (None, None, Exit.RETRY)


def test_a_leader_gone_before_readiness_leaves_its_members_recorded_for_disposal(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch)
    calls["left"] = [{}, {902: "node"}]  # the launch's own clearing, then the failed launch's
    monkeypatch.setattr(check, "ready", lambda _e, _proc, **_kw: None)
    monkeypatch.setattr(check, "taken", lambda e, leader: e.pids | ({902: 3.0} if leader == Proc.pid else {}))
    fake.host.tick(NOW)
    assert calls["dispose"][-1] == {900: 2.0, 902: 3.0}
    assert store.read("c1").env.pids == {900: 2.0, 902: 3.0}  # still blocked: the next try proves 902 the launch's


def test_a_check_without_a_test_preparation_never_launches(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch)
    for path in (store.root / "changes" / "c1" / "prepare").glob("*.json"):
        path.unlink()
    assert fake.host.tick(NOW) == []
    after = store.read("c1")
    assert (calls["start"], after.env, after.outcome.exit) == ([], None, Exit.RETRY)
    assert after.outcome.reason == "the check has no test preparation; nothing launches without one"


def test_a_served_check_whose_url_never_answers_fails_with_its_port_and_output_and_is_not_handed_over(
    store, tmp_path, monkeypatch
):
    fake, ready = Fake(store, tmp_path), check.ready
    calls = environment(store, fake, monkeypatch)
    log = store.root / "changes" / "c1" / "env.log"
    monkeypatch.setattr(check, "free_port", lambda: 43123)
    monkeypatch.setattr(check, "start", lambda *_a: (log.write_text("listening on 3000\n"), Proc())[1])
    monkeypatch.setattr(check, "ready", ready)  # the readiness wait as it runs, ended at once: nothing answers
    monkeypatch.setattr(check, "READY_WITHIN", 0.0)
    assert fake.host.tick(NOW) == []
    after = store.read("c1")
    said = (
        "the preview did not answer on its assigned port 43123 at http://127.0.0.1:43123/; it may use a fixed port; "
        "it printed: listening on 3000"
    )
    assert (after.outcome.exit, after.outcome.cause, after.outcome.reason) == (Exit.RETRY, ENV_CAUSE, said)
    assert (after.env, after.recipe, after.handover, calls["dispose"][-1]) == (None, None, None, {900: 2.0})


ENV_CAUSE = "project-env:check:environment"
TERMINAL = PersonCheck(id="preview", steps=["Run `shop greet Ada` in a terminal"], expect="It prints Hello, Ada!")


def _no_option(store, tmp_path):
    c = checking().model_copy(update={"env": None, "checks": [TERMINAL.model_copy(update={"served": False})]})
    c.names.worktree = str(tmp_path)
    save(store, c)


def _permitted_option(store, tmp_path):
    declare(store)
    _no_option(store, tmp_path)


def _amended(store, tmp_path):
    """A served check waiting at its ready preview, with a recipe ``_reused`` would take.

    An amendment marks it not served and the owner approves it.
    """
    prepared(store)
    c = checking(ready_at=NOW, pids={900: 2.0}, pgid=900)
    greets = Criterion(id="AC-1", text="greet('Ada') prints Hello, Ada!")
    c.brief = Brief(
        version=1, approved_version=1, challenged=1, approved_at=NOW, title="Greet", outcome="greets", criteria=[greets]
    )
    c.checks = [TERMINAL.model_copy(update={"criteria": ["AC-1"]})]
    c.brief.approved = [c.brief.model_copy(deep=True, update={"checks": [c.checks[0].model_copy()]})]
    c.names.worktree = str(tmp_path)
    c.recipe = RECIPE.model_copy(update={"inputs": worktree.launch_inputs(tmp_path, ".")})
    c = apply(c, check.pending(c, c.env), NOW)
    answered(c, NOW, passed=True, inputs=check_inputs(c, c.checks[0], check.fingerprints(c, c.checks[0])))
    assert prepare.reusable(store, c, store.settings())  # the recipe would be taken again as it last launched
    amending.start(c, "worker", reason="the owner runs it in his terminal", now=NOW)
    served = CandidateItem(field="check", key="preview", text=TERMINAL.expect, served=False, why="no served app")
    amending.prepared(c, CandidateResult(items=[served]), RoundPolicy(), NOW)
    amending.judged(c, VerdictResult(verdict="weaker", qualifies=False, reasons="it runs in a terminal"), "s", NOW)
    save(store, c)
    store.put_inbox("c1", AnswerItem(at=NOW, question=loop.open_question(c).id, option="yes"))


@pytest.mark.parametrize("given", [_no_option, _permitted_option, _amended])
def test_a_not_served_check_is_handed_over_with_no_launch_preparation_or_agent(store, tmp_path, monkeypatch, given):
    fake = Fake(store, tmp_path)
    store.write_profile(Profile(version=1))
    ran = []
    never = [(check, "start"), (check, "free_port"), (check, "ready"), (runner, "_reused")]
    never += [(prepare, "launch"), (prepare, "context"), (runner, "_agent"), (preparer, "start")]
    for owner, name in never:
        monkeypatch.setattr(owner, name, lambda *_a, _name=name, **_k: ran.append(_name))
    monkeypatch.setattr(check, "dispose", lambda _e: {})
    given(store, tmp_path)
    if given is _no_option:  # the project's last agent slot is taken: the hand-over needs none
        one = store.save(store.config_path, Layer, lambda x: x.model_copy(update={"sessions": 1}), "")
        assert one == ""
        assert fake.host.slots.take(session_slots.project(fake.host), "c2", 1, 1) == 1

    def spawn(slug):  # the runner runs its step at once, under its grant, and is gone after
        monkeypatch.setattr(sessions, "GRANT", fake.host.grants[slug])
        step(store, tmp_path)
        fake.pid += 1
        return RunnerRecord(pid=fake.pid, created=1.0, started_at=NOW)

    fake.host.spawn = spawn
    assert fake.host.tick(NOW) == ["c1"]
    assert (fake.host.runner("c1").sessions, fake.host.tick(NOW)) == (0, [])  # it waits: nothing launches again

    after, head = store.read("c1"), worktree.head(tmp_path)
    waits = (after.outcome.exit, after.outcome.waiting, after.outcome.who, after.env)
    assert waits == (Exit.PENDING, Waiting.PERSON_CHECK, "you", None)
    assert after.handover == HandOver(check="preview", commit=head)
    assert ran == []
    assert not (prepared_records.folder(store, "c1") / prepare.SESSION).exists()
    detail = client(store, fake).get("/api/next/changes/c1").json()
    [shown] = [x for x in detail["checks"] if x["waiting"]]
    assert (shown["steps"], shown["expect"], shown["url"]) == (TERMINAL.steps, TERMINAL.expect, None)
    assert f"worktree {tmp_path} · commit {head}" in detail["line"]
    if given is _amended:
        chat = client(store, fake, **{chat_contract.USE: "chat", chat_contract.HEADER: str(chat_contract.CHAT)})
        [read] = chat.get("/api/next/chat/brief/c1").json()["person_checks"]
        assert (read["served"], after.checks[0].procedure, after.checks[0].answer) == (False, 2, None)


@pytest.mark.parametrize("pause", [False, True])
def test_the_host_keeps_a_waiting_hand_over_at_the_worktrees_commit_and_says_what_changed(store, tmp_path, pause):
    fake = Fake(store, tmp_path)
    paused(fake, [pause])
    _no_option(store, tmp_path)
    step(store, tmp_path)
    c = store.read("c1")
    answered(c, NOW, inputs=check_inputs(c, c.checks[0], check.declared(c)))
    save(store, c)
    _launch_file(store, tmp_path)  # he commits in the worktree while the check waits
    assert fake.host.tick(NOW) == []
    after, head = store.read("c1"), worktree.head(tmp_path)
    assert (after.handover.commit, after.env) == (head, None)
    assert after.outcome.reason.endswith(f"worktree {tmp_path} · commit {head} · asked again: changed the worktree")


def _commit(root, name, text):
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)
    worktree.git(root, "add", "-A")
    worktree.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
    return worktree.head(root)


def _handing(store, tmp_path, monkeypatch):
    """A not-served check covering ``app`` at its first commit, with runners that hand it over or follow the PR.

    A merge runner stays alive until the test ends it; every other runner records its exit at once.
    """
    fake = Fake(store, tmp_path)
    store.write_profile(Profile(version=1))
    head = _commit(tmp_path, "app/greet.txt", "Hello\n")
    c = checking().model_copy(update={"env": None, "checks": [TERMINAL.model_copy(update={"served": False})]})
    c.checks[0].paths, c.names.worktree = ["app"], str(tmp_path)
    save(store, c)

    def spawn(slug):
        c, fake.pid = store.read(slug), fake.pid + 1
        if c.step.kind == StepKind.CHECK:
            monkeypatch.setattr(sessions, "GRANT", fake.host.grants[slug])
            step(store, tmp_path)
        elif c.step.kind == StepKind.FOLLOW:  # CI passed: on to the checks against the current paths
            save(store, apply(c, StepResult(exit=Exit.DONE, paths=check.declared(c)), NOW))
        else:
            fake.live.add(fake.pid)
        return RunnerRecord(pid=fake.pid, created=1.0, started_at=NOW)

    fake.host.spawn = spawn
    assert (fake.host.tick(NOW), fake.host.tick(NOW)) == (["c1"], [])  # handed over, then it waits
    return fake, client(store, fake), head


def _token(api_client):
    [shown] = api_client.get("/api/next/changes/c1").json()["checks"]
    return shown["inputs"]


def _post(api_client, token, *, passed=True, note=""):
    body = {"check": "preview", "passed": passed, "note": note, "inputs": token}
    return api_client.post("/api/next/changes/c1/check-results", json=body)


def test_a_pass_on_a_not_served_check_moves_on_and_is_asked_again_after_a_covered_commit(store, tmp_path, monkeypatch):
    fake, api_client, _head = _handing(store, tmp_path, monkeypatch)
    assert _post(api_client, _token(api_client)).json() == {"accepted": "check-result"}
    assert fake.host.tick(NOW) == ["c1"]
    assert (store.read("c1").step.kind, store.read("c1").handover) == (StepKind.MERGE, None)

    again = _commit(tmp_path, "app/greet.txt", "Hallo\n")  # a covered input changes before the merge
    c = store.read("c1")
    person = next_check(c, check.declared(c))  # the merge gate's return to the checks
    cause = failures.cause_key(ErrorKind.GATE, StepKind.MERGE, person.id)
    reason = f"{person.id} needs your result again"
    save(store, apply(c, StepResult(exit=Exit.BACK, back_to=StepKind.FOLLOW, cause=cause, reason=reason), NOW))
    fake.live.clear()
    assert [fake.host.tick(NOW) for _ in range(3)] == [["c1"], ["c1"], []]  # follow, then the check is handed over

    detail = api_client.get("/api/next/changes/c1").json()
    assert [x["waiting"] for x in detail["checks"]] == [True]
    assert detail["line"].endswith(f"commit {again} · asked again: changed app/greet.txt")
    assert _post(api_client, _token(api_client)).json() == {"accepted": "check-result"}
    assert fake.host.tick(NOW) == ["c1"]
    assert store.read("c1").step.kind == StepKind.MERGE


def test_a_fail_on_a_not_served_check_goes_back_to_build_with_his_note(store, tmp_path, monkeypatch):
    fake, api_client, _head = _handing(store, tmp_path, monkeypatch)
    said = _post(api_client, _token(api_client), passed=False, note="it printed nothing")
    assert said.json() == {"accepted": "check-result"}
    assert fake.host.tick(NOW) == ["c1"]
    after = store.read("c1")
    fix = after.plan.tasks[-1]
    assert (after.step.kind, after.step.task, fix.origin, fix.detail) == (
        StepKind.BUILD,
        fix.id,
        "person-check",
        "it printed nothing",
    )


def test_a_result_for_an_earlier_commit_settles_nothing_and_its_token_is_refused(store, tmp_path, monkeypatch):
    fake, api_client, _a = _handing(store, tmp_path, monkeypatch)
    at_a = _token(api_client)
    assert _post(api_client, at_a).json() == {"accepted": "check-result"}  # folded only by the host's next pass
    b = _commit(tmp_path, "app/greet.txt", "Hallo\n")
    assert _token(api_client) is None  # the page still shows A: no result can be given for it
    reload = (409, "This check changed since you opened it; reload")
    for sent in (at_a, _token(api_client)):  # A's, or the none the page shows now
        refused = _post(api_client, sent)
        assert (refused.status_code, refused.json()["detail"]) == reload
    assert len(queued(store)) == 1  # only A's earlier result waits to be folded; no null token is queued

    assert fake.host.tick(NOW) == []
    after = store.read("c1")
    assert (after.step.kind, after.outcome.waiting, after.handover.commit) == (StepKind.CHECK, Waiting.PERSON_CHECK, b)
    line = api_client.get("/api/next/changes/c1").json()["line"]
    assert line.endswith(f"commit {b} · asked again: changed app/greet.txt")
    assert _post(api_client, at_a).status_code == 409

    at_b = _token(api_client)
    c = _commit(tmp_path, "README.md", "outside\n")  # HEAD moves, the covered inputs do not
    assert _token(api_client) is None
    assert fake.host.tick(NOW) == []
    assert (store.read("c1").handover.commit, _post(api_client, at_b).status_code) == (c, 409)
    assert _post(api_client, _token(api_client)).json() == {"accepted": "check-result"}
    assert fake.host.tick(NOW) == ["c1"]
    assert store.read("c1").step.kind == StepKind.MERGE


def test_a_not_served_check_with_a_due_clarification_keeps_its_grant_for_the_clarifications_check():
    c = checking().model_copy(update={"env": None, "checks": [TERMINAL.model_copy(update={"served": False})]})
    assert session_slots.wanted(c, c.step) == 0
    c.questions = [Question(step=StepKind.BUILD, text="?", answer=Answer(at=NOW, kind="clarification", statement="s"))]
    assert session_slots.wanted(c, c.step) == 1


def launched(store, pid):
    """The pid file a launch's wrapper wrote at ``NOW`` before the host recorded its group."""
    path = store.root / "changes" / "c1" / check.PIDFILE
    path.write_text(f"{pid}\n")
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    return NOW.timestamp()


def test_an_uncertain_launch_is_disposed_from_its_pid_file_before_another_copy(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch, launched_at=NOW)
    at, calls["left"] = launched(store, 77), [{77: "npm"}]
    assert fake.host.tick(NOW) == []
    assert (calls["start"], store.read("c1").blocked.action) == ([], "End processes 77")
    assert fake.host.tick(NOW) == []
    assert (calls["dispose"][0], calls["start"]) == ({77: at}, ["npm run preview"])


def test_the_environment_launches_after_the_builder_is_gone_and_is_disposed_on_the_result(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch)
    (store.root / "changes" / "c1" / "runner.json").write_text(
        RunnerRecord(pid=5, created=1.0, started_at=NOW).model_dump_json()
    )
    fake.tree = {55: (5, "vite")}
    assert fake.host.tick(NOW) == []
    assert calls["start"] == []
    fake.tree = {}
    assert fake.host.tick(NOW) == []
    assert calls["start"] == ["npm run preview"]
    assert set(calls["env"]) - set(BASE) == {"APP_ENV"}  # the explicit test environment, never the host's own
    assert (calls["durable"].pgid, calls["durable"].pids, calls["durable"].ready_at) == (900, {900: 2.0}, None)
    waiting = store.read("c1")
    assert (waiting.outcome.who, waiting.env.pids) == ("you", {900: 2.0, 901: 2.0})
    assert waiting.recipe == RECIPE.model_copy(update={"inputs": worktree.launch_inputs(tmp_path / "wt", ".")})
    fake.live |= {900, 901}
    inputs = check_inputs(waiting, waiting.checks[0], check.fingerprints(waiting, waiting.checks[0]))
    store.put_inbox("c1", CheckResult(at=NOW - timedelta(hours=1), check="preview", passed=True, inputs=inputs))
    calls["left"] = [{902: "node"}]
    assert fake.host.tick() == []
    blocked = store.read("c1")
    assert (blocked.blocked.action, blocked.outcome.who, blocked.env.pgid) == ("End processes 902", "you", 900)
    assert fake.host.tick() == ["c1"]
    done = store.read("c1")
    assert (done.env, done.step.kind) == (None, StepKind.MERGE)


@pytest.mark.parametrize("passed", [None, False, True])
def test_a_delivery_discrepancy_disposes_person_check_without_settling_or_relaunching(
    store,
    tmp_path,
    monkeypatch,
    passed,
):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch, ready_at=NOW, pids={900: 2.0}, pgid=900)
    c = store.read("c1")
    c.names.pr, c.names.branch, c.names.target = 7, "owlbear/c1", "main"
    delivery_target.halt(c, "PR #7 merged into the wrong target", NOW)
    gate = loop.open_question(c).id
    save(store, c)
    if passed is not None:
        inputs = check_inputs(c, c.checks[0], check.fingerprints(c, c.checks[0]))
        store.put_inbox("c1", CheckResult(at=NOW, check="preview", passed=passed, inputs=inputs))
    fake.host.observe_pr = lambda _slug: (None, False)

    assert fake.host.tick(NOW) == []

    after = store.read("c1")
    assert calls["start"] == []
    assert calls["dispose"]
    assert after.env is None
    assert after.step.kind is StepKind.CHECK
    assert delivery_target.held(after)
    assert loop.open_question(after).id == gate
    assert loop.next_step(after, NOW) is None
    if passed is not None:
        assert after.checks[0].answer.passed is passed


def test_the_visual_launch_waits_for_one_before_capture_and_its_runner_is_not_charged(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch)
    c = store.read("c1")
    c.checks, c.step, c.env = [], Step(kind=StepKind.CHECK, task=VISUAL), c.env.model_copy(update={"check": VISUAL})
    c.brief = Brief(version=1, ui=True, visual=[VisualState(name="home", path="/", expect="a greeting")])
    save(store, c)
    prepared(store, VISUAL)
    assert (fake.host.tick(NOW), calls["start"]) == (["c1"], [])  # a runner renders the "before" states first
    c = store.read("c1")
    c.before = VisualResult(head="b" * 40, tree="t", states={"home": 1}, at=NOW)  # as the runner records it
    save(store, c)
    fake.live.clear()
    assert fake.host.tick(NOW) == ["c1"]  # then the preview starts and the capture runner follows
    after = store.read("c1")
    assert (calls["start"], after.outcome.waiting, after.outcome.cause) == (["npm run preview"], "reviewer", None)


def test_the_code_identity_covers_shipped_files_and_ignores_incidental_ones(tmp_path):
    pkg = tmp_path / "pkg"
    (pkg / "web").mkdir(parents=True)
    (pkg / "skills" / "owlbear-change-shaping").mkdir(parents=True)
    (pkg / "a.py").write_text("x = 1\n")
    (pkg / "web" / "page.html").write_text("<p>")
    (pkg / "skills" / "owlbear-change-shaping" / "SKILL.md").write_text("# skill")
    first = codebase.identity(pkg)
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.cpython-314.pyc").write_bytes(b"pyc")
    for name in (".DS_Store", "foo.orig", "x.pyc", ".a.py.swp", "a.py~", ".#a.py", "web/page.html.orig"):
        (pkg / name).write_bytes(b"incidental")
    (pkg / "skills" / "owlbear-change-shaping" / "SKILL.md.bak").write_text("old")
    assert codebase.identity(pkg) == first
    (pkg / "a.py").write_text("x = 2\n")
    assert codebase.identity(pkg) != first
    (pkg / "a.py").write_text("x = 1\n")
    assert codebase.identity(pkg) == first
    (pkg / "web" / "page.html").write_text("<p>!")
    assert codebase.identity(pkg) != first
    assert Host(Store(tmp_path), tmp_path).record.code == codebase.CURRENT == codebase.identity()


def test_every_file_the_package_tracks_is_in_its_code_identity():
    tracked = subprocess.run(  # noqa: S603 - Fixture Git ls-files argv with literal operands; no shell.
        [resolve_git_executable(), "ls-files", "-z", "."],
        cwd=codebase.ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.split("\0")
    assert {Path(p) for p in tracked if p} <= {p.relative_to(codebase.ROOT) for p in codebase.shipped()}


def test_an_unreadable_shipped_file_is_the_identity_and_does_not_fail_import(tmp_path):
    pkg = tmp_path / "pkg"
    (pkg / "agents").mkdir(parents=True)
    (pkg / "local_system").mkdir()
    (pkg / "local_system" / "codebase.py").write_text(Path(codebase.__file__).read_text())
    (pkg / "agents" / "owlbear-builder.agent.md").write_text("# builder")
    (pkg / "agents" / "owlbear-builder.agent.md").chmod(0)
    try:
        spec = importlib.util.spec_from_file_location("copied_codebase", pkg / "local_system" / "codebase.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.CURRENT == codebase.identity(pkg) == "unreadable: agents/owlbear-builder.agent.md"
    finally:
        (pkg / "agents" / "owlbear-builder.agent.md").chmod(0o644)


def test_a_host_starts_no_runner_while_its_code_differs_and_again_once_it_returns(store, tmp_path, capsys):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    fake.host.code = lambda: "edited"
    assert fake.host.tick(NOW) == []
    assert fake.host.tick(NOW) == []
    assert capsys.readouterr().out.count(host.RESTART) == 1
    assert fake.host.runner("c1") is None
    fake.host.code = lambda: "unreadable: web/changes.html"
    assert fake.host.tick(NOW) == []
    assert fake.host.tick(NOW) == []
    assert capsys.readouterr().out.count("no runner starts: Delivery's code cannot be read: web/changes.html") == 1
    fake.host.code = lambda: fake.host.record.code
    assert fake.host.tick(NOW) == ["c1"]
    assert "runners start again" in capsys.readouterr().out


def test_a_host_whose_own_code_was_unreadable_at_start_starts_no_runner(store, tmp_path, capsys):
    fake = Fake(store, tmp_path)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    fake.host.record = fake.host.record.model_copy(update={"code": "unreadable: golden/good.html"})
    fake.host.code = lambda: "unreadable: golden/good.html"
    assert fake.host.tick(NOW) == []
    assert "cannot be read: golden/good.html" in capsys.readouterr().out


def test_a_runner_beside_a_host_of_other_code_runs_and_writes_nothing(store, tmp_path, capsys):
    save(store, Change(slug="c1", step=Step(kind=StepKind.BUILD)))
    store.put_inbox("c1", IntentItem(at=NOW, intent="pause"))
    before = store.rev("c1")
    record = host.HostRecord(url="http://127.0.0.1:9/", token="t", pid=os.getpid(), started_at=NOW, code="older")  # noqa: S106
    (store.root / "host.json").write_text(record.model_dump_json())
    dir_fd = os.open(store.root, os.O_RDONLY)
    lock_fd = open_lock(dir_fd, blocking=False, name="host.lock")
    os.close(dir_fd)
    try:
        assert runner.main(["c1", "--repo", str(tmp_path)]) == 1
        assert capsys.readouterr().out == f"c1: {host.RESTART}\n"
        assert store.rev("c1") == before
        with store.db.read() as db:
            assert db.execute("SELECT count(*) FROM inbox").fetchone() == (1,)
        assert host.RESTART in cli.show_status(store, NOW).splitlines()
    finally:
        os.close(lock_fd)


def waiting_on(fake, kind, when=NOW):
    c = Change(slug="c1", step=Step(kind=StepKind.BUILD), names=Names(worktree=fake.worktree))
    return apply(c, StepResult(exit=Exit.RETRY, cause=f"{kind}:build:sdk", reason="HTTP 503"), when)


def probing(fake, *answers):
    probes, left = [], iter(answers)
    fake.host.reach = lambda name: (probes.append(name), next(left))[1]
    return probes


def at(seconds):
    return NOW + timedelta(seconds=seconds)


def tick(fake, seconds):
    fake.host.clock = lambda: float(seconds)
    return fake.host.tick(at(seconds))


def test_a_malformed_profile_skips_the_probe_but_still_folds_an_unrelated_no_pr_answer(store, tmp_path, capsys):
    fake = Fake(store, tmp_path)
    probes = probing(fake, None)
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert tick(fake, 0) == []
    waiting = store.read("c1").outcome
    save(store, asking(fake).model_copy(update={"slug": "c2"}))
    store.put_inbox("c2", AnswerItem(at=NOW, question="q1", text="German"))
    malformed = '{"format": 5, "entries":'
    path = store.root / "profile.json"
    path.write_text(malformed)
    with pytest.raises(StoreError) as caught:
        store.read_profile()
    whole = failure(caught.value)
    fake.host.down = True
    assert tick(fake, 1) == ["c2"]
    assert (path.read_text(), store.read("c1").outcome) == (malformed, waiting)
    assert (probes, fake.host.down, fake.host.back) == ([], True, {})
    assert (fake.host.offline, fake.host.probe_at, fake.host.failed) == ({"c1"}, 11.0, "")
    answered = store.read("c2")
    assert (answered.questions[0].answer.text, answered.outcome, answered.names.pr) == ("German", None, None)
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox WHERE slug = 'c2'").fetchone() == (0,)
    assert logged(capsys.readouterr().out, "network probe skipped: ") == [whole]
    fake.host.failed = "an independent pass failure"
    http = client(store, fake)
    response = http.get("/api/next/project")
    assert (response.status_code, response.json()) == (
        200,
        {
            "notes": [
                f"The project profile could not be read: {whole}",
                "The host's last pass failed: an independent pass failure",
            ]
        },
    )
    assert len(http.get("/api/next/changes").json()) == 2
    assert capsys.readouterr().out == ""  # rendering the note adds no log


def test_a_failed_probe_logs_only_changed_errors_and_a_real_success_resets_it(
    store, tmp_path, monkeypatch, capsys, whole_error
):
    fake = Fake(store, tmp_path)
    probes = probing(fake, "unreachable")
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    store.write_profile(Profile())
    assert tick(fake, 0) == []
    first, changed = StoreError(whole_error), StoreError(f"{whole_error}\na changed diagnostic")
    for error in (first, changed):
        error.add_note("a note added on the way up")
    current = [first]
    read = store.read_profile

    def reading():
        if current[0] is not None:
            raise current[0]
        return read()

    monkeypatch.setattr(store, "read_profile", reading)
    for seconds in (1, 5, 11):
        assert tick(fake, seconds) == []
    assert logged(capsys.readouterr().out, "network probe skipped: ") == [failure(first)]
    current[0] = changed
    assert tick(fake, 21) == []
    assert logged(capsys.readouterr().out, "network probe skipped: ") == [failure(changed)]
    current[0] = None
    assert tick(fake, 31) == []
    assert (probes, fake.host.down, fake.host.back) == (["github.com"], True, {})
    assert capsys.readouterr().out == ""
    current[0] = changed
    assert tick(fake, 41) == []
    assert logged(capsys.readouterr().out, "network probe skipped: ") == [failure(changed)]


@pytest.mark.parametrize("operation", ["observe", "barrier"])
def test_a_real_pr_needs_its_profile_for_observation_and_the_fold_barrier(store, tmp_path, monkeypatch, operation):
    c = Change(slug="c1", step=Step(kind=StepKind.MERGE), names=Names(pr=7))
    save(store, c)
    after = c.model_copy(deep=True)
    after.intent.paused_at = NOW

    def unreadable():
        msg = "the real PR's profile is unreadable"
        raise StoreError(msg)

    monkeypatch.setattr(store, "read_profile", unreadable)
    with pytest.raises(StoreError, match="the real PR's profile is unreadable"):
        engine.observe(store, tmp_path, "c1") if operation == "observe" else queue.barrier(store, tmp_path)(c, after)


def test_a_change_waiting_on_the_network_wakes_once_the_probe_sees_the_network_return(store, tmp_path):
    fake = Fake(store, tmp_path)
    probes = probing(fake, "unreachable", None)
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert tick(fake, 0) == []
    assert tick(fake, 1) == []
    assert tick(fake, 5) == []  # at most one probe every ten seconds
    assert tick(fake, 11) == ["c1"]  # long before the pause ends at 60 s
    assert probes == ["github.com", "github.com"]
    assert store.read("c1").outcome.wake_at == at(11)


def test_no_wait_ends_early_without_an_observed_return_or_for_a_capacity_wait(store, tmp_path):
    fake = Fake(store, tmp_path)
    probes = probing(fake, None, None)
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert [tick(fake, s) for s in (0, 1, 11)] == [[], [], []]  # the network never looked down
    assert probes == ["github.com", "github.com"]
    fake = Fake(store, tmp_path)
    probes = probing(fake, "unreachable", None)
    save(store, waiting_on(fake, ErrorKind.CAPACITY))
    assert [tick(fake, s) for s in (0, 1, 11)] == [[], [], []]
    assert probes == []


def test_a_network_return_wakes_a_change_that_was_locked_when_the_probe_saw_it(store, tmp_path):
    fake = Fake(store, tmp_path)
    probes = probing(fake, "unreachable", None)
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert [tick(fake, s) for s in (0, 1)] == [[], []]
    with store.lock("c1"):
        assert tick(fake, 11) == []  # the network returned while another writer held c1
    assert tick(fake, 12) == ["c1"]
    assert probes == ["github.com", "github.com"]
    assert store.read("c1").outcome.wake_at == at(12)


def test_a_network_return_does_not_wake_a_wait_that_began_after_it(store, tmp_path):
    fake = Fake(store, tmp_path)
    probing(fake, "unreachable", None)
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert [tick(fake, s) for s in (0, 1)] == [[], []]
    with store.lock("c1"):
        assert tick(fake, 11) == []
    save(store, later := waiting_on(fake, ErrorKind.NETWORK, at(11.5)))
    assert [tick(fake, s) for s in (12, 13)] == [[], []]
    assert store.read("c1").outcome.wake_at == later.outcome.wake_at


def test_network_probes_keep_a_ten_second_schedule_from_each_probe_start(store, tmp_path):
    fake = Fake(store, tmp_path)
    clock, probes = [0.0], []
    fake.host.clock = lambda: clock[0]
    fake.host.reach = lambda _name: (probes.append(clock[0]), clock.__setitem__(0, clock[0] + 3), "unreachable")[2]
    save(store, waiting_on(fake, ErrorKind.NETWORK))
    assert fake.host.interval() == host.TICK  # no Change was seen waiting yet
    fake.host.tick(at(0))
    assert fake.host.interval() == 0  # the first probe is due
    fake.host.tick(at(0))  # the probe takes three seconds
    assert (probes, clock[0], fake.host.interval()) == ([0.0], 3.0, 7.0)
    clock[0] = 9.9
    fake.host.tick(at(10))
    clock[0] = 10.0
    fake.host.tick(at(10))
    assert probes == [0.0, 10.0]


def paused(fake, flag):
    fake.host.paused = lambda: flag[0]
    fake.host.observe_pr = lambda _slug: ("open", True)  # neither applied while paused: only a PR's end is


def test_while_paused_input_and_the_owners_pull_are_applied_and_nothing_else_starts(store, tmp_path, monkeypatch):
    fake, flag = Fake(store, tmp_path), [True]
    paused(fake, flag)
    save(store, asking(fake).model_copy(update={"pull_requested": NOW}))
    store.put_inbox("c1", AnswerItem(at=NOW, question="q1", text="German"))
    pulled = []
    monkeypatch.setattr(host.pullback, "run", lambda *_a: pulled.append(True) or Pullback(state="updated", at=NOW))
    assert fake.host.tick(NOW) == []
    c = store.read("c1")
    assert (c.outcome, c.pull_requested, fake.host.runner("c1"), pulled) == (None, None, None, [True])  # TD-287
    said = status(c, fake.host.activity("c1"), NOW)
    assert (said.line, said.action, said.actor) == ("Build 1/1 · Delivery is paused: continues after Resume",
                                                     "Resume Delivery", "you")  # fmt: skip
    flag[0] = False
    fake.host.observe_pr = lambda _slug: (None, False)
    assert fake.host.tick(NOW) == ["c1"]


def test_a_pr_merged_while_paused_starts_its_cleanup(store, tmp_path):
    """TD-303: maintenance OwlBear starts itself runs while paused, a merged PR's cleanup with it."""
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    save(store, asking(fake))
    fake.host.observe_pr = lambda _slug: ("merged", False)
    merges = []
    fake.host.merged = merges.append
    assert (fake.host.tick(NOW), store.read("c1").step.kind) == (["c1"], StepKind.CLEANUP)
    fake.host.tick(NOW)  # its cleanup's passes are no second merge
    assert merges == [Path(store.read("c1").names.worktree)]


def test_a_merge_by_the_merge_step_tells_the_machine_once(store, tmp_path):
    """The merge step's runner moves the Change to cleanup itself, before the host sees the merged pull request."""
    fake = Fake(store, tmp_path)
    c = Change(slug="c1", step=Step(kind=StepKind.MERGE), names=Names(worktree=fake.worktree))
    save(store, apply(c, StepResult(exit=Exit.DONE), NOW))
    assert store.read("c1").step.kind == StepKind.CLEANUP
    fake.host.observe_pr = lambda _slug: (None, False)
    merges = []
    fake.host.merged = merges.append
    fake.host.tick(NOW)
    fake.host.observe_pr = lambda _slug: ("merged", False)
    fake.host.tick(NOW)  # the pull request's state arrives later: no second merge
    assert merges == [Path(fake.worktree)]


def test_a_permission_to_pass_the_pause_holds_only_for_its_own_pass(store, tmp_path):
    fake, flag = Fake(store, tmp_path), [True]
    paused(fake, flag)
    c = asking(fake).model_copy(update={"outcome": None, "step": Step(kind=StepKind.SHAPE, mode="challenge")})
    save(store, c)
    assert fake.host._one("c1", NOW)  # noqa: SLF001 - a paused pass lets the challenge through
    save(store, store.read("c1").model_copy(update={"step": Step(kind=StepKind.PLAN)}))
    flag[0] = False
    assert fake.host._one("c1", NOW)  # noqa: SLF001 - planning is due once resumed
    flag[0] = True  # paused again before that pass launches
    assert fake.host._launch("c1") is False  # noqa: SLF001


def test_a_paused_fold_still_takes_a_queued_pr_out_through_the_barrier(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    seen = []

    def barrier(_store, _repo):
        return lambda before, after: seen.append((before.intent.paused_at, after.intent.paused_at)) or after

    monkeypatch.setattr(host.queue, "barrier", barrier)
    save(store, asking(fake))
    store.put_inbox("c1", IntentItem(at=NOW, intent="pause"))
    assert (fake.host.tick(NOW), seen) == ([], [(None, NOW)])  # TD-284: the dequeue goes out at once


@pytest.mark.parametrize(
    ("step", "shaped", "runs"),
    [(Step(kind=StepKind.CLEANUP, task="t1"), None, True),
     (Step(kind=StepKind.SHAPE, mode="challenge", task="t1"), None, True),
     (Step(kind=StepKind.SHAPE, mode="planned", task="t1"), None, False),
     (Step(kind=StepKind.SHAPE, task="t1"), ShapingCapture(key="k"), True),
     (Step(kind=StepKind.BUILD, task="t1"), None, False)],
)  # fmt: skip
def test_while_paused_only_a_cleanup_or_the_owners_brief_challenge_starts(store, tmp_path, step, shaped, runs):
    """TD-287, TD-303: never while OwlBear or the project stops, nor once the owner asked to stop when idle.

    The draft's requested capture is shaping too (D-01M5DW3X0016A1M4CK96QKWM6Z).
    """
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    c = asking(fake).model_copy(update={"outcome": None, "step": step, "shaped": shaped})
    c.brief.ui = shaped is not None
    save(store, c)
    assert (status(c, fake.host.activity("c1"), NOW).action == "Resume Delivery") is not runs
    fake.host.draining = lambda: True
    assert fake.host.tick(NOW) == []
    fake.host.draining, fake.host.closed = (lambda: False), (lambda: True)
    assert fake.host.tick(NOW) == []
    fake.host.closed = lambda: False
    assert fake.host.tick(NOW) == (["c1"] if runs else [])


def test_the_shapers_later_brief_read_runs_while_paused_and_what_follows_waits(store, tmp_path):
    fake, flag = Fake(store, tmp_path), [True]
    paused(fake, flag)
    c = briefed(fake)
    save(store, c.model_copy(update={"outcome": Outcome(exit=Exit.PENDING, waiting=Waiting.CHAT, who="you",
                                                        reason="approve brief v2", at=NOW)}))  # fmt: skip
    http = client(store, fake)
    assert fake.host.tick(NOW) == []
    asked = http.post("/api/next/briefs/challenge", json={"change": "c1", "version": 2})
    assert asked.json()["round"] == 2
    assert fake.host.tick(NOW) == ["c1"]
    with store.lock("c1") as lock:  # the challenger's clean verdict, as brief_round.judged counts it
        c = store.read("c1")
        active = c.brief_read.request
        active.readers["route"] = brief_review.BriefReadResult(findings=[])
        brief_rounds.complete(c, active, NOW)
        store.write(lock, c)
    fake.live.clear()
    assert http.post("/api/next/changes/c1/approve-brief", json={"version": 2}).json() == {"accepted": "brief-approval"}
    assert (fake.host.tick(NOW), store.read("c1").step.kind) == ([], StepKind.PLAN)
    flag[0] = False
    assert fake.host.tick(NOW) == ["c1"]


def test_a_runner_gone_while_paused_is_charged_and_forgotten_and_nothing_starts(store, tmp_path):
    fake, flag = Fake(store, tmp_path), [False]
    paused(fake, flag)
    fake.host.observe_pr = lambda _slug: (None, False)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    assert fake.host.tick(NOW) == ["c1"]
    flag[0] = True
    assert fake.host.tick(NOW) == []  # alive: it finishes on its own (TD-282)
    finishing = status(store.read("c1"), Activity(host_up=True, runner_alive=True, paused=True), NOW)
    assert finishing.line == "Build 1/1 · finishing build (started before the restart)"
    fake.live.clear()
    fake.host.observe_pr = lambda _slug: ("open", True)  # only a PR's end applies while paused (TD-303)
    assert fake.host.tick(NOW) == []
    c = store.read("c1")
    assert (c.outcome.exit, fake.host.runner("c1"), fake.pid) == (Exit.RETRY, None, 101)


def test_while_paused_no_check_environment_launches_or_is_disposed(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    calls = environment(store, fake, monkeypatch)
    assert (fake.host.tick(NOW), calls["start"], calls["dispose"]) == ([], [], [])
    assert store.read("c1").env.pgid is None


def test_before_a_stop_when_idle_the_paused_pass_stops_the_check_environment(store, tmp_path, monkeypatch):
    """TD-288: it launches again after the next start, since nothing of it is recorded as running."""
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    calls = environment(store, fake, monkeypatch, pids={900: 2.0}, pgid=900, ready_at=NOW, launched_at=NOW)
    fake.host.draining = lambda: True
    calls["left"] = [{900: "npm"}]
    assert (fake.host.tick(NOW), store.read("c1").blocked.action) == ([], "End processes 900")
    assert (fake.host.tick(NOW), calls["dispose"], calls["start"]) == ([], [{900: 2.0}, {900: 2.0}], [])
    e = store.read("c1").env
    assert (e.pids, e.pgid, e.ready_at, e.launched_at, fake.host.env_action(store.read("c1"))) == (
        {}, None, None, None, "launch"
    )  # fmt: skip


def test_a_launch_that_left_no_pids_is_found_and_stopped_before_a_stop_when_idle(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    calls = environment(store, fake, monkeypatch, launched_at=NOW)
    fake.host.draining = lambda: True
    at = launched(store, 902)  # the crash came before its group was recorded
    assert (fake.host.tick(NOW), calls["dispose"], store.read("c1").env.launched_at) == ([], [{902: at}], None)


def test_a_liveness_stop_found_while_paused_clears_once_its_processes_are_gone(store, tmp_path):
    fake, flag = Fake(store, tmp_path), [False]
    paused(fake, flag)
    fake.host.observe_pr = lambda _slug: (None, False)
    save(store, asking(fake).model_copy(update={"outcome": None}))
    assert fake.host.tick(NOW) == ["c1"]
    flag[0] = True
    fake.live.clear()
    fake.tree = {4242: (101, "sleep")}
    assert fake.host.tick(NOW) == []
    assert (store.read("c1").blocked.action, fake.host.runner("c1").pid) == ("End processes 4242", 101)
    fake.tree = {}
    assert fake.host.tick(NOW) == []
    assert (store.read("c1").blocked, fake.host.runner("c1"), fake.pid) == (None, None, 101)


def test_a_network_wait_while_paused_never_spins_the_scheduler(store, tmp_path):
    fake = Fake(store, tmp_path)
    paused(fake, [True])
    fake.host.offline = {"c1"}  # its probe deadline passed long ago; no probe runs while paused
    assert fake.host.interval() == host.TICK


def test_no_check_environment_starts_once_the_host_pauses_during_its_pass(store, tmp_path, monkeypatch):
    fake = Fake(store, tmp_path)
    calls = environment(store, fake, monkeypatch)
    asked = [0]

    def paused():  # the pass began before a project's stop closed its gate
        asked[0] += 1
        return asked[0] > 2

    fake.host.paused = paused
    assert fake.host.tick(NOW) == []
    assert (calls["start"], store.read("c1").env.launched_at, asked[0]) == ([], None, 3)


def client(store, fake, **headers):
    auth = {"authorization": "Bearer tok"} | headers
    return TestClient(api.create_app(store, "tok", fake.host), base_url="http://127.0.0.1", headers=auth)


def queued(store):
    with store.db.read() as db:
        return [item for (item,) in db.execute("SELECT item FROM inbox WHERE slug = 'c1'")]


def stopped(fake, kind=StepKind.BUILD, stop=None):
    c = asking(fake).model_copy(update={"step": Step(kind=kind, task="t1")})
    stop = stop or Stop(kind=ErrorKind.STATE, reason="GitHub refused", action="Resolve it in GitHub",
                        resume="GitHub agrees", at=NOW)  # fmt: skip
    return apply(c, StepResult(exit=Exit.STOP, reason=stop.reason, stop=stop), NOW)


SHOWN = {"action": "Resolve it in GitHub", "at": "2026-10-10T12:00:00Z"}  # the stop of stopped(), as the page shows it


def inventory_stopped(c):
    """The returned #1342 incident shape, without private project data or an invented repair."""
    proposal = (
        "Delivery could not read the names of every check this project's CI runs before a merge "
        "(the CI check-detection evidence changed). It waits for the checks GitHub requires, for every check "
        "that starts on the pull request, and for those it could read: none it could read. Merge on that basis?"
    )
    c.step = Step(kind=StepKind.FOLLOW)
    c.brief.approved_version = c.brief.version
    c.questions = [
        Question(
            id=f"q{i}",
            step=StepKind.FOLLOW,
            text=proposal,
            cause=f"gate:follow:declared-{i}",
            answer=Answer(option="yes", at=NOW),
        )
        for i in (4, 5)
    ]
    reason = (
        f"Delivery could not resolve this by itself.\n\nDetails: {proposal}\n\n"
        "It reached you twice already (q4, q5): Delivery handles it now."
    )
    c.stop = Stop(
        kind=ErrorKind.GATE,
        reason=reason,
        action=question_gate.PAUSE_OR_ABANDON,
        resume="The Change is paused or abandoned",
        at=NOW,
    )
    c.outcome = Outcome(exit=Exit.STOP, cause=c.questions[-1].cause, reason=reason, at=NOW)
    return c


def test_exhausted_inventory_stop_keeps_its_evidence_and_cannot_rerun(store, tmp_path):
    fake = Fake(store, tmp_path)
    c = inventory_stopped(asking(fake))
    c.intent.paused_at = NOW
    c.pending_question = None
    c.outcome = None
    c.stop = None
    q = c.questions[-1].model_copy(update={"answer": None})
    assert question_gate.offered(c, q, NOW) is None
    assert "Delivery stops this step" in c.stop.reason
    assert c.stop.action == "Pause or abandon the Change"
    assert c.stop.resume == "The Change is paused or abandoned"
    save(store, c)
    page = client(store, fake)
    detail = page.get("/api/next/changes/c1").json()
    assert detail["reading"]["record"] == "stop"  # the recorded stop shows, held apart from its evidence
    assert detail["recovery"] is None
    said = detail["reading"]  # the pause beside the stop it keeps: why apart from the evidence, and no rerun offered
    assert (said["do"], said["resume"], said["why"], said["evidence"]) == (
        [c.stop.action],
        True,
        c.stop.explanation,
        c.stop.evidence,
    )
    assert (said["offered"], c.stop.evidence in said["why"]) == ("inventory", False)
    body = {"action": question_gate.RERUN, "at": NOW.isoformat()}
    response = page.post("/api/next/changes/c1/recovery", json=body)
    assert response.status_code == 409
    with store.lock("c1") as lock:
        after = store.fold(lock, "c1", NOW)[0]
    assert after.stop == c.stop
    assert after.intent.paused_at == NOW
    assert after.questions == c.questions
    assert after.budgets == c.budgets
    # a paused usage gate held apart shows its details once, in the stop's evidence; beside a blocker, in its question
    gate = Question(
        id="q9",
        step=StepKind.FOLLOW,
        text="The step's model is unknown: unread.",
        headline="Run again?",
        details="Usage: unread",
        options=[Option(id="retry", label="Run the step again", next="retry")],
        cause=failures.cause_key(ErrorKind.LIVENESS, StepKind.FOLLOW, failures.UNREAD),
    )
    outcome = Outcome(exit=Exit.ASK, cause=gate.cause, question="q9", reason=gate.text, evidence_apart=True, at=NOW)
    gated = after.model_copy(update={"stop": None, "questions": [gate], "outcome": outcome})
    for blocked, record in ((None, "gate"), (runner_end.block({7: "python"}, NOW), "blocked")):
        save(store, gated.model_copy(update={"blocked": blocked}))
        detail = page.get("/api/next/changes/c1").json()
        assert (detail["reading"]["record"], "details" in detail["question"]) == (record, bool(blocked))
        assert detail["reading"]["evidence"] == (blocked.evidence if blocked else gate.details)


def test_resume_leaves_a_stop_and_the_owners_recovery_reruns_its_step(store, tmp_path):
    """#754: Resume clears only a pause; the owner's recovery on the Changes page clears the stop."""
    fake = Fake(store, tmp_path)
    save(store, stopped(fake))
    api_ = client(store, fake)
    assert api_.post("/api/next/changes/c1/intent", json={"intent": "resume"}).status_code == 200
    assert fake.host.tick(NOW) == []
    assert store.read("c1").outcome.exit == Exit.STOP
    assert (
        api_.get("/api/next/changes/c1").json()["recovery"]
        == {"reason": "GitHub refused", "settings": {"reason": ""}, "passes": False} | SHOWN
    )
    answer = api_.post("/api/next/changes/c1/recovery", json=SHOWN)
    assert (answer.status_code, answer.json()) == (200, {"accepted": "recovery"})
    assert [(i["kind"], i["action"]) for i in map(json.loads, queued(store))] == [("recovery", "Resolve it in GitHub")]
    assert fake.host.tick(NOW) == ["c1"]
    assert (store.read("c1").stop, store.read("c1").outcome) == (None, None)


@pytest.mark.parametrize(
    ("kind", "mode"), [(StepKind.BUILD, None), (StepKind.CLEANUP, None), (StepKind.SHAPE, "challenge")]
)
@pytest.mark.parametrize("pause", ["change", "delivery"])
def test_a_recovery_while_paused_clears_the_stop_and_only_a_cleanup_runs_before_resume(
    store, tmp_path, pause, kind, mode
):
    """Before Resume, the rerun of a cleanup runs; that of the brief challenge the owner asked for runs while only
    Delivery is paused, as the page's recovery says (``passes``)."""
    fake, flag = Fake(store, tmp_path), [pause == "delivery"]
    paused(fake, flag)
    c = stopped(fake, kind)
    c.step.mode = mode
    save(store, c.model_copy(update={"intent": c.intent.model_copy(update={"paused_at": NOW})}) if pause == "change"
         else c)  # fmt: skip
    api_ = client(store, fake)
    passing = kind == StepKind.CLEANUP or mode == "challenge"  # through Delivery's pause
    assert api_.get("/api/next/changes/c1").json()["recovery"]["passes"] is passing
    assert api_.post("/api/next/changes/c1/recovery", json=SHOWN).status_code == 200
    runs = ["c1"] if kind == StepKind.CLEANUP or (passing and pause == "delivery") else []
    assert fake.host.tick(NOW) == runs
    after = store.read("c1")
    assert (after.stop, after.intent.paused_at is not None, fake.host.paused()) == (None, pause == "change",
                                                                                   pause == "delivery")  # fmt: skip
    if runs:
        return
    if pause == "change":
        api_.post("/api/next/changes/c1/intent", json={"intent": "resume"})
    flag[0] = False
    fake.host.observe_pr = lambda _slug: (None, False)
    assert fake.host.tick(NOW) == ["c1"]


def wrong_merge(fake, store):
    c = asking(fake).model_copy(update={"outcome": None})
    delivery_target.halt(c, "PR #7 merged into release, not main", NOW)
    save(store, c)
    store.put_inbox("c1", AnswerItem(at=NOW, question=loop.open_question(c).id, option="pause"))
    with store.lock("c1") as lock:
        return store.fold(lock, "c1", NOW)[0]


NOT_STOPPED, STALE = "This Change is not stopped", "The stop changed since the page showed it; reload"
LIVENESS = Stop(kind=ErrorKind.LIVENESS, reason="processes still present: 7", action="End processes 7",
                resume="The host sees none of them", at=NOW)  # fmt: skip


@pytest.mark.parametrize(
    ("case", "why"),
    [("asking", NOT_STOPPED), ("finished", "This Change has finished"), ("wrong merge", NOT_STOPPED),
     ("held", "This stop ends only when you abandon or pause the Change; answer its question"),
     ("liveness", "This stop clears itself once the host sees none of the step's processes"), ("stale", STALE),
     ("older page", STALE)],
)  # fmt: skip
def test_a_stop_the_owner_cannot_clear_is_refused_and_nothing_is_queued(store, tmp_path, case, why):
    fake = Fake(store, tmp_path)
    held = delivery_target.stop(asking(fake), "PR #7 merged into release, not main", NOW)
    c = {
        "asking": lambda: asking(fake), "finished": lambda: stopped(fake).model_copy(update={"finished_at": NOW}),
        "wrong merge": lambda: wrong_merge(fake, store), "held": lambda: stopped(fake, stop=held),
        "liveness": lambda: stopped(fake, stop=LIVENESS), "stale": lambda: stopped(fake),
        "older page": lambda: stopped(fake),
    }[case]()  # fmt: skip
    save(store, c)
    api_ = client(store, fake)
    changed = {"stale": {"action": "Resolve it elsewhere"}, "older page": {"at": "2026-10-10T11:00:00Z"}}
    answer = api_.post("/api/next/changes/c1/recovery", json=SHOWN | changed.get(case, {}))
    assert (answer.status_code, answer.json()["detail"], queued(store)) == (409, why, [])
    assert (api_.get("/api/next/changes/c1").json()["recovery"] is None) is (case not in changed)
    with store.lock("c1") as lock:
        assert store.fold(lock, "c1", NOW)[0].stop == c.stop


@pytest.mark.parametrize(("machine_fault", "project_fault"), [(True, False), (False, True), (True, True)])
def test_the_recovery_read_keeps_why_settings_cannot_be_read(store, tmp_path, machine_fault, project_fault):
    if machine_fault:
        (local_home.root() / registry.MACHINE).write_text("{not json")
    if project_fault:
        store.config_path.write_text("{not json")
    fake = Fake(store, tmp_path)
    save(store, stopped(fake))
    recovery = client(store, fake).get("/api/next/changes/c1").json()["recovery"]
    block = work_block.of_store(store)
    assert (f"{registry.MACHINE} is unreadable" in block, f"state of {store.config_path} is unreadable" in block) == (
        machine_fault,
        project_fault,
    )
    assert recovery["settings"] == {"reason": block}


@pytest.mark.parametrize("damaged", ["machine", "project"])
def test_no_recovery_while_settings_cannot_be_read(store, tmp_path, damaged):
    if damaged == "machine":
        (local_home.root() / registry.MACHINE).write_text("{not json")
    else:
        store.config_path.write_text("{not json")
    fake = Fake(store, tmp_path)
    save(store, stopped(fake))
    api_ = client(store, fake)
    why = api_.get("/api/next/changes/c1").json()["recovery"]["settings"]["reason"]
    assert why == work_block.of_store(store)
    answer = api_.post("/api/next/changes/c1/recovery", json=SHOWN)
    assert (answer.status_code, answer.json()["detail"], queued(store)) == (
        409,
        f"The settings can't be read ({why}); fix them on the Settings page to run the step again",
        [],
    )


def test_a_recovery_is_checked_and_queued_under_the_changes_lock(store, tmp_path):
    """No pass can stop the Change again between the route's check and its queueing."""
    fake = Fake(store, tmp_path)
    save(store, stopped(fake))
    with store.lock("c1"):
        answer = client(store, fake).post("/api/next/changes/c1/recovery", json=SHOWN)
    assert (answer.status_code, answer.json()["detail"].endswith("; try again"), queued(store)) == (409, True, [])


def test_a_chat_cannot_clear_a_stop(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, stopped(fake))
    chat = {chat_contract.USE: "chat", chat_contract.HEADER: str(chat_contract.CHAT)}
    answer = client(store, fake, **chat).post("/api/next/changes/c1/recovery", json=SHOWN)
    refused = "Only the owner clears a stop, on the Changes page"
    assert (answer.status_code, answer.json()["detail"], queued(store)) == (403, refused, [])


def test_a_running_steps_stage_reaches_the_status_and_owlbear_status_from_the_store(store):
    """#718: events the runner's sessions log in the store reach the shared status through host.activity."""
    started = datetime.now(UTC) - timedelta(minutes=2)
    c = Change(slug="c1", plan=Plan(tasks=[Task(id="t1", title="greet")]),
               step=Step(kind=StepKind.BUILD, task="t1", started_at=started))  # fmt: skip
    save(store, c)
    record = host.HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=NOW, code=codebase.CURRENT)  # noqa: S106
    (store.root / "host.json").write_text(record.model_dump_json())
    dir_fd = os.open(store.root, os.O_RDONLY)
    host_fd = open_lock(dir_fd, blocking=False, name="host.lock")
    os.close(dir_fd)
    at = datetime.now(UTC).isoformat(timespec="seconds")
    who = {"at": at, "session": "b1", "role": "builder"}
    try:
        with store.lock("c1") as lock:  # the runner, another process than the host
            store.log(lock, "c1", who | {"event": "session", "id": "b1", "resumed": False})
            store.log(lock, "c1", who | {"event": "tool", "tool": "submit_result", "accepted": False, "errors": ["x"]})
            now = datetime.now(UTC)
            line = status(store.read("c1"), host.activity(store, "c1", host.running(store)), now).line
            assert line.startswith("Build 1/1 · fixing its refused result: greet · builder active")
            assert f"c1: {line}" in cli.show_status(store, now).splitlines()
    finally:
        os.close(host_fd)


def briefed(fake, *, approving: bool = False) -> Change:
    """Brief v2 saved after its loop ended on v1 (#986); *approving*: its round ended clean, the owner approving."""
    policy = RoundPolicy(max_rounds=3, max_findings=10, last_round_at=4, ask_owner_at=7)
    head, reason = ("2", "approve brief v2") if approving else ("1", "challenge brief v2, then approve it")
    ended = brief_review.BriefRead(
        policy=policy,
        snapshot=brief_review.Snapshot(version=int(head), items={}),
        verdicts=[Verdict(round=1, version=1)] + ([Verdict(round=2, version=2)] if approving else []),
    )
    brief = Brief(version=2, challenged=int(head), requested=None, approve_if_clean=2 if approving else None)
    return Change(
        slug="c1", handle="c1", brief=brief, brief_read=ended, step=Step(kind=StepKind.SHAPE),
        outcome=Outcome(exit=Exit.PENDING, waiting=Waiting.CHAT, who="you", reason=reason, at=NOW),
        names=Names(worktree=fake.worktree),
    )  # fmt: skip


def test_a_brief_version_saved_after_its_loop_ended_has_its_challenge_started_after_the_shapers_wait(store, tmp_path):
    fake = Fake(store, tmp_path)
    save(store, briefed(fake))
    assert fake.host.tick(NOW) == []
    assert store.read("c1").outcome.wake_at == NOW + timedelta(minutes=15)  # the save's time and the shaper's wait
    with store.lock("c1") as lock:  # a new save restarts the wait
        store.write(lock, briefs.drafted(store.read("c1"), BriefDraft.model_validate(DRAFT), "c1", "c1", Profile()))
    saved = store.read("c1").outcome
    assert (saved.wake_at, saved.at > NOW) == (None, True)
    assert fake.host.tick(NOW) == []
    assert store.read("c1").outcome.wake_at == saved.at + timedelta(minutes=15)
    assert fake.host.tick(saved.at + timedelta(minutes=14)) == []
    assert fake.host.tick(saved.at + timedelta(minutes=15)) == ["c1"]
    c = store.read("c1")
    assert (c.step.mode, c.brief.requested, c.brief_read.request.version, c.outcome) == ("challenge", 3, 3, None)


CHOICE = "Your choice is needed for F2, F5. The shaper will ask you in the shaping chat."


def finding(ident: str, state: str, *, owner: bool) -> brief_review.BriefFinding:
    return brief_review.BriefFinding(
        id=ident, reader="need", raised=1, state=state, owner=owner, place="AC-1", problem="p", ordinary_case="o"
    )


@pytest.mark.parametrize(
    ("findings", "reason"),
    [
        (
            [
                finding("F1", "open", owner=False),
                finding("F2", "open", owner=True),
                finding("F3", "settled", owner=True),
                finding("F5", "escalated", owner=True),
            ],
            CHOICE,
        ),
        (None, "challenge brief v3, then approve it"),
        ([finding("F1", "open", owner=False)], "challenge brief v3, then approve it"),
        ([finding("F3", "settled", owner=True)], "challenge brief v3, then approve it"),
    ],
)
def test_a_saved_revision_names_the_owners_choice_while_a_finding_marked_for_him_waits(
    store, tmp_path, findings, reason
):
    c = briefed(Fake(store, tmp_path))
    if findings is None:
        c.brief_read = None
    else:
        c.brief_read.findings = findings
    assert briefs.drafted(c, BriefDraft.model_validate(DRAFT), "c1", "c1", Profile()).outcome.reason == reason


def test_the_changes_list_names_the_owners_choice_after_a_revision_is_saved_through_its_route(store, tmp_path):
    fake = Fake(store, tmp_path)
    c = briefed(fake)
    c.brief_read.findings = [finding("F2", "open", owner=True), finding("F5", "escalated", owner=True)]
    save(store, c)
    assert briefs.save_brief(store, DRAFT | {"change": "c1"})[0] == 200
    (row,) = client(store, fake).get("/api/next/changes").json()
    assert (row["reading"]["why"], row["line"].endswith(CHOICE)) == (CHOICE, True)


def test_a_changes_page_row_shows_only_overlaps_that_can_still_collide(store, tmp_path):
    """#1436: a finished or abandoned Change shows no overlap; an open one hides only an overlap whose other names
    finished Changes alone, by handle or slug. An unknown, open, partly open or unreadable other keeps its line."""
    fake, step = Fake(store, tmp_path), Step(kind=StepKind.BUILD)
    others = ["c2", "aban", "c3", "c6", "c5", "gone-change"]
    overlaps = [Overlap(other=o, paths=[f"src/{o}.ts"]) for o in others]
    for slug, handle, update in [
        ("live", "c1", {}),
        ("merged", "c2", {"finished_at": NOW}),
        ("aban", "c4", {"intent": Intent(abandoned_at=NOW)}),
        ("open", "c3", {}),
        ("c6", "c7", {}),  # c6 is this open Change's slug and the next one's handle
        ("ended", "c6", {"finished_at": NOW}),
    ]:
        save(store, Change(slug=slug, handle=handle, step=step, overlaps=overlaps, **update))
    raw(store, "broken", json.dumps({"handle": "c5", "step": "not a step"}))
    with pytest.raises(StoreError):
        store.read("broken")
    rows = {r["slug"]: r for r in client(store, fake).get("/api/next/changes").json()}
    assert rows["live"]["reading"]["overlaps"] == [
        "overlaps with c3: src/c3.ts",
        "overlaps with c6: src/c6.ts",
        "overlaps with c5: src/c5.ts",
        "overlaps with slug: gone-change: src/gone-change.ts",
    ]
    assert ("overlaps" in rows["merged"]["reading"], "overlaps" in rows["aban"]["reading"]) == (False, False)
    assert store.read("merged").overlaps == overlaps  # the record keeps what was recorded


@pytest.mark.parametrize("pause", ["delivery", "change"])
def test_no_brief_challenge_starts_by_itself_while_delivery_or_the_change_is_paused(store, tmp_path, pause):
    fake, flag, later = Fake(store, tmp_path), [True], NOW + timedelta(minutes=16)
    save(store, briefed(fake))
    if pause == "delivery":
        paused(fake, flag)
    else:
        store.put_inbox("c1", IntentItem(at=NOW, intent="pause"))
    assert fake.host.tick(later) == []
    c = store.read("c1")
    assert (c.step.mode, c.brief.requested, c.outcome.wake_at) == (None, None, NOW + timedelta(minutes=15))
    if pause == "delivery":
        flag[0] = False
    else:
        store.put_inbox("c1", IntentItem(at=later, intent="resume"))
    assert fake.host.tick(later) == ["c1"]
    assert store.read("c1").step.mode == "challenge"


def test_the_shaper_without_a_wait_override_gets_the_recommended_wake_time(store, tmp_path, monkeypatch):
    monkeypatch.setattr(config.BASE.agents["shaper"], "challenge_wait", None)
    fake = Fake(store, tmp_path)
    save(store, briefed(fake))
    assert fake.host.tick(NOW) == []
    assert store.read("c1").outcome.wake_at == NOW + timedelta(minutes=15)


def test_a_refused_approval_the_owner_asked_for_waits_for_him_with_its_whole_reason(store, tmp_path, monkeypatch):
    why = "brief v2 cannot be approved yet: the decision list could not be read: OSError: [Errno 5] /data: offline"
    monkeypatch.setattr(brief_routes, "approved", lambda *_a: why)
    fake = Fake(store, tmp_path)
    save(store, briefed(fake, approving=True))
    assert fake.host.tick(NOW) == []
    c = store.read("c1")
    assert (c.brief.approve_if_clean, c.brief.approved_version, c.outcome.cause) == (None, None, brief_starts.REFUSED)
    assert c.outcome.reason == f"approve brief v2: the approval you asked for was refused: {why}"
    http = client(store, fake)  # where it surfaces: the approval panel, Approve usable again, and the list, whole
    brief = http.get("/api/next/changes/c1").json()["brief"]
    assert (brief["approve_refused"], brief["approve_off"]) == (c.outcome.reason, "")
    (row,) = http.get("/api/next/changes").json()
    assert (row["error"], row["line"].endswith(why)) == (True, True)


def test_an_abandonment_queued_during_the_challenge_does_not_approve(store, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(brief_routes, "approved", lambda *a: called.append(a) or "")
    fake = Fake(store, tmp_path)
    save(store, briefed(fake, approving=True))
    store.put_inbox("c1", IntentItem(at=NOW, intent="abandon"))  # pressed while the round ran
    fake.host.tick(NOW)
    c = store.read("c1")
    assert (c.step.kind, c.brief.approved_version) == (StepKind.CLEANUP, None)
    assert called == []


def test_an_approval_killed_before_it_is_written_is_made_by_the_next_pass(store, tmp_path, monkeypatch):
    fake, real = Fake(store, tmp_path), brief_routes.approved
    save(store, briefed(fake, approving=True))

    def killed(*_a: object) -> str:
        raise KeyboardInterrupt  # the host process, killed in the middle of its pass

    monkeypatch.setattr(brief_routes, "approved", killed)
    with pytest.raises(KeyboardInterrupt):
        fake.host.tick(NOW)
    assert store.read("c1").brief.approve_if_clean == 2  # still the owner's: no press is lost
    monkeypatch.setattr(brief_routes, "approved", real)
    fake.host.tick(NOW)
    c = store.read("c1")
    assert (c.brief.approved_version, c.brief.approve_if_clean, c.step.kind) == (2, None, StepKind.PLAN)
    assert c.brief.approved[-1].approve_if_clean is None  # consumed with the approval, never kept in its copy


def test_the_approval_the_owner_asked_for_is_made_while_delivery_is_paused(store, tmp_path):
    """#986: once the round raised nothing, the host approves as the owner's Approve would, even while paused."""
    fake = Fake(store, tmp_path)
    save(store, briefed(fake, approving=True))
    paused(fake, [True])
    assert fake.host.tick(NOW) == []
    c = store.read("c1")
    assert (c.brief.approved_version, c.brief.approve_if_clean, c.step.kind) == (2, None, StepKind.PLAN)
    assert fake.live == set()  # planning waits only for Resume
