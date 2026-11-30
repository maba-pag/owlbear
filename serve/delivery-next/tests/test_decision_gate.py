"""The runner's decision gate and step context (TD-419 slice 4): baselines, differences, faults, whole text."""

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
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, read, write
from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.brief_review import BriefRead, Snapshot
from owlbear_delivery_next.change_contracts.curation_records import Share, TestReview
from owlbear_delivery_next.change_contracts.inbox import BriefApproval, IntentItem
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
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy, Verdict
from owlbear_delivery_next.change_flow import loop, worktree
from owlbear_delivery_next.commands import runner
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api, environment
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.runtimes import challenge_input, sdk_adapter, step_answers, step_decisions, step_input
from owlbear_delivery_next.state_store import decision_archive, decision_store, read_backs
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import check, curation, decisions_gate, plan_round, prepare, reconsider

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


def stored(tmp_path: Path, shared: DataRepo | None, c: Change, *, pin: bool = True) -> Store:
    store = Store(tmp_path / "store", shared, PROJECT if shared else "")
    if pin:
        view = decisions_gate.loaded(store)
        c = c.model_copy(update={"decisions_baseline": decisions_gate.pinned(store, c, AT, view)[0]})
    store.write(Lock("c1"), c)
    return store


@pytest.fixture
def ran(monkeypatch) -> list[StepKind]:
    """The steps the runner started past the gate."""
    seen: list[StepKind] = []
    monkeypatch.setattr(runner, "_agent", lambda _s, _l, c, _r: seen.append(c.step.kind))
    monkeypatch.setattr(runner, "_engine", lambda _s, _l, c, _r: seen.append(c.step.kind))
    return seen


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


def test_a_change_gives_every_role_every_decision_in_force(tmp_path, shared, change_repo, monkeypatch):
    earlier = Change(slug="notes", brief=Brief(version=1, approved_version=1, approved_at=AT, title="Notes", decisions=[
        BriefDecision(id=new_id(), question="Where do notes live?", answer="Notes live in one SQLite table.",
                      origin="decided", scope="project"),
    ]))  # fmt: skip
    files, left = decision_archive.archive(shared.root, PROJECT, earlier, "20261021-090000-notes", "merged")
    assert files
    assert not left
    project, global_, own, gone = scoped_rules(shared)
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    seen: list[str] = []

    def kept(_store, _lock, _change, path, config):
        seen.append(config(path).message)
        raise Started

    monkeypatch.setattr(runner, "_kept", kept)
    store = stored(tmp_path, shared, change(scope=()))

    with pytest.raises(Started):
        step(store, change_repo)

    message = seen[0]
    assert message.count(step_decisions.HEAD) == 1
    assert "Notes live in one SQLite table." in message  # the earlier Change's project decision
    for rule in (project, global_, own):
        assert step_decisions.entry(rule) in message
    assert gone.id not in message
    assert "do not apply" not in message


# MERGE takes the same gate as PUBLISH; test_a_failed_refresh_stops_before_publish_and_merge_but_not_before_build
# still runs it
@pytest.mark.parametrize("kind", [K.BUILD, K.PUBLISH])
def test_an_applicable_change_after_approval_is_adopted_before_the_next_step_and_repins(tmp_path, shared, ran, kind):
    rule, global_, own, gone = scoped_rules(shared)
    store = stored(tmp_path, shared, change(kind))
    new = replace(shared, rule, "The pages are plain HTML and CSS with no build step.")

    c = step(store, tmp_path)

    assert (ran, c.outcome, loop.open_question(c)) == ([kind], None, None)
    assert c.questions == []
    lines = adopted(store, kind)
    assert f"no longer in force: {rule.id}" in lines
    assert f"new: {new.id}" in lines
    assert "plain HTML and CSS" in lines
    assert (c.brief.approved_version, c.brief.scope) == (1, ["web"])
    expected = {d.id: d.rule_revision for d in (new, global_, own)}
    assert c.decisions_baseline.revisions == expected
    assert set(c.decisions_baseline.said) == set(expected)
    assert gone.id not in lines
    assert c.decisions_unpinned_at is None
    assert step(store, tmp_path).outcome is None
    assert ran == [kind, kind]
    assert adopted(store, kind) == lines  # the unchanged boundary records no second adoption


def test_pause_keeps_the_baseline_and_resume_adopts_changed_decisions_without_asking(tmp_path, shared, ran):
    rule = put(shared, make())
    store = stored(tmp_path, shared, change())
    pinned = store.read("c1").decisions_baseline
    new = replace(shared, rule, "The pages are plain HTML, served as they are.")
    c, _ = loop.schedule(store.read("c1"), [IntentItem(at=AT, intent="pause")], AT)
    store.write(Lock("c1"), c)

    c = step(store, tmp_path)

    assert c.intent.paused_at is not None
    assert c.decisions_baseline == pinned
    assert loop.next_step(c, AT) is None
    assert ran == []
    c, _ = loop.schedule(c, [IntentItem(at=AT, intent="resume")], AT)
    store.write(Lock("c1"), c)
    c = step(store, tmp_path)
    assert (c.outcome, c.questions, ran) == (None, [], [K.BUILD])
    assert c.decisions_baseline.revisions == {new.id: new.rule_revision}
    assert f"new: {new.id}" in adopted(store, K.BUILD)


def test_an_unreadable_data_repository_stops_the_step(tmp_path, shared, ran):
    store = stored(tmp_path, shared, change())
    shutil.rmtree(shared.root / PROJECT)

    c = step(store, tmp_path)

    assert ran == []
    assert (c.outcome.exit, c.stop.kind) == (Exit.STOP, ErrorKind.STATE)
    assert "has no folder" in c.stop.reason
    assert "owlbear-next setup" in c.stop.action


def test_without_a_data_repository_only_a_change_with_a_baseline_stops(tmp_path, shared, ran):
    old = stored(tmp_path / "old", None, change(), pin=False)
    assert decisions_gate.pinned(old, change(), AT, decisions_gate.loaded(old)) == (None, False)  # none is owed
    assert step(old, tmp_path).outcome is None  # a project without one never recorded rules to compare with
    pinned = stored(tmp_path / "pinned", shared, change())
    moved = Store(pinned.root, None, "")

    c = step(moved, tmp_path)

    assert ran == [K.BUILD]
    assert c.stop.kind == ErrorKind.STATE
    assert "no shared data repository" in c.stop.reason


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
    lines = step_decisions.section(rules)
    assert sum(len(line) + 1 for line in lines if line.startswith("- D-")) > 12_000
    assert all(f"- {r.id} (project, approved): {r.title}: {r.statement}" in lines for r in rules)
    c = change()
    with step_decisions.using(lines):
        build = step_input.build(c, c.plan.tasks[0], tmp_path, [])
        planned = challenge_input.plan_challenge(c, Profile(), tmp_path, {})
        tree = SimpleNamespace(base="a" * 40, head="b" * 40, changed=())
        review = step_input.review(c, None, tmp_path, tree)
    assert all(line in message for line in lines for message in (build, planned, review))


def test_approval_pins_the_baseline_and_an_unreadable_one_adopts_the_recovered_set_in_force(tmp_path, shared, ran):
    rule = put(shared, make())
    c = change(K.SHAPE).model_copy(update={"brief": Brief(version=1, challenged=1, scope=["web"])})
    c.brief_read = BriefRead(
        policy=RoundPolicy(), snapshot=Snapshot(version=1, items={}), verdicts=[Verdict(round=1, version=1)]
    )
    store = Store(tmp_path / "store", shared, PROJECT)

    baseline, owed = decisions_gate.pinned(store, c, AT, decisions_gate.loaded(store))
    folded = loop.fold(c, [BriefApproval(at=AT, version=1, baseline=baseline, unpinned=owed)], AT)
    assert (folded.decisions_baseline.revisions, folded.decisions_unpinned_at) == ({rule.id: rule.rule_revision}, None)
    assert set(folded.decisions_baseline.said) == {rule.id}

    away = tmp_path / "away"
    (shared.root / PROJECT).rename(away)
    baseline, owed = decisions_gate.pinned(store, c, AT, decisions_gate.loaded(store))
    folded = loop.fold(c, [BriefApproval(at=AT, version=1, baseline=baseline, unpinned=owed)], AT)
    assert (folded.decisions_baseline, folded.decisions_unpinned_at) == (None, AT)
    store.write(Lock("c1"), folded.model_copy(update={"step": Step(kind=K.BUILD, task="t1")}))
    away.rename(shared.root / PROJECT)

    c = step(store, tmp_path)

    assert (ran, c.outcome, c.questions) == ([K.BUILD], None, [])
    lines = adopted(store, K.BUILD)
    assert "Decisions in force now (not pinned at approval)" in lines
    assert f'{rule.id} {rule.title}: "{rule.statement}"' in lines
    assert (c.decisions_baseline.revisions, c.decisions_unpinned_at) == ({rule.id: rule.rule_revision}, None)
    assert set(c.decisions_baseline.said) == {rule.id}
    assert step(store, tmp_path).outcome is None
    assert ran == [K.BUILD, K.BUILD]
    assert adopted(store, K.BUILD) == lines


def test_approval_pins_the_complete_baseline_from_one_read(picking, monkeypatch):
    rule = picking.put(make())
    picking.save()
    assert picking.ask(1).status_code == 200
    picking.verdicts.extend([tools.ReviewResult(verdict="pass")] * 4)
    picking.step()
    real, reads = decision_store.load, []

    def load(shared, project):
        reads.append(project)
        view = real(shared, project)
        if len(reads) == 1:  # the rule changes right after approval reads the list
            changed = rule.model_copy(update={"title": "Pages are plain HTML and CSS"})
            write(changed, picking.shared.root / PROJECT, rule.revision)
        return view

    monkeypatch.setattr(decision_store, "load", load)
    assert picking.approve(1).status_code == 200
    assert picking.approved().decisions_baseline.revisions == {rule.id: rule.rule_revision}
    assert reads == [PROJECT]


@pytest.mark.parametrize("which", ["plan", "code"])
def test_plan_and_code_reconsiderations_read_the_complete_list(tmp_path, which):
    rule, other = make(), make(title="Invoices are PDF", topic="billing", statement="Invoices are sent as PDF.")
    task = Task(id="t1", title="Add farewell")
    c = Change(slug="c1", plan=Plan(tasks=[task]))

    with step_decisions.using(step_decisions.section([rule, other])):
        said = plan_round.prompt(c, tmp_path) if which == "plan" else reconsider.prompt(c, task, tmp_path)

    assert said.index(step_decisions.HEAD) < said.index(step_decisions.entry(rule))
    assert said.index(step_decisions.entry(rule)) < said.index(step_decisions.entry(other))


def test_queueing_and_answering_a_read_back_after_approval_never_makes_the_gate_ask(tmp_path, shared, ran):
    rule = put(shared, make())
    old = put(shared, make(title="Notes are plain text", statement="Notes are plain text.", inherited=True))
    store = stored(tmp_path, shared, change())
    held = read_backs.ask(store, PROJECT, rule.id, why="A partner asked for JSON.", kind="uncertain",
                          revision=rule.revision)  # fmt: skip
    assert held[0].saved

    assert step(store, tmp_path).outcome is None
    read_backs.answer(store, PROJECT, rule.id, held[0].revision, confirmed=True, by="owner")
    assert read_backs.answer(store, PROJECT, old.id, old.revision, confirmed=True, by="owner")[0].saved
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


def test_another_checkouts_replacement_reaches_an_idle_checkouts_next_gated_step(tmp_path, shared, shared_repo, ran):
    rule = put(shared, make())
    store = stored(tmp_path, shared, change())
    pushed(shared.root, "a rule")
    peer = tmp_path / "peer"
    git(tmp_path, "clone", "-q", str(shared_repo[1]), str(peer))
    new = replace(DataRepo(peer), rule, "The pages are plain HTML and CSS with no build step.")
    pushed(peer, "replaced in another checkout")

    c = step(store, tmp_path)

    assert (ran, c.outcome, c.questions) == ([K.BUILD], None, [])
    assert c.decisions_baseline.revisions == {new.id: new.rule_revision}
    assert f"new: {new.id}" in adopted(store, K.BUILD)


@pytest.mark.parametrize("kind", [K.PUBLISH, K.MERGE])
def test_a_failed_refresh_stops_publish_and_merge_until_the_owner_clears_it_once_the_refresh_works(
    tmp_path, shared, ran, kind
):
    put(shared, make())
    origin = git(shared.root, "remote", "get-url", "origin").strip()
    git(shared.root, "remote", "set-url", "origin", str(tmp_path / "offline.git"))

    assert step(stored(tmp_path / "build", shared, change()), tmp_path).outcome is None
    store = stored(tmp_path / "last", shared, change(kind))
    c = step(store, tmp_path)

    assert ran == [K.BUILD]
    assert (c.outcome.exit, c.stop.kind, c.stop.action) == (Exit.STOP, ErrorKind.STATE, decisions_gate.STALE)
    assert f"not refreshed before {kind}, which cannot be undone: not refreshed from the remote" in c.stop.reason
    assert c.stop.action.endswith('then press "Done: run the step again" on the Changes page')  # not Resume (#754)

    # #754: the owner's recovery reruns the gate, which stops again while the remote is still unreachable
    page = TestClient(api.create_app(store, "tok", Host(store, tmp_path)), base_url="http://127.0.0.1",
                      headers={"authorization": "Bearer tok"})  # fmt: skip

    def recover() -> Change:
        shown = store.read("c1").stop.model_dump(mode="json", include={"action", "at"})  # the page reads it afresh
        assert page.post("/api/next/changes/c1/recovery", json=shown).status_code == 200
        store.fold(Lock("c1"), "c1", AT)
        return step(store, tmp_path)

    assert (recover().outcome.exit, ran) == (Exit.STOP, [K.BUILD])
    git(shared.root, "remote", "set-url", "origin", origin)
    assert (recover().outcome, ran) == (None, [K.BUILD, kind])


def test_a_long_answer_reaches_the_step_whole(shared):
    words = "Notes live in one SQLite table " + "and stay in it, " * 20 + "until the owner moves them."
    earlier = Change(slug="notes", brief=Brief(version=1, approved_version=1, approved_at=AT, title="Notes", decisions=[
        BriefDecision(id=new_id(), question="Where?", answer=words, origin="decided", scope="project")]))  # fmt: skip
    [path], _ = decision_archive.archive(shared.root, PROJECT, earlier, "20261021-090000-notes", "merged")
    cut = read(path)

    line = step_decisions.entry(cut)

    assert cut.statement.endswith("\u2026")
    assert line.endswith(f"{cut.statement} (Whole wording: {' '.join(words.split())})")
    assert step_decisions.entry(make(statement="Wait\u2026", rationale="Whole wording: other")).endswith(": Wait\u2026")


def checking(**fields) -> Change:
    env = Environment(check="preview", command="npm run preview", directory=".", ready_url="http://127.0.0.1:{port}/")
    c = change(K.CHECK, checks=[PersonCheck(id="preview", steps=["open the preview"])], env=env, **fields)
    return c.model_copy(update={"step": Step(kind=K.CHECK, task="preview")})


NONE = Preparation(id="none", kind="data-only", seed="true", cleanup="true")


def test_a_due_test_copy_adopts_changed_decisions_and_a_gone_checks_end_still_runs(tmp_path, shared, ran, monkeypatch):
    rule = put(shared, make())
    store = stored(tmp_path, shared, checking())
    prepare._write(store, "c1", prepare.Prepared(check="preview", option=NONE))  # noqa: SLF001 - not restored yet
    prepare._write(store, "c1", prepare.Prepared(check="old", option=NONE, open=True))  # noqa: SLF001 - its end
    launched: list[str] = []

    def launch(_store, c, _settings, _log):
        launched.append(c.env.check)
        return loop.StepResult(exit=Exit.PENDING, waiting=Waiting.CHECK_START, reason="test copy prepared")

    monkeypatch.setattr(prepare, "launch", launch)
    new = replace(shared, rule, "The pages are plain HTML, served as they are.")

    c = step(store, tmp_path)

    assert (launched, c.questions, c.outcome.waiting) == (["preview"], [], Waiting.CHECK_START)
    assert c.decisions_baseline.revisions == {new.id: new.rule_revision}
    assert f"new: {new.id}" in adopted(store, K.CHECK)
    assert not prepare.read(store, "c1", "old").open  # the gone check's cleanup still runs
    assert ran == []


def test_the_hosts_launch_adopts_changed_decisions_and_stops_when_the_gate_cannot_read_them(
    tmp_path, shared, monkeypatch
):
    rule = put(shared, make())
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
        unset_said=None,
        launching=nullcontext(),
        paused=lambda: False,
        updating=lambda: False,
    )
    new = replace(shared, rule, "The pages are plain HTML, served as they are.")

    c = environment.launch(host, Lock("c1"), store.read("c1"), AT)

    assert (started, c.questions, c.outcome.waiting) == ([c.env.command], [], Waiting.PERSON_CHECK)
    assert c.decisions_baseline.revisions == {new.id: new.rule_revision}
    assert f"new: {new.id}" in adopted(store, K.CHECK)
    assert c.env.launched_at is not None
    c.env.launched_at = None  # the next environment launch must pass the gate too
    shutil.rmtree(shared.root / PROJECT)
    stopped = environment.launch(host, Lock("c1"), c, AT)
    assert (started, stopped.stop.kind) == ([c.env.command], ErrorKind.STATE)
    assert environment.launch(host, Lock("c1"), stopped, AT) is stopped  # one stop, not one per host pass


def test_a_resumed_worker_receives_the_decisions_with_its_answer_and_its_continuation(
    tmp_path, shared, change_repo, monkeypatch
):
    project, global_, own, gone = scoped_rules(shared)
    asked = Question(id="q1", step=K.BUILD, text="Which colour?", answer=Answer(at=AT, text="Blue"))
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
    store = stored(tmp_path, shared, change())

    with pytest.raises(Started):
        step(store, change_repo)

    resumed, continued = sent
    assert resumed.startswith(step_answers.answer(asked))
    assert continued.startswith(step_input.CONTINUE)  # the answer reached it before an interruption
    for message in sent:
        assert message.count(step_decisions.HEAD) == 1
        for rule in (project, global_, own):
            assert step_decisions.entry(rule) in message
        assert gone.id not in message


def test_a_test_reviewer_receives_the_decisions_in_force(tmp_path, shared, change_repo, monkeypatch):
    rule = put(shared, make())
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    shares = [Share(paths=["web/test_notes.py"], lines=20)]
    review = TestReview(commit=worktree.head(change_repo), packages=["web"], shares=shares)
    store = stored(tmp_path, shared, change(K.TESTS, tests=review))
    seen: list[str] = []

    def judges(_store, _lock, _change, path, made, _settings, **_k):
        seen.extend(cfg.message for _, cfg in made(path))
        raise Started

    monkeypatch.setattr(curation.sessions, "judges", judges)

    with pytest.raises(Started):
        step(store, change_repo)

    assert len(seen) == 1
    assert step_decisions.HEAD in seen[0]
    assert f"{rule.id} (project, approved): {rule.title}: {rule.statement}" in seen[0]


def adopted(store: Store, kind: StepKind) -> str:
    (event,) = [e for e in store.events("c1") if e.get("event") == "decisions-adopted"]
    assert event["step"] == kind
    return "\n".join(event["lines"])


def gate_event(store: Store, kind: StepKind) -> dict:
    (event,) = [e for e in store.events("c1") if e.get("event") == "step" and e.get("kind") == kind]
    return event


def test_an_unreadable_decision_set_stops_with_its_whole_error(tmp_path, shared, ran, monkeypatch, whole_error):
    store = stored(tmp_path, shared, change())

    def unsettled(_shared) -> None:
        raise decision_store.Unsettled(whole_error, decision_store.RECOVER)

    monkeypatch.setattr(decision_store, "_interrupted", unsettled)

    c = step(store, tmp_path)

    assert (ran, c.stop.reason) == ([], f"Unsettled: {whole_error}")
    assert gate_event(store, K.BUILD)["reason"] == f"Unsettled: {whole_error}"


def test_a_refresh_git_cannot_read_stops_an_irreversible_step_with_its_whole_error(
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
    reason = f"the decisions were not refreshed before {K.PUBLISH}, which cannot be undone: {said}"
    assert (ran, c.stop.reason) == ([], reason)
    assert gate_event(store, K.PUBLISH)["reason"] == reason
