"""The runner's decision gate and step context: current decisions, faults and whole wording."""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import subprocess
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, read, write
from owlbear_delivery_next.change_contracts import decision_wording
from owlbear_delivery_next.change_contracts.inbox import IntentItem
from owlbear_delivery_next.change_contracts.models import (
    Answer,
    Brief,
    BriefDecision,
    Change,
    Environment,
    ErrorKind,
    Exit,
    Names,
    PersonCheck,
    Plan,
    Question,
    Step,
    StepKind,
    Task,
    Waiting,
)
from owlbear_delivery_next.change_contracts.preparation import Preparation
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import environment
from owlbear_delivery_next.runtimes import challenge_input, sdk_adapter, step_answers, step_decisions, step_input
from owlbear_delivery_next.state_store import decision_actions, decision_store
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import check, prepare

if TYPE_CHECKING:
    from pathlib import Path

AT = datetime(2026, 10, 21, 9, tzinfo=UTC)
PROJECT = "shop-site"
K = StepKind


class Started(Exception):  # noqa: N818 - the worker's session would start here
    pass


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Pages are plain HTML", "statement": "The pages are plain HTML with no build step.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.APPROVED, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


@pytest.fixture
def shared(shared_repo) -> DataRepo:
    repo = DataRepo(shared_repo[0])
    repo.claim(PROJECT, "github.com/acme/shop-site")
    return repo


def put(shared: DataRepo, decision: Decision) -> Decision:
    write(decision, shared.root / PROJECT)
    return decision


def replace(shared: DataRepo, old: Decision, statement: str) -> Decision:
    """A successor in force, and *old* replaced: an accepted wording is never edited (TD-430)."""
    new = put(shared, make(title=old.title, statement=statement, links=(Link(type=LinkType.REPLACES, target=old.id),)))
    write(old.model_copy(update={"state": State.REPLACED}), shared.root / PROJECT, old.revision)
    return new


def change(kind: StepKind = K.BUILD, scope: tuple[str, ...] = ("web",), **fields) -> Change:
    brief = Brief(version=1, approved_version=1, challenged=1, approved_at=AT, title="Notes", scope=list(scope))
    plan = Plan(tasks=[Task(id="t1", title="Show notes", scope=list(scope), checks=["cd . && true"])])
    names = Names(branch="owlbear/c1", target="main")
    return Change(slug="c1", brief=brief, plan=plan, names=names, step=Step(kind=kind, task="t1"), **fields)


def stored(tmp_path: Path, shared: DataRepo | None, c: Change) -> Store:
    store = Store(tmp_path / "store", shared, PROJECT if shared else "")
    store.write(Lock("c1"), c)
    return store


@pytest.fixture
def ran(monkeypatch, held_sections) -> list[StepKind]:
    """The steps the runner started past the gate."""
    seen: list[StepKind] = []

    def record(_store, _lock, c, _repo):
        seen.append(c.step.kind)
        held_sections.append(step_decisions.held())

    monkeypatch.setattr(runner, "_agent", record)
    monkeypatch.setattr(runner, "_engine", record)
    return seen


@pytest.fixture
def held_sections() -> list[list[str]]:
    return []


def step(store: Store, repo: Path) -> Change:
    c = store.read("c1")
    runner._step(store, Lock("c1"), c, loop.next_step(c, AT), repo)  # noqa: SLF001
    return store.read("c1")


def scoped_rules(shared: DataRepo) -> tuple[Decision, Decision, Decision, Decision]:
    project = put(shared, make(title="API is versioned"))
    global_ = make(title="Reviews read the diff", scope=Scope.GLOBAL, project="")
    write(global_, shared.root)
    stem = "20261021-090000-c1"
    own = make(title="This Change is read only", scope=Scope.CHANGE, change=stem)
    write(own, shared.root / PROJECT / "changes" / stem)
    gone = put(shared, make(title="Old rule", state=State.WITHDRAWN))
    return project, global_, own, gone


def test_a_change_gives_its_planner_every_decision_in_force(tmp_path, shared, change_repo, monkeypatch):
    put(
        shared,
        make(
            title="Where do notes live?",
            statement="Notes live in one SQLite table.",
            origin=Origin.DECIDED,
            actor="owner",
            source=f"Change notes, brief v1 approved {AT.isoformat(timespec='seconds')}",
            rationale="From Change notes (merged).",
            read_back=AT.date().isoformat(),
        ),
    )
    project, global_, own, gone = scoped_rules(shared)
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    seen: list[str] = []

    def kept(_store, _lock, _change, path, config):
        seen.append(config(path).message)
        raise Started

    monkeypatch.setattr(runner, "_kept", kept)
    store = stored(tmp_path, shared, change(K.PLAN, scope=()))

    with pytest.raises(Started):
        step(store, change_repo)

    message = seen[0]
    assert message.count(step_decisions.HEAD) == 1
    assert "Notes live in one SQLite table." in message  # the earlier Change's project decision
    for rule in (project, global_, own):
        assert step_decisions.entry(rule) in message
    assert gone.id not in message
    assert "do not apply" not in message


# MERGE takes the same gate as PUBLISH; the failed refresh test runs it.
@pytest.mark.parametrize("kind", [K.BUILD, K.PUBLISH])
def test_the_next_step_reads_changed_decisions_without_asking(tmp_path, shared, ran, held_sections, kind):
    rule, global_, own, gone = scoped_rules(shared)
    store = stored(tmp_path, shared, change(kind))
    new = replace(shared, rule, "The pages are plain HTML and CSS with no build step.")

    c = step(store, tmp_path)

    assert (ran, c.outcome, loop.open_question(c)) == ([kind], None, None)
    assert c.questions == []
    assert (c.brief.approved_version, c.brief.scope) == (1, ["web"])
    (lines,) = held_sections
    assert all(step_decisions.entry(d) in lines for d in (new, global_, own))
    assert not any(d.id in line for d in (rule, gone) for line in lines)
    assert step(store, tmp_path).outcome is None
    assert ran == [kind, kind]


def test_pause_holds_the_step_and_resume_reads_changed_decisions_without_asking(tmp_path, shared, ran, held_sections):
    rule = put(shared, make())
    store = stored(tmp_path, shared, change())
    new = replace(shared, rule, "The pages are plain HTML, served as they are.")
    c, _ = loop.schedule(store.read("c1"), [IntentItem(at=AT, intent="pause")], AT)
    store.write(Lock("c1"), c)

    c = step(store, tmp_path)

    assert c.intent.paused_at is not None
    assert loop.next_step(c, AT) is None
    assert ran == []
    c, _ = loop.schedule(c, [IntentItem(at=AT, intent="resume")], AT)
    store.write(Lock("c1"), c)
    c = step(store, tmp_path)
    assert (c.outcome, c.questions, ran) == (None, [], [K.BUILD])
    (lines,) = held_sections
    assert step_decisions.entry(new) in lines


def test_an_unreadable_data_repository_stops_the_step(tmp_path, shared, ran):
    store = stored(tmp_path, shared, change())
    shutil.rmtree(shared.root / PROJECT)

    c = step(store, tmp_path)

    assert ran == []
    assert (c.outcome.exit, c.stop.kind) == (Exit.STOP, ErrorKind.STATE)
    assert "has no folder" in c.stop.reason
    assert "owlbear-next setup" in c.stop.action


def test_a_project_without_a_data_repository_runs_without_shared_rules(tmp_path, ran, held_sections):
    store = stored(tmp_path, None, change())
    assert step(store, tmp_path).outcome is None
    assert ran == [K.BUILD]
    assert held_sections == [["", step_decisions.HEAD, step_decisions.NONE]]


def test_a_conflicted_applicable_decision_stops_naming_it(tmp_path, shared, ran):
    store = stored(tmp_path, shared, change())
    flagged = put(shared, make(conflict=True))
    put(shared, make(conflict=True, state=State.WITHDRAWN))  # not in force

    c = step(store, tmp_path)

    assert ran == []
    assert c.stop.kind == ErrorKind.STATE
    assert c.stop.reason.count("D-") == 1
    assert flagged.id in c.stop.reason


def test_large_set_reaches_consumers_whole(tmp_path):
    rules = [make(title=f"Rule {n} " + "t" * 100, statement=f"{n:02} " + "s" * 236) for n in range(40)]
    section = step_decisions.section(rules)
    lines = section.lines
    assert sum(len(line) + 1 for line in lines if line.startswith("- D-")) > 12_000
    assert all(f"- {r.id} (project, approved): {r.title}: {r.statement}" in lines for r in rules)
    c = change()
    c.brief.non_goals = ["No  translations"]
    c.brief.decisions = [BriefDecision(id=new_id(), question="Where?", answer="In one table.", origin="decided")]
    with step_decisions.using(section):
        build = step_input.build(c, c.plan.tasks[0], tmp_path, [])
        prepare_check = step_input.check(c, PersonCheck(id="preview", steps=["open the preview"]), tmp_path, [])
        planner = step_input.plan(c, Profile(), tmp_path, {})
        planned = challenge_input.plan_challenge(c, Profile(), tmp_path, {})
        tree = SimpleNamespace(base="a" * 40, head="b" * 40, changed=())
        review = step_input.review(c, None, tmp_path, tree)
    assert all(line not in message for line in lines for message in (build, prepare_check))
    assert all(line in message for line in lines for message in (planner, planned.message, review.message))
    assert all(planned.sources[r.id] == review.sources[r.id] == f"{r.title}: {r.statement}" for r in rules)
    quoted = {"NG-1": "No translations", "SD-1": "Where? -> In one table."}  # every part of the brief can be quoted
    assert all(planned.sources[k] == review.sources[k] == text for k, text in quoted.items())
    assert all(f"- {k}: {text}" in m for k, text in quoted.items() for m in (planned.message, review.message))
    assert "- No translations" in build
    assert "NG-1" not in build


def test_confirming_a_read_back_after_approval_never_makes_the_gate_ask(tmp_path, shared, ran):
    rule = put(shared, make())
    old = put(shared, make(title="Notes are plain text", statement="Notes are plain text.", inherited=True))
    store = stored(tmp_path, shared, change())
    assert step(store, tmp_path).outcome is None
    assert decision_actions.read_back(shared, PROJECT, rule.id, rule.revision, confirmed=True, by="owner")[0].saved
    assert decision_actions.read_back(shared, PROJECT, old.id, old.revision, confirmed=True, by="owner")[0].saved
    assert step(store, tmp_path).outcome is None  # confirming an inherited decision is no rule change
    assert ran == [K.BUILD, K.BUILD]


def git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(  # noqa: S603 - git callers build fixture Git clone/remote argv and repository operands; no shell.
        [resolve_git_executable(), *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def pushed(root: Path, message: str) -> None:
    for args in (("add", "-A"), ("commit", "-qm", message), ("push", "-q")):
        git(root, *args)


def test_another_checkouts_replacement_reaches_an_idle_checkouts_next_gated_step(
    tmp_path, shared, shared_repo, ran, held_sections
):
    rule = put(shared, make())
    store = stored(tmp_path, shared, change())
    pushed(shared.root, "a rule")
    peer = tmp_path / "peer"
    git(tmp_path, "clone", "-q", str(shared_repo[1]), str(peer))
    new = replace(DataRepo(peer), rule, "The pages are plain HTML and CSS with no build step.")
    pushed(peer, "replaced in another checkout")

    c = step(store, tmp_path)

    assert (ran, c.outcome, c.questions) == ([K.BUILD], None, [])
    (lines,) = held_sections
    assert step_decisions.entry(new) in lines
    assert not any(rule.id in line for line in lines)


@pytest.mark.parametrize("kind", [K.BUILD, K.PUBLISH, K.MERGE])
def test_a_failed_refresh_records_the_error_and_runs_the_step_with_local_decisions(
    tmp_path, shared, ran, held_sections, kind
):
    rule = put(shared, make())
    git(shared.root, "remote", "set-url", "origin", str(tmp_path / "offline.git"))
    store = stored(tmp_path, shared, change(kind))
    c = step(store, tmp_path)

    assert (ran, c.outcome) == ([kind], None)
    (lines,) = held_sections
    assert step_decisions.entry(rule) in lines
    event = refresh_event(store)
    assert event["step"] == f"{kind}:t1"
    assert event["reason"].startswith("not refreshed from the remote")


def test_a_long_answer_reaches_the_step_whole(shared):
    words = "Notes live in one SQLite table " + "and stay in it, " * 20 + "until the owner moves them."
    rule = put(
        shared,
        make(
            title="Where?",
            statement=decision_wording.short(words),
            rationale=decision_wording.rationale(words, "From Change notes (merged)."),
            origin=Origin.DECIDED,
            actor="owner",
            source=f"Change notes, brief v1 approved {AT.isoformat(timespec='seconds')}",
            read_back=AT.date().isoformat(),
        ),
    )
    cut = read(shared.root / PROJECT / "decisions" / f"{rule.id}.md")

    line = step_decisions.entry(cut)

    assert cut.statement.endswith("\u2026")
    assert line.endswith(f"{cut.statement} (Whole wording: {' '.join(words.split())})")
    assert step_decisions.entry(make(statement="Wait\u2026", rationale="Whole wording: other")).endswith(": Wait\u2026")


def checking(**fields) -> Change:
    env = Environment(check="preview", command="npm run preview", directory=".", ready_url="http://127.0.0.1:{port}/")
    c = change(K.CHECK, checks=[PersonCheck(id="preview", steps=["open the preview"])], env=env, **fields)
    return c.model_copy(update={"step": Step(kind=K.CHECK, task="preview")})


NONE = Preparation(id="none", kind="data-only", seed="true", cleanup="true")


def test_a_due_test_copy_launches_and_a_gone_checks_end_still_runs(tmp_path, shared, ran, monkeypatch):
    store = stored(tmp_path, shared, checking())
    prepare._write(store, "c1", prepare.Prepared(check="preview", option=NONE))  # noqa: SLF001 - not restored yet
    prepare._write(store, "c1", prepare.Prepared(check="old", option=NONE, open=True))  # noqa: SLF001 - its end
    launched: list[str] = []

    def launch(_store, c, _settings, _log):
        launched.append(c.env.check)
        return loop.StepResult(exit=Exit.PENDING, waiting=Waiting.CHECK_START, reason="test copy prepared")

    monkeypatch.setattr(prepare, "launch", launch)

    c = step(store, tmp_path)

    assert (launched, c.questions, c.outcome.waiting) == (["preview"], [], Waiting.CHECK_START)
    assert not prepare.read(store, "c1", "old").open  # the gone check's cleanup still runs
    assert ran == []


def test_the_host_launches_a_check_and_stops_when_it_cannot_read_decisions(tmp_path, shared, monkeypatch):
    c = checking()
    c.names.worktree = str(tmp_path)
    store = stored(tmp_path, shared, c)
    prepare._write(store, "c1", prepare.Prepared(check="preview", option=NONE, ready=True))  # noqa: SLF001
    started: list[str] = []

    def start(e, *_a, **_k):
        started.append(e.command)
        return SimpleNamespace(pid=900, stdin=None)

    monkeypatch.setattr(check, "start", start)
    monkeypatch.setattr(check, "created", lambda _pid: 2.0)
    monkeypatch.setattr(check, "ready", lambda e, _proc, **_kw: e.pids)
    host = SimpleNamespace(
        store=store,
        env_action=lambda _c: "launch",
        clear=lambda _c, _e: {},
        say=print,
        settings_fault=None,
        launching=nullcontext(),
        paused=lambda: False,
        updating=lambda: False,
    )

    c = environment.launch(host, Lock("c1"), store.read("c1"), AT)

    assert (started, c.questions, c.outcome.waiting) == ([c.env.command], [], Waiting.PERSON_CHECK)
    assert c.env.launched_at is not None
    c.env.launched_at = None  # the next environment launch must pass the gate too
    shutil.rmtree(shared.root / PROJECT)
    stopped = environment.launch(host, Lock("c1"), c, AT)
    assert (started, stopped.stop.kind) == ([c.env.command], ErrorKind.STATE)
    assert environment.launch(host, Lock("c1"), stopped, AT) is stopped  # one stop, not one per host pass


@pytest.mark.parametrize("kind", [K.PLAN, K.BUILD], ids=["planner", "builder"])
def test_a_resumed_worker_receives_the_decisions_with_its_answer_and_its_continuation_where_its_role_gets_them(
    tmp_path, shared, change_repo, monkeypatch, kind
):
    listed = kind is K.PLAN  # the planner keeps the list; the builder gets none
    project, global_, own, gone = scoped_rules(shared)
    asked = Question(id="q1", step=kind, text="Which colour?", answer=Answer(at=AT, text="Blue"))
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    monkeypatch.setattr(runner.session_choice, "opening", lambda *_a: (asked, None, False, True))
    monkeypatch.setattr(sdk_adapter, "usage_read", lambda *_a: asyncio.sleep(0, {}))
    sent: list[str] = []

    async def send(message, **_k):
        sent.append(message)

    def kept(_store, _lock, _change, path, config):
        cfg = dataclasses.replace(config(path), effort="")
        seen = SimpleNamespace(type=SimpleNamespace(value="user.message"), data=SimpleNamespace(content=cfg.message))
        session = SimpleNamespace(get_events=lambda: asyncio.sleep(0, [seen]), send=send)
        client = SimpleNamespace(get_session_metadata=lambda _s: asyncio.sleep(0, {}))
        client.resume_session = lambda _s, **_o: asyncio.sleep(0, session)
        sent.append(cfg.message)
        loop_ = SimpleNamespace(call_soon_threadsafe=lambda *_: None)
        asyncio.run(sdk_adapter._open(client, sdk_adapter._Step(cfg, loop_)))  # noqa: SLF001
        raise Started

    monkeypatch.setattr(runner, "_kept", kept)
    store = stored(tmp_path, shared, change(kind))

    with pytest.raises(Started):
        step(store, change_repo)

    resumed, continued = sent
    assert resumed.startswith(step_answers.answer(asked))
    assert continued.startswith(step_input.CONTINUE)  # the answer reached it before an interruption
    for message in sent:
        assert message.count(step_decisions.HEAD) == int(listed)
        for rule in (project, global_, own):
            assert (step_decisions.entry(rule) in message) is listed
        assert gone.id not in message


def refresh_event(store: Store) -> dict:
    (event,) = [e for e in store.events("c1") if e.get("event") == "decisions-refresh-failed"]
    return event


def gate_event(store: Store, kind: StepKind) -> dict:
    (event,) = [e for e in store.events("c1") if e.get("event") == "step" and e.get("kind") == kind]
    return event


def test_an_unreadable_decision_set_stops_with_its_whole_error(tmp_path, shared, ran, monkeypatch, whole_error):
    store = stored(tmp_path, shared, change())

    def unsettled(_shared, _project) -> None:
        raise decision_store.Unsettled(whole_error)

    monkeypatch.setattr(decision_store, "_paired", unsettled)

    c = step(store, tmp_path)

    assert (ran, c.stop.reason) == ([], f"Unsettled: {whole_error}")
    assert gate_event(store, K.BUILD)["reason"] == f"Unsettled: {whole_error}"


def test_publish_runs_and_records_the_whole_error_when_git_cannot_refresh(
    tmp_path, shared, ran, monkeypatch, whole_error
):
    store = stored(tmp_path, shared, change(K.PUBLISH))
    git = DataRepo.git

    def status_fails(repo: DataRepo, *args: str, **kw) -> subprocess.CompletedProcess:
        if args[0] == "status":
            return subprocess.CompletedProcess(["git", *args], 128, "", f"{whole_error}\n")
        return git(repo, *args, **kw)

    monkeypatch.setattr(DataRepo, "git", status_fails)

    c = step(store, tmp_path)

    probe = ["git", "status", "--porcelain", "--untracked-files=no"]
    why = f"CalledProcessError: Command '{probe}' returned non-zero exit status 128.\n{whole_error}"
    said = f"not refreshed: DecisionsUnavailable: Git cannot read the shared data repository {shared.root}: {why}"
    assert (ran, c.outcome) == ([K.PUBLISH], None)
    assert refresh_event(store)["reason"] == said
