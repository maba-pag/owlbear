"""Delivery proves the first build's proposed check before asking the owner to use it."""

import os
import subprocess
from datetime import UTC, datetime

import pytest

from owlbear_delivery_next.change_contracts import check_hint, check_proposal, curation_tools, tool_schema, tools
from owlbear_delivery_next.change_contracts.failures import UNREAD
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, IntentItem
from owlbear_delivery_next.change_contracts.models import Brief, Change, Exit, Names, Part, Question, Step, StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_flow import loop, worktree
from owlbear_delivery_next.commands import runner, setup_checks
from owlbear_delivery_next.github.provider import MergeMethod, Repository, Rules
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.project_host import answers
from owlbear_delivery_next.project_host.host import Host
from owlbear_delivery_next.runtimes import sdk_adapter, step_input
from owlbear_delivery_next.runtimes.results import Gate
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import profile
from owlbear_delivery_next.state_store import spend_ledger
from owlbear_delivery_next.state_store.store import Lock, Store, StoreError
from owlbear_delivery_next.workflow_steps import project_checks

APP, LIB = "packages/app", "packages/lib"
SCRIPT = "printf 'tests passed\\n'\n"
COMMAND = "sh check.sh"


class GitHub:
    def read_repository(self):
        return Repository(
            repository="acme/shop-site",
            url="https://github.com/acme/shop-site",
            default_branch="main",
            methods=(MergeMethod.MERGE,),
            can_push=True,
            delete_branch_on_merge=False,
        )

    def read_rules(self, _repository, _target):
        return Rules(state="known", evidence="rules", allowed_methods=(MergeMethod.MERGE,), strict=False)


class Sessions:
    """Plan two tasks, accept the first build through the real result gate and let the review pass."""

    def __init__(self, scope: str, *, unread: bool = False) -> None:
        self.scope, self.unread, self.told = scope, unread, []

    async def __call__(self, cfg):
        self.told.append(cfg)
        run = Run(cfg.session_id, "result", checks=cfg.checks, termination=Termination(confirmed=True))
        if cfg.submit is tools.PLAN:
            run.payload = tools.PlanResult(
                tasks=[
                    {"title": title, "goal": "AC-1", "scope": [self.scope], "checks": list(cfg.checks)}
                    for title in ("one", "two")
                ]
            )
        elif cfg.submit is tools.SUBMIT:
            committed(cfg.worktree, {"check.sh": SCRIPT})
            report = tools.BuildResult(
                summary="Added the check", checks=[{"command": check_hint.qualified(".", COMMAND), "exit_code": 0}]
            )
            text, ok = submission(cfg, run, report)
            assert ok, text
            if self.unread:
                run.usage, run.usage_unread = ({"error": "RuntimeError"}, UNREAD)
        else:
            run.payload = tools.ReviewResult(verdict="pass")
        return run


def git(repo, *args) -> str:
    return worktree.git(repo, *args).strip()


def committed(repo, files: dict[str, str]) -> None:
    for name, text in files.items():
        file = repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    git(repo, "add", *files)
    git(repo, "commit", "-qm", "Update test project")


@pytest.fixture
def store(tmp_path, change_repo, monkeypatch) -> Store:
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: change_repo)
    return Store(tmp_path / "store")


def made(store: Store, repo, scope: str, slug: str = "c1") -> None:
    names = Names(branch=f"owlbear/{slug}", target="main", worktree=str(repo))
    brief = Brief(version=1, approved_version=1, challenged=1, scope=[scope])
    store.write(Lock(slug), Change(slug=slug, brief=brief, step=Step(kind=StepKind.PLAN), names=names))


def step(store: Store, repo, slug: str = "c1") -> Change:
    c = store.read(slug)
    runner._step(store, Lock(slug), c, c.step, repo)  # noqa: SLF001 - the real runner with a substituted SDK.
    return store.read(slug)


def answer(store: Store, option: str) -> Change:
    q = loop.open_question(store.read("c1"))
    item = answers.answer_item(store, store.read("c1"), answers.AnswerBody(question=q.id, option=option))
    assert isinstance(item, AnswerItem)
    store.put_inbox("c1", item)
    return store.fold(Lock("c1"), "c1", datetime.now(UTC))[0]


def resume(store: Store) -> None:
    store.put_inbox("c1", IntentItem(at=datetime.now(UTC), intent="resume"))
    store.fold(Lock("c1"), "c1", datetime.now(UTC))


def asked(c: Change) -> Question:
    q = loop.open_question(c)
    assert q is not None
    assert project_checks.gates(q.cause)
    assert q.subject == "reserved"
    assert q.unshaped() == []
    return q


def submission(cfg, run, result) -> tuple[str, bool]:
    return Gate(cfg, run, lambda **_e: None, lambda: None).call(cfg.submit, result.model_dump())


def configured(monkeypatch, scope, *, unread=False) -> Sessions:
    fake = Sessions(scope, unread=unread)
    monkeypatch.setattr(runner.sdk_adapter, "run", fake)
    return fake


def test_setup_proves_detected_commands_without_touching_other_confirmations(change_repo, store, monkeypatch):
    committed(
        change_repo,
        {
            f"{APP}/package.json": '{"name":"app","scripts":{"test":"echo app"}}',
            f"{LIB}/package.json": '{"name":"lib","scripts":{"test":"cat verdict.txt"}}',
            f"{LIB}/package-lock.json": '{"name":"lib","lockfileVersion":3,"packages":{"":{"name":"lib"}}}',
            f"{LIB}/verdict.txt": "Tests passed in the committed copy\n",
        },
    )
    (change_repo / LIB / "verdict.txt").write_text("Uncommitted changes\n")
    prof = profile.detect(change_repo, GitHub(), None)
    prof = profile.confirm(prof, f"check:{APP}", "npm test", datetime.now(UTC))
    assert not store.write_profile(prof)
    monkeypatch.setattr(sdk_adapter, "run", lambda _cfg: pytest.fail("there is a detected command"))
    said = []
    assert setup_checks.terminal(store, change_repo, prof, lambda _q: "y", said.append)
    assert said[0] == (
        f"Check command: detected in {LIB}/package.json scripts.test. OwlBear runs it once "
        f"in a clean copy of {worktree.head(change_repo)}."
    )
    assert said[1].startswith(f"  install: `npm ci` in {LIB}: exit 0 after ")
    assert said[2].startswith(f"  check: `npm test` in {LIB}: exit 0 after ")
    assert "Tests passed in the committed copy" in "\n".join(said)
    assert "Uncommitted changes" not in "\n".join(said)
    assert said[-1] == "Check command confirmed and saved."
    saved = store.read_profile()
    assert saved.entries[f"check:{APP}"] == prof.entries[f"check:{APP}"]
    assert {k for k in saved.entries if saved.entries[k] != prof.entries[k]} == {f"check:{LIB}"}
    redetected = profile.detect(change_repo, GitHub(), saved)
    assert profile.is_confirmed(redetected.entries[f"check:{LIB}"])
    assert not setup_checks.uncovered(redetected)


def setup_session(monkeypatch, store, proposal, *, verified="verified", confirmed=True):
    sessions = []

    async def run(cfg):
        sessions.append(cfg)
        assert cfg.judging
        assert not cfg.policy.write
        assert cfg.memory is None
        booked = spend_ledger.where()
        assert (booked.project, booked.clone, booked.job, booked.change) == (
            store.root.name,
            store.root.name,
            "check-proposal",
            "",
        )
        at = cfg.worktree / "repo"
        assert git(at, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
        (at / "session-only").touch()
        result = Run(cfg.session_id, model_check=verified, termination=Termination(confirmed=confirmed))
        text, ok = Gate(cfg, result, lambda **_e: None, lambda: None).call(cfg.submit, proposal)
        assert ok, text
        return result

    monkeypatch.setattr(sdk_adapter, "run", run)
    return sessions


def test_setup_finds_one_root_check_when_a_package_is_missing_one(change_repo, store, monkeypatch):
    committed(
        change_repo,
        {
            f"{APP}/package.json": '{"scripts":{"test":"echo app"}}',
            f"{LIB}/package.json": "{}",
            "test_slugify.py": "import pathlib, unittest\n\nclass Test(unittest.TestCase):\n"
            "    def test_starts_clean(self):\n"
            "        self.assertFalse(pathlib.Path('session-only').exists())\n",
        },
    )
    prof = profile.detect(change_repo, GitHub(), None)
    assert not store.write_profile(prof)
    command, reason = "python3 -m unittest test_slugify", "The root tests use unittest."
    sessions = setup_session(monkeypatch, store, {"check": command, "reason": reason})
    said, answers = [], []
    assert setup_checks.terminal(store, change_repo, prof, lambda q: answers.append(q) or "n", said.append)
    (cfg,) = sessions
    assert cfg.message == (
        f"Find the command that runs this project's existing tests. The repository is in `repo/` "
        f"at commit {worktree.head(change_repo)} (a detached copy; nothing you do there is kept). "
        f"Packages without a confirmed check command: `{APP}`, `{LIB}`. Submit one command for the repository root."
    )
    assert not cfg.worktree.exists()
    assert said[0].startswith(f"Check command: none detected. One agent session (the check finder, {cfg.model}) ")
    assert f"  check: `{command}` in .: exit 0 after " in "\n".join(said)
    assert "Ran 1 test" in "\n".join(said)
    assert answers == ["Use this check command? [y/N] "]
    assert said[-1] == "Not saved."
    assert store.read_profile() == prof


def test_setup_guard_reads_the_committed_script_and_never_runs_a_refused_proposal(change_repo, store, monkeypatch):
    committed(change_repo, {"check.sh": "git -c core.hooksPath=/dev/null status\n"})
    (change_repo / "check.sh").write_text("printf 'an uncommitted safe script\\n'\n")
    setup_session(monkeypatch, store, {"check": "sh check.sh", "reason": "The repository's test script."})
    monkeypatch.setattr(project_checks.check, "measured", lambda *_a: pytest.fail("the refused command ran"))
    result = setup_checks.discover(store, change_repo, Profile())
    assert isinstance(result, str)
    assert result.startswith("The shell guard refused the check finder's proposal:")
    assert "core.hooksPath" in result


def test_setup_keeps_failed_proof_output_and_never_asks_to_save_it(change_repo, store):
    output = "\n".join(f"line {i}" for i in range(30))
    committed(change_repo, {"package.json": '{"scripts":{"test":"cat failures.txt; exit 7"}}', "failures.txt": output})
    prof = profile.detect(change_repo, GitHub(), None)
    assert not store.write_profile(prof)
    said = []
    assert setup_checks.terminal(store, change_repo, prof, pytest.fail, said.append)
    assert "Check command: none confirmed. `npm test` in .: exit 7" in said[-1]
    assert output in said[-1]
    assert store.read_profile() == prof


@pytest.mark.parametrize(
    ("admission", "wording"),
    [
        ({}, "No tests exist."),
        ({"verified": "unknown"}, "model is unknown"),
        ({"confirmed": False}, "not confirmed gone"),
    ],
)
def test_setup_shows_why_the_finder_has_no_admitted_command(change_repo, store, monkeypatch, admission, wording):
    setup_session(monkeypatch, store, {"check": "", "reason": "No tests exist."}, **admission)
    said = []
    assert setup_checks.terminal(store, change_repo, Profile(), pytest.fail, said.append)
    assert wording in said[-1]
    assert "The project's first Change sets one up in its first task" in said[-1]


def test_proposal_refuses_shell_operators_and_a_blank_reason():
    found, errors = tool_schema.parse(check_proposal.CheckProposal, {"check": "pytest && echo done", "reason": " "})
    assert found is None
    assert errors == [
        (
            "check: not one simple command - give one program with its arguments, without shell operators, "
            "so that Delivery can append the tests a task touches"
        ),
        "reason: say why this command, or why there is nothing to run",
    ]


def built(store, repo, monkeypatch, *, unread=False) -> Sessions:
    fake = configured(monkeypatch, "a.txt", unread=unread)
    made(store, repo, "a.txt")
    step(store, repo)
    step(store, repo)
    return fake


def proof_events(store, slug="c1") -> list:
    return [e for e in store.events(slug) if e.get("event") == "project-check-proof"]


@pytest.mark.parametrize("other_package", [False, True])
def test_uncovered_scope_runs_the_plan_and_first_build_without_issued_checks(
    store, change_repo, monkeypatch, other_package
):
    if other_package:
        before = profile.confirm(Profile(), f"check:{LIB}", "false", datetime.now(UTC))
        store.write_profile(before)
    else:
        before = None
    fake = configured(monkeypatch, "a.txt")
    made(store, change_repo, "a.txt")
    planned = step(store, change_repo)
    assert planned.step.kind == StepKind.BUILD
    assert not planned.questions
    assert planned.stop is None
    assert fake.told[0].checks == ()
    assert "No confirmed check command covers this Change yet" in fake.told[0].message
    reviewed = step(store, change_repo)
    assert reviewed.step.kind == StepKind.REVIEW
    (q,) = reviewed.questions
    assert q == asked(reviewed)
    assert [o.id for o in q.options] == ["yes", "no"]
    assert loop.next_step(reviewed, datetime.now(UTC)) is None
    assert fake.told[-1].checks == ()
    assert step_input.SET_UP_CHECK in fake.told[-1].message
    assert q.parts[0] == Part(label="Command", text=COMMAND)
    assert "exit 0 after" in q.parts[1].text
    assert worktree.head(change_repo) in q.parts[1].text
    assert q.parts[2].text == q.details == "tests passed"
    (proof,) = proof_events(store)
    assert (proof["command"], proof["exit_code"]) == (COMMAND, 0)
    assert store.read_profile() == before


@pytest.mark.parametrize(
    ("reported", "error"),
    [
        ([], "checks: this task sets up the project's check command"),
        ([(COMMAND, 1)], "checks: this task sets up the project's check command"),
        ([(COMMAND, 0), ("true", 0)], "checks: this task sets up the project's check command"),
        ([("true && false", 0)], "checks[0].command: not one simple command"),
        ([(check_hint.qualified(APP, COMMAND), 0)], "checks[0].command: not one simple command"),
    ],
)
def test_an_unchecked_build_refuses_invalid_proposals(reported, error):
    payload = tools.BuildResult(
        summary="Set up a check", checks=[{"command": cmd, "exit_code": code} for cmd, code in reported]
    )
    (rejection,) = tools.check_build(payload, tools.Worktree("head", "base"), ())
    assert rejection.startswith(error)


def test_clean_copy_refuses_a_check_that_depends_on_an_untracked_file(change_repo):
    base = worktree.head(change_repo)
    committed(
        change_repo, {"check.sh": "if test -f local-marker; then exit 0; fi\nprintf 'marker missing\\n'\nexit 7\n"}
    )
    with (change_repo / ".git/info/exclude").open("a") as excludes:
        excludes.write("\nlocal-marker\n")
    (change_repo / "local-marker").touch()
    assert git(change_repo, "status", "--porcelain") == ""
    subprocess.run(["/bin/sh", "check.sh"], cwd=change_repo, check=True)
    cfg = sdk_adapter.Session(
        kind=StepKind.BUILD, worktree=change_repo, session_id="clean-copy", message="", resume=False,
        policy=Policy(change_repo, write=True), observe=lambda: worktree.observe(change_repo, "main", base), checks=(),
        check_proof=lambda head, cmd: project_checks.prove(change_repo, head, (".", cmd), lambda _e: None),
    )  # fmt: skip
    payload = tools.BuildResult(summary="Needs a marker", checks=[{"command": COMMAND, "exit_code": 0}])
    run = Run(cfg.session_id, checks=cfg.checks)
    text, ok = submission(cfg, run, payload)
    assert not ok
    assert run.check_proof is None
    assert "checks[0]: Delivery ran it in a clean copy of your commit: exit 7 after" in text
    assert text.endswith("marker missing")
    assert git(change_repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_proof_installs_the_root_enclosing_and_checked_packages_in_their_own_directories(
    change_repo, monkeypatch, tmp_path
):
    npm = tmp_path / "npm"
    npm.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" > installed\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    files = {
        f"{home}{filename}": "{}"
        for home in ("", "packages/", f"{APP}/", f"{LIB}/")
        for filename in ("package.json", "package-lock.json")
    }
    files[f"{APP}/check.sh"] = "cat ../../installed ../installed installed\n"
    committed(change_repo, files)
    proof = project_checks.prove(change_repo, worktree.head(change_repo), (APP, COMMAND), lambda _e: None)
    assert proof.passed
    assert proof.checked.output == "ci\nci\nci"
    assert {run.package for run in proof.installs} == {".", "packages", APP}


def test_a_yes_confirms_the_shown_command_against_the_built_tree_and_starts_review(store, change_repo, monkeypatch):
    committed(
        change_repo,
        {
            "package.json": '{"scripts":{"test":"sh check.sh"}}',
            f"{APP}/package.json": "{}",
            f"{APP}/package-lock.json": "{}",
        },
    )
    before = profile.confirm(Profile(), "install:.", "true", datetime.now(UTC))
    store.write_profile(before)
    fake = built(store, change_repo, monkeypatch)
    q = asked(store.read("c1"))
    assert answers.shown(q, [])["ordinary"] is False
    answer(store, "yes")
    done = step(store, change_repo)
    assert fake.told[-1].submit is tools.CASE_REVIEW
    assert all(t.checks == [check_hint.qualified(".", COMMAND)] for t in done.plan.tasks)
    saved = store.read_profile()
    assert saved.entries["install:."] == before.entries["install:."]
    assert saved.entries[f"install:{APP}"].value == "npm ci"
    confirmed = saved.entries["check:."]
    assert (confirmed.value, profile.is_confirmed(confirmed)) == (q.parts[0].text, True)
    redetected = profile.detect(change_repo, GitHub(), saved)
    assert redetected.entries["check:."] == confirmed
    assert any(e.get("event") == "profile-confirmed" and e.get("key") == "check:." for e in store.events("c1"))
    assert len(proof_events(store)) == 1


@pytest.mark.parametrize("passes", [True, False])
def test_no_pauses_without_saving_and_resume_reproves_the_command_at_head(store, change_repo, monkeypatch, passes):
    fake = built(store, change_repo, monkeypatch)
    paused = answer(store, "no")
    assert paused.intent.paused_at is not None
    assert paused.questions[-1].delivered_at is None
    assert loop.next_step(paused, datetime.now(UTC)) is None
    assert store.read_profile() is None
    if not passes:
        committed(change_repo, {"check.sh": "printf 'new failure\\n'\nexit 8\n"})
    resume(store)
    c = step(store, change_repo)
    first, latest = proof_events(store)
    assert first["command"] == latest["command"] == COMMAND
    assert latest["head"] == worktree.head(change_repo)
    assert len([cfg for cfg in fake.told if cfg.submit is tools.SUBMIT]) == 1
    assert store.read_profile() is None
    if passes:
        q = asked(c)
        assert q.id != paused.questions[-1].id
        assert q.parts[0].text == COMMAND
    else:
        assert c.outcome.exit == Exit.STOP
        assert loop.open_question(c) is None
        assert c.stop.explanation.startswith(project_checks.RETRY_FAILED)
        assert f"`{COMMAND}` at {latest['head']}: exit 8 after" in c.stop.evidence
        assert c.stop.evidence.endswith("new failure")


def test_accepting_a_held_build_runs_the_proof_again_without_a_new_session(store, change_repo, monkeypatch):
    fake = built(store, change_repo, monkeypatch, unread=True)
    assert not project_checks.gates(loop.open_question(store.read("c1")).cause)
    (original,) = proof_events(store)
    answer(store, "accept")
    c = step(store, change_repo)
    first, kept = proof_events(store)
    assert first == original
    assert kept["head"] == original["head"]
    assert asked(c).parts[0].text == COMMAND
    assert c.step.kind == StepKind.REVIEW
    assert len([cfg for cfg in fake.told if cfg.submit is tools.SUBMIT]) == 1


def test_a_confirmed_root_check_covers_a_package_and_withholds_its_unconfirmed_check(store, change_repo, monkeypatch):
    committed(change_repo, {"Makefile": "check:\n\t@pwd\n", f"{APP}/package.json": '{"scripts":{"test":"vitest"}}'})
    before = Profile(entries=profile.package_entries(change_repo))
    store.write_profile(profile.confirm(before, "check:.", "make check", datetime.now(UTC)))
    fake = configured(monkeypatch, APP)
    made(store, change_repo, APP)
    change = step(store, change_repo)
    cfg = fake.told[0]
    assert change.step.kind == StepKind.BUILD
    assert not change.questions
    assert cfg.checks == (check_hint.qualified(".", "make check"),)
    plan = tools.PlanResult(
        tasks=[{"title": "one", "goal": "AC-1", "scope": [APP], "checks": [f"cd {APP} && npm test"]}]
    )
    assert tools.check_plan(plan, tools.Worktree("a", "a"), cfg.checks, [APP], cfg.packages)
    parts = step_input.session(change, store.read_profile(), change_repo, {})
    assert parts.checks == cfg.checks
    assert f"- `{parts.checks[0]}`" in parts.message
    ran = subprocess.run(  # noqa: S603 - the fixture's emitted make command.
        ["/bin/sh", "-c", parts.checks[0]], cwd=change_repo, check=True, capture_output=True, text=True
    )
    assert ran.stdout.strip() == str(change_repo)


def test_a_task_without_checks_gets_its_packages_confirmed_command(store, change_repo, monkeypatch):
    app_path = f"{APP}/a.txt"
    configured(monkeypatch, app_path)
    made(store, change_repo, app_path)
    planned = step(store, change_repo)
    assert not planned.plan.tasks[0].checks
    prof = profile.confirm(Profile(), f"check:{APP}", "true", datetime.now(UTC))
    store.write_profile(prof)
    selected = project_checks.profile_for(store, Lock("c1"), planned, change_repo)
    parts = step_input.session(planned, selected, change_repo, {})
    assert parts.checks == (check_hint.qualified(APP, "true"),)


def test_the_curator_submits_its_measurement_without_proposing_a_project_check(change_repo):
    head = worktree.head(change_repo)
    command = check_hint.qualified(".", "true")
    cfg = sdk_adapter.Session(
        kind=StepKind.BUILD, worktree=change_repo, session_id="curate", message="", resume=False,
        policy=Policy(change_repo, write=True), observe=lambda: tools.Worktree(head, head),
        checks=(command,), submit=curation_tools.TEST_CURATION,
        check_proof=lambda *_a: pytest.fail("The curator does not propose a check"),
    )  # fmt: skip
    report = curation_tools.TestCurationResult(
        summary="No edits", before={"command": command, "commit": head, "tests": 1, "seconds": 1}
    )
    assert submission(cfg, Run(cfg.session_id, checks=cfg.checks), report)[1]


def test_an_unpublished_profile_is_logged_and_review_starts(store, change_repo, monkeypatch):
    fake = built(store, change_repo, monkeypatch)
    write = store.write_profile
    monkeypatch.setattr(store, "write_profile", lambda prof, **kw: write(prof, **kw) or "not published: offline")
    answer(store, "yes")
    step(store, change_repo)
    logged = [e["notice"] for e in store.events("c1") if e.get("event") == "profile-unpublished"]
    assert logged == ["not published: offline"]
    assert fake.told[-1].submit is tools.CASE_REVIEW
    assert profile.is_confirmed(store.read_profile().entries["check:."])


def test_a_failed_save_raises_before_review_and_the_rerun_saves(store, change_repo, monkeypatch):
    fake = built(store, change_repo, monkeypatch)
    answer(store, "yes")

    def broken(_prof, **_kw):
        msg = "state of profile is unreadable"
        raise StoreError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_profile", broken)
        with pytest.raises(StoreError, match="state of profile is unreadable"):
            step(store, change_repo)
        assert fake.told[-1].submit is tools.SUBMIT
        assert store.read_profile() is None
    step(store, change_repo)
    assert fake.told[-1].submit is tools.CASE_REVIEW
    assert profile.is_confirmed(store.read_profile().entries["check:."])


@pytest.mark.parametrize("question", ["absent", "unrelated", "checks"])
def test_only_a_real_checks_question_needs_the_profile_to_settle(store, change_repo, monkeypatch, question):
    made(store, change_repo, "a.txt")
    c = store.read("c1")
    if question == "checks":
        built(store, change_repo, monkeypatch)
        c = store.read("c1")
        asked(c)
    elif question == "unrelated":
        c = loop.apply(
            c,
            loop.StepResult(
                exit=Exit.ASK,
                question=Question(
                    step=StepKind.PLAN,
                    text="Which language?",
                    headline="Which language?",
                    parts=[Part(label="Context", text="greet")],
                ),
            ),
            datetime.now(UTC),
        )
    before = c.model_copy(deep=True)
    malformed = '{"format": 5, "entries":'
    (store.root / "profile.json").write_text(malformed)
    assert c.names.pr is None
    if question == "checks":
        with pytest.raises(StoreError):
            project_checks.settle(store, c, datetime.now(UTC))
    else:
        project_checks.settle(store, c, datetime.now(UTC))
    assert c == before
    assert (store.root / "profile.json").read_text() == malformed


def test_a_waiting_change_uses_another_changes_confirmed_check(store, change_repo, monkeypatch, tmp_path):
    built(store, change_repo, monkeypatch)
    other = asked(store.read("c1"))
    waiting = store.read("c1").model_copy(deep=True, update={"slug": "c2"})
    store.write(Lock("c2"), waiting)
    answer(store, "yes")
    step(store, change_repo)
    host = Host(store, tmp_path, spawn=lambda _slug: None)
    assert host._one("c2", datetime.now(UTC))  # noqa: SLF001 - the host settles the obsolete question on this pass.
    c = store.read("c2")
    q = c.questions[-1]
    assert (q.answer.option, loop.next_step(c, datetime.now(UTC))) == ("settled", c.step)
    late = answers.answer_item(store, c, answers.AnswerBody(question=other.id, option="yes"))
    assert late == (409, f"question {q.id} is not open")
    step(store, change_repo, "c2")
    assert store.read("c2").plan.tasks[1].checks == [check_hint.qualified(".", COMMAND)]
