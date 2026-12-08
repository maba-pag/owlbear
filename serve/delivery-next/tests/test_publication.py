import hashlib
import json
import os
import subprocess
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import evidence, failures, tool_schema, tools
from owlbear_delivery_next.change_contracts.amendment_records import Amendment
from owlbear_delivery_next.change_contracts.decision_records import DecisionBaseline, Said
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, ConsentItem, IntentItem, Recovery, RestartItem
from owlbear_delivery_next.change_contracts.merge_records import CiBasis
from owlbear_delivery_next.change_contracts.models import (
    Answer,
    Brief,
    Change,
    Criterion,
    Environment,
    ErrorKind,
    Exit,
    Inputs,
    ItemRef,
    MergeConsent,
    Names,
    Option,
    Outcome,
    Part,
    PersonCheck,
    Plan,
    Question,
    QueueClaim,
    Response,
    Review,
    Step,
    StepKind,
    Task,
    Waiting,
)
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_contracts.round_records import LeftOpen, ReviewNote, RoundLoop, RoundPolicy
from owlbear_delivery_next.change_flow import (
    asking,
    budgets,
    delivery_target,
    loop,
    round_flow,
    worktree,
)
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import runner, setup_profile
from owlbear_delivery_next.git import access as git_access
from owlbear_delivery_next.git import remote_git
from owlbear_delivery_next.git.access import Access
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.git.remote_git import RemoteGitWriteUnknown, classify_write_readback, read_remote_ref
from owlbear_delivery_next.github import account, gh_queue, merge_offer
from owlbear_delivery_next.github import provider as provider_contract
from owlbear_delivery_next.github.account import Writer
from owlbear_delivery_next.github.gh import GhProvider
from owlbear_delivery_next.github.provider import (
    Check,
    CiState,
    ConversationItem,
    EnqueueResult,
    EnqueueStatus,
    FailureCode,
    GroupRun,
    MergeMethod,
    MergeRequest,
    MergeResult,
    MergeStatus,
    ProviderError,
    PullRequest,
    QueueEntry,
    QueueEvent,
    QueueState,
    Refusal,
    Repository,
    Rules,
    ThreadComment,
    classify_checks,
    merge_request_body,
)
from owlbear_delivery_next.local_system import processes
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import answers, api
from owlbear_delivery_next.project_host import host as scheduler
from owlbear_delivery_next.runtimes import session_result
from owlbear_delivery_next.runtimes.readiness import Check as SetupCheck
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import ci_consent, config, profile
from owlbear_delivery_next.state_store.store import Lock, SharedError, Store
from owlbear_delivery_next.workflow_steps import (
    check,
    ci_basis,
    cleanup,
    conversation,
    disposable,
    engine,
    follow,
    merge,
    project_ci,
    publish,
    queue,
    review,
)

from .test_question_shape import shaped

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
A, B = "681d75b8f76e8c9a53053a9054812a449926e2aa", "b" * 40  # A: the clone fixture's base commit (fixed dates)
FORBIDDEN = Rules(state="unknown", evidence="HTTP 403: Upgrade to GitHub Pro")
TIMED_OUT = "timed out"


def git(cwd, *args):
    if (cwd / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    done = subprocess.run(  # noqa: S603 - git callers build fixture Git add/checkout/clone/commit argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture(autouse=True)
def git_env(tmp_path, monkeypatch):
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
        monkeypatch.setenv(f"GIT_{who}_DATE", "2026-10-10T12:00:00Z")


@pytest.fixture
def clone(tmp_path):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "a.txt").write_text("a\n")
    git(work, "add", "a.txt")
    git(work, "commit", "-q", "-m", "base")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(work, "switch", "-q", "-c", "owlbear/c1")
    assert git(work, "rev-parse", "HEAD") == A
    return work


def pr(head=B, **fields):
    base = {"repository": "o/r", "number": 7, "node_id": "n", "url": "https://github.com/o/r/pull/7"}
    base |= {"head_branch": "owlbear/c1", "head_sha": head, "base_branch": "main", "draft": False, "state": "open"}
    return PullRequest(**(base | {"merged": False, "mergeable": True, "merge_state": "clean"} | fields))


class FakeGh:
    def __init__(self, current):
        self.pr, self.merges, self.result = current, [], MergeResult(status=MergeStatus.UNKNOWN)
        self.checks = (Check(name="test", status="completed", conclusion="success"),)
        self.after, self.reopened, self.commit_checks, self.review = None, [], (), (None, ())
        self.can_push = False  # what the project's account reads when the detected permission is no

    def read_repository(self):
        return Repository(
            repository="o/r", url="https://github.com/o/r", default_branch="main", methods=(MergeMethod.SQUASH,),
            can_push=self.can_push, delete_branch_on_merge=False,
        )  # fmt: skip

    def observe_commit_checks(self, _repo, _sha):
        return self.commit_checks

    def review_request(self, _repo, _number):
        return self.review

    def mark_ready(self, _pr):
        return None

    def reopen_pull_request(self, _repo, number):
        self.reopened.append(number)
        self.pr = self.pr.model_copy(update={"state": "open"})

    def read_conversation(self, _repo, _number):
        return ()

    def viewer(self):
        return "delivery"

    def read_rules(self, _repo, _branch):
        return FORBIDDEN

    def read_pull_request(self, _repo, _number):
        return self.pr

    def observe_checks(self, _repo, _number, _head):
        return self.checks

    def compare(self, _repo, base, head):
        return f"1 commit(s): owner edit · files: a.txt ({base[:1]}..{head[:1]})"

    def request_merge(self, request):
        self.merges.append(request)
        self.pr = self.after or self.pr
        return self.result

    def job_log(self, _repo, _job, _lines=40):
        return "AssertionError: fails only in CI"


def prof(**extra):
    entries = {
        profile.REPO: ProfileEntry(state="known", value="o/r"),
        profile.METHOD: ProfileEntry(state="known", value="squash"),
        profile.METHODS: ProfileEntry(state="known", value="squash, merge"),
        profile.PUSH: ProfileEntry(state="known", value="yes"),
        profile.DECLARED: ProfileEntry(state="known", value="test"),
        **profile.rule_entries(FORBIDDEN),
    }
    p = Profile(version=1, entries=entries | extra)
    return profile.confirm(p, profile.RULES, "none", NOW)


def set_prefs(monkeypatch, **values):
    """Override owner preferences on the test layer; the profile no longer carries them."""
    base = config.BASE
    monkeypatch.setattr(config, "BASE", base.model_copy(update={"prefs": base.prefs.model_copy(update=values)}))


def ctx(tmp_path, gh, p=None, repo=None):
    local = Writer.rule(account.Origin.LOCAL)  # the step's own Git runs on fakes or a local origin
    return engine.Ctx(Store(tmp_path / "store"), Lock("c1"), repo or tmp_path, p or prof(), gh, NOW, local)


def change(kind=StepKind.MERGE, worktree="", head=A, **fields):
    if kind == StepKind.MERGE and "reviews" not in fields:
        path = Path(worktree)
        tree = (
            publish.worktree.tree(path, head)
            if worktree and path.is_dir() and publish.worktree.known(path, head)
            else f"tree-{head}"
        )
        fields.setdefault("reviews", [Review(commit=head, tree=tree, inputs=Inputs(), verdict="pass", brief=1)])
    plan = Plan(tasks=[Task(id="t1", title="one", scope=["src"], checks=["cd . && npm test"])])
    names = Names(branch="owlbear/c1", target="main", worktree=worktree, pr=7)
    return Change(slug="c1", brief=Brief(version=1), plan=plan, step=Step(kind=kind), names=names, **fields)


class RetiringGh(FakeGh):
    """A real local branch deleted only by exact-head compare-and-delete."""

    def __init__(self, current, remote):
        super().__init__(current)
        self.remote, self.deleted = remote, []
        self.commit_checks = (Check(name="test", status="completed", conclusion="success"),)

    def delete_branch(self, _repository, branch, expected_head):
        ref = f"refs/heads/{branch}"
        current = git(self.remote, "for-each-ref", "--format=%(objectname)", ref)
        if not current:
            return provider_contract.BranchDelete(provider_contract.BranchState.GONE)
        if current != expected_head:
            return provider_contract.BranchDelete(provider_contract.BranchState.MOVED, current)
        git(self.remote, "update-ref", "-d", ref, expected_head)
        self.deleted.append(branch)
        return provider_contract.BranchDelete(provider_contract.BranchState.DELETED)


@pytest.mark.parametrize(
    ("move_again", "mode"), [(None, None), (False, None), (True, None), (False, "abandon"), (True, "abandon")]
)
def test_cleanup_keeps_advanced_remote_work_and_the_owner_can_finish_without_deleting_it(
    clone,
    tmp_path,
    monkeypatch,
    move_again,
    mode,
):
    remote = tmp_path / "origin.git"
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    if move_again is not None:
        git(clone, "commit", "-q", "--allow-empty", "-m", "new unmerged work")
    moved = git(clone, "rev-parse", "HEAD")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    gh = RetiringGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A), remote)
    set_prefs(monkeypatch, delete_remote_branch=True)
    p = prof()
    cx, c = ctx(tmp_path, gh, p, repo=clone), change(StepKind.CLEANUP)
    c.step.mode = mode
    cx.store.write(cx.lock, c)

    c, result = cleanup.run(cx, c)

    if move_again is None:
        assert result.exit == Exit.DONE
        assert git(remote, "for-each-ref", "--format=%(objectname)", "refs/heads/owlbear/c1") == ""
        return
    assert git(remote, "for-each-ref", "--format=%(objectname)", "refs/heads/owlbear/c1") == moved
    assert result.exit == Exit.ASK
    assert gh.deleted == []
    c = loop.apply(c, result, NOW)
    cx.store.write(cx.lock, c)
    gh = RetiringGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A), remote)
    cx = ctx(tmp_path, gh, p, repo=clone)
    c = cx.store.read("c1")
    question = loop.open_question(c)
    assert "keep" in {option.id for option in question.options}
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=question.id, option="keep")], NOW)
    assert c.step.mode == mode
    if move_again:
        git(clone, "commit", "-q", "--allow-empty", "-m", "still newer work")
        moved = git(clone, "rev-parse", "HEAD")
        git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    _, finished = cleanup.run(cx, c)
    assert finished.exit == (Exit.ASK if move_again else Exit.DONE)
    if move_again:
        assert finished.question.cause != question.cause
    assert git(remote, "for-each-ref", "--format=%(objectname)", "refs/heads/owlbear/c1") == moved
    assert gh.deleted == []


def test_a_retirement_pause_holds_cleanup_across_restart_and_remote_disappearance_until_resume(
    clone, tmp_path, monkeypatch
):
    remote = tmp_path / "origin.git"
    git(clone, "commit", "-q", "--allow-empty", "-m", "new unmerged work")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    gh = RetiringGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A), remote)
    set_prefs(monkeypatch, delete_remote_branch=True)
    p = prof()
    cx, c = ctx(tmp_path, gh, p, repo=clone), change(StepKind.CLEANUP)
    cx.store.write(cx.lock, c)
    c, result = cleanup.run(cx, c)
    c = loop.apply(c, result, NOW)
    question = loop.open_question(c)
    shaped(question, "rather than delete what it has not seen", A[:12])
    c, ready = loop.schedule(c, [IntentItem(at=NOW, intent="resume")], NOW)
    assert ready is None  # Resume cannot waive a still-unanswered cleanup question.

    c, ready = loop.schedule(c, [AnswerItem(at=NOW, question=question.id, option="pause")], NOW)

    assert ready is None
    cx.store.write(cx.lock, c)
    fresh = ctx(tmp_path, gh, p, repo=clone)
    c = fresh.store.read("c1")
    git(remote, "update-ref", "-d", "refs/heads/owlbear/c1")
    assert loop.next_step(c, NOW + timedelta(seconds=1)) is None
    c, ready = loop.schedule(c, [IntentItem(at=NOW, intent="resume")], NOW + timedelta(seconds=2))
    assert ready is not None
    _, result = cleanup.run(fresh, c)
    assert result.exit is Exit.DONE


@pytest.mark.parametrize("surface", ["list", "detail"])
def test_a_paused_cleanup_decision_is_hidden_in_the_changes_api_until_resume(tmp_path, surface):
    store = Store(tmp_path)
    c = change(StepKind.CLEANUP)
    q = Question(
        step=StepKind.CLEANUP,
        text="Keep the moved remote branch?",
        headline="Keep the moved remote branch?",
        parts=[Part(label="Branch", text="owlbear/c1")],
        cause="state:cleanup:branch-moved",
        options=[
            Option(id="keep", label="Keep", next="retry"),
            Option(id="pause", label="Pause", next="pause"),
        ],
    )
    c = loop.apply(c, loop.StepResult(exit=Exit.ASK, question=q), NOW)
    store.write(Lock("c1"), c)
    client = TestClient(api.create_app(store, "tok", scheduler.Host(store, tmp_path)), base_url="http://127.0.0.1",
                        headers={"authorization": "Bearer tok"})  # fmt: skip
    path = "/api/next/changes" if surface == "list" else "/api/next/changes/c1"

    def read():
        response = client.get(path)
        assert response.status_code == 200
        return response.json()[0] if surface == "list" else response.json()

    assert read()["question"]
    c, ready = loop.schedule(c, [AnswerItem(at=NOW, question=loop.open_question(c).id, option="pause")], NOW)
    assert ready is None
    store.write(Lock("c1"), c)
    shown = read()
    assert not shown.get("question")
    if surface == "detail":
        assert shown["paused"] is True
    else:
        assert "paused by you" in shown["line"]
    assert c.intent.paused_at is not None
    assert loop.next_step(store.read("c1"), NOW) is None
    resumed = client.post("/api/next/changes/c1/intent", json={"intent": "resume"})
    assert resumed.status_code == 200
    c, _ = store.fold(Lock("c1"), "c1", NOW + timedelta(seconds=1))
    assert c.intent.paused_at is None
    assert loop.next_step(c, NOW + timedelta(seconds=1)) is not None


# Consent voiding on head change


def test_consent_holds_only_for_the_exact_head():
    assert merge_offer.consent(None, A) == "missing"
    assert merge_offer.consent(A, A) == "valid"
    assert merge_offer.consent(A, B) == "void"


@pytest.mark.parametrize("changed", ["consent", "local-head", "foreign-head", "review"])
def test_a_head_change_voids_consent_shows_the_delta_and_asks_again(tmp_path, clone, monkeypatch, changed):
    gh = FakeGh(pr(head="f" * 40 if changed == "foreign-head" else B if changed == "review" else A))
    c = change(worktree=str(clone), head=A)
    if changed == "foreign-head":
        c.reviews = [Review(commit=A, inputs=Inputs(), verdict="pass", tree=worktree.tree(clone, A), brief=1)]
    if changed == "local-head":
        git(clone, "commit", "-q", "--allow-empty", "-m", "integrated locally")
    c.consent = MergeConsent(head=B if changed == "consent" else A, at=NOW)
    set_prefs(monkeypatch, ask_before_merge=True)
    cx = ctx(tmp_path, gh, prof())
    _, result = merge.run(cx, c)
    assert gh.merges == []
    if changed != "consent":
        cause = failures.cause_key(
            ErrorKind.GATE, StepKind.MERGE, "local-head" if changed == "local-head" else "review"
        )
        assert (result.exit, result.back_to, result.cause) == (Exit.BACK, StepKind.PUBLISH, cause)
        return
    offer = cx.events("c1", "merge-offer")[-1]
    assert (result.exit, result.cause) == (Exit.ASK, loop.CONSENT)
    assert result.reason.startswith("Merge pull request #7 into main? It changed since you approved it: 1 commit(s)")
    assert result.question.subject == "reserved"
    assert result.question.options == []  # the Merge panel approves; its parts say what that does
    shaped(result.question, "1 commit(s)", "this approval no longer counts", "reversing it needs a revert")
    assert (offer["head"], offer["void"]) == (A, B)


def test_unknown_declared_checks_keep_exact_digest_answers_and_report_save_failures(tmp_path, clone, whole_error):
    ci_head(clone, "${{ inputs.n }}")
    head = _commit_workflow(
        clone, "release.yml", "on:\n  pull_request_target:\n    types: [labeled]\njobs:\n  release: {name: Release}\n"
    )
    texts = profile.workflow_texts_at(clone, head)
    entries = profile.ci_entries({n: profile.workflow(t) for n, t in texts.items()}, profile.flows_digest(texts))
    legacy_digest = hashlib.sha256(json.dumps(sorted(texts.items())).encode()).hexdigest()[:16]
    legacy = ProfileEntry(state="unknown", value="Release", evidence=f"jobs{profile.DIGEST}{legacy_digest}")
    gh = FakeGh(pr(head=head))
    gh.checks = ()
    p = prof(**entries)
    cx = ctx(tmp_path, gh, profile.confirm(prof(**{profile.DECLARED: legacy}), profile.DECLARED, "Release", NOW))
    cx.store.root.mkdir()
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c.questions.append(
        Question(
            id="q0", step=StepKind.FOLLOW, text="Merge after Release passes?", options=[],
            cause=f"gate:follow:declared-{legacy_digest}", answer=Answer(option="yes", at=NOW),
        )
    )  # fmt: skip
    c, result = follow.run(cx, c)
    assert (result.exit, [o.id for o in result.question.options]) == (Exit.ASK, ["yes", "pause"])
    assert result.question.subject == "reserved"  # which checks gate a merge is his: a yes or no on what was read
    assert "those it could read: none it could read. Merge on that basis?" in result.question.text
    assert "CI check-detection evidence changed" in result.question.text
    shaped(result.question, "none it could read", "CI check-detection evidence changed", "named checks are waived")
    assert result.cause.endswith(f"declared-{profile.digest_of(entries[profile.DECLARED])}")
    assert gh.merges == []
    c = loop.apply(c, result, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == ((), None)
    assert follow.declared(cx, c, gh.pr, StepKind.MERGE) == ((), None)
    assert profile.value(cx.profile, profile.DECLARED) == "Release"  # branch evidence never overwrites the profile
    before = gh.pr
    head, _ = ci_head(clone, "${{ inputs.n }} updated")
    gh.pr = pr(head=head)
    assert follow.declared(cx, c, gh.pr, StepKind.MERGE) == ((), None)
    gh.pr = before
    cx.profile = p  # the unchanged current-policy confirmation path below still saves its answer
    saving = cx.store.write_profile

    def locked(_profile, **_kwargs) -> None:
        busy = SharedError(whole_error)
        busy.add_note("NOTE-MARK")
        raise busy

    cx.store.write_profile = locked
    assert follow.declared(cx, c, gh.pr, StepKind.MERGE) == ((), None)  # the answer holds though unsaved
    assert [e["reason"] for e in cx.store.events(c.slug) if e.get("event") == "profile-not-saved"] == [
        f"SharedError: {whole_error}\nNOTE-MARK"  # #971: its notes too
    ]
    cx.store.write_profile, cx.profile = saving, p
    names, held = follow.declared(cx, c, gh.pr, StepKind.MERGE)
    assert (names, held, profile.value(cx.profile, profile.DECLARED)) == ((), None, "none")
    assert profile.known(cx.store.read_profile(), profile.DECLARED)


def _c1_missing(c, tool, causes):
    c.step = Step(kind=StepKind.CHECK, task="visual")
    payload = tools.MissingTool(tool=tool, need="capture Metrics", error="No preview command found")
    run = Run("c1-preparer", ending="missing-tool", payload=payload, termination=processes.Termination(confirmed=True))
    c = loop.apply(c, session_result.to_result(run, StepKind.CHECK, NOW), NOW)
    assert c.outcome.exit == Exit.STOP
    assert loop.open_question(c) is None
    assert payload.tool in c.stop.reason
    assert payload.error in c.stop.reason
    causes.append(c.outcome.cause)
    return c


def test_c1s_seven_observations_keep_the_inventory_allowance_and_stop_for_missing_tools(tmp_path, clone):
    ci_head(clone, "CI 0")
    head = _commit_workflow(clone, "dynamic.yml", "on: pull_request\njobs:\n  t: {name: '${{ inputs.n }}'}\n")
    texts = profile.workflow_texts_at(clone, head)
    entries = profile.ci_entries({n: profile.workflow(t) for n, t in texts.items()}, profile.flows_digest(texts))
    cx = ctx(tmp_path, FakeGh(pr(head=head)), prof(**entries))
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c.brief.approved_version = 1
    counts, digests, tool_causes = [], [], []
    reports = iter(
        (
            "launch recipe for Metrics on a port",
            "OwlBear launch recipe accepting port for Metrics",
            "launch recipe for serve/delivery-next Metrics preview",
        )
    )
    # c1's seven observations, with real inventory changes now that digest-only churn retains consent (#1342).
    for event in ("ci", "ci", "ci", "tool", "ci", "tool", "tool"):
        c.outcome, c.stop = None, None  # the next incident observation, not an automatic recovery
        if event == "ci":
            c.step = Step(kind=StepKind.FOLLOW)
            if digests:
                head, _ = ci_head(clone, f"CI {len(digests)}")
                cx.gh.pr = pr(head=head)
            _, result = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
            digests.append(result.cause.removeprefix(asking.DECLARED))
            c = loop.apply(c, result, NOW)
            if len(digests) <= 2:
                q = loop.open_question(c)
                assert q is not None
                if len(digests) == 2:
                    assert c.questions[0].id in q.text
                    assert "Yes: merge once those pass" in q.text
                    assert all(digest in q.text for digest in digests)
                    assert "Detected checks changed from CI 0 to CI 1" in q.text
                c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=q.id, option="yes")], NOW)
                assert follow.declared(cx, c, cx.gh.pr, StepKind.MERGE) == ((f"CI {len(digests) - 1}",), None)
            else:
                assert c.outcome.exit == Exit.STOP
                assert loop.open_question(c) is None
                assert "twice already" in c.stop.reason
        else:
            c = _c1_missing(c, next(reports), tool_causes)
        c = Change.model_validate_json(c.model_dump_json())
        counts.append(len(c.questions))
    assert counts == [1, 2, 2, 2, 2, 2, 2]
    assert len(set(digests)) == 4
    assert len(set(tool_causes)) == 1


def test_c2s_q4_yes_covers_q5s_workflow_churn_without_reducing_merge_checks(tmp_path, clone):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    rules = Rules(state="known", evidence="rules", required_checks=("CI",))
    gh = FakeGh(pr(head=head))
    gh.read_rules = lambda _r, _b: rules
    cx = ctx(tmp_path, gh, prof(**(entries | profile.rule_entries(rules))))
    assert not cx.profile.entries[profile.REQUIRED].observed
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c.brief.approved_version = 1
    _, result = follow.run(cx, c)
    c = loop.apply(c, result, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    c.questions[-1].id = "q4"
    cx.now = NOW + timedelta(seconds=1)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == ((), None)
    assert c.questions[-1].ci_basis == CiBasis(declared=(), required=("CI",))
    cx.store.write(cx.lock, c)

    head, _ = ci_head(clone, "${{ inputs.n }} updated")
    gh.pr = pr(head=head)
    c = cx.store.read("c1")
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == ((), None)
    assert follow.declared(cx, c, gh.pr, StepKind.MERGE) == ((), None)
    assert len(c.questions) == 1
    c.step = Step(kind=StepKind.MERGE)
    c.reviews = [Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1)]
    for checks, expected in (
        ((Check(name="started suite", status="completed", conclusion="success"),), Exit.PENDING),
        (
            (
                Check(name="CI", status="completed", conclusion="success"),
                Check(name="another suite", status="in_progress"),
            ),
            Exit.PENDING,
        ),
        (
            (
                Check(name="CI", status="completed", conclusion="success"),
                Check(name="another suite", status="completed", conclusion="failure"),
            ),
            Exit.BACK,
        ),
    ):
        gh.checks = checks
        c, held = merge.run(cx, c)
        assert (held.exit, gh.merges) == (expected, [])
    gh.checks = (*gh.checks[:-1], Check(name="another suite", status="completed", conclusion="success"))
    merged(gh)
    c, held = merge.run(cx, c)
    assert held.exit == Exit.DONE
    assert [request.expected_head_sha for request in gh.merges] == [head]
    gh.pr = pr(head=head)

    refreshed = cx.profile.model_copy(
        update={"entries": cx.profile.entries | {profile.REQUIRED: ProfileEntry(state="known", value="CI, scan")}}
    )
    rules = rules.model_copy(update={"required_checks": ("CI", "scan")})
    cx.profile = refreshed
    _, result = follow.declared(cx, c, gh.pr, StepKind.MERGE)
    assert result.exit == Exit.ASK
    assert "Required checks were CI; now CI, scan." in result.question.text
    cx.profile = profile.confirm(refreshed, profile.REQUIRED, "CI, scan", NOW + timedelta(seconds=1))
    _, legacy = follow.declared(cx, c, gh.pr, StepKind.MERGE)
    assert "Required checks were CI; now CI, scan." in legacy.question.text
    rules = rules.model_copy(update={"required_checks": ("CI",)})
    cx.profile = cx.store.read_profile()
    head, _ = ci_head(clone, "lint")
    gh.pr = pr(head=head)
    _, named = follow.declared(cx, c, gh.pr, StepKind.MERGE)
    assert named.exit == Exit.ASK  # complete detection must not bypass the changed basis.
    assert "Detected checks changed from none to lint." in named.question.text


def test_empty_inventory_consent_keeps_the_current_profiles_confirmed_named_checks(tmp_path, clone):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    gh = FakeGh(pr(head=head))
    rules = Rules(state="known", evidence="rules", required_checks=("CI",))
    gh.read_rules = lambda _r, _b: rules
    cx = ctx(tmp_path, gh, prof(**(entries | profile.rule_entries(rules))))
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    _, proposal = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, proposal, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    cx.profile.entries[profile.DEFAULT] = ProfileEntry(state="known", value="main")
    cx.profile = profile.confirm(cx.profile, profile.DECLARED, "lint", NOW + timedelta(seconds=1))
    head, _ = ci_head(clone, "${{ inputs.n }} revised")
    gh.pr = pr(head=head)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == (("lint",), None)
    c, head = _global_named_then_detected(cx, clone, head)
    c.step = Step(kind=StepKind.MERGE)
    c.reviews = [Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1)]
    gh.checks = (Check(name="CI", status="completed", conclusion="success"),)
    c, held = merge.run(cx, c)
    assert (held.exit, gh.merges) == (Exit.PENDING, [])  # a confirmed but never-started lint check still gates.
    head, _ = ci_head(clone, "suite")
    gh.pr, gh.can_push = pr(head=head), True
    cx.profile = profile.confirm(cx.profile, profile.DECLARED, "lint", NOW + timedelta(seconds=10))
    cx.profile = profile.detect(clone, gh, cx.profile)
    fresh = change(StepKind.MERGE, worktree=str(clone), head=head)
    fresh.names.target = "release"
    gh.pr = gh.pr.model_copy(update={"base_branch": "release"})
    git(clone, "branch", "release", "origin/main")
    git(clone, "push", "-q", "origin", "release")
    assert not fresh.questions
    assert follow.declared(cx, fresh, gh.pr, StepKind.MERGE) == (("lint", "suite"), None)
    gh.checks = tuple(Check(name=n, status="completed", conclusion="success") for n in ("CI", "suite"))
    _, held = merge.run(cx, fresh)
    assert held.exit == Exit.PENDING
    assert gh.merges == []
    _partial_named_after(cx, clone)


def _partial_named_after(cx, clone):
    gh = cx.gh
    head = _commit_workflow(clone, "unresolved.yml", "on: pull_request\njobs:\n  t: {uses: './shared.yml'}\n")
    gh.pr = gh.pr.model_copy(update={"head_sha": head})
    fresh = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    fresh.names.target = "release"
    _, proposal = follow.declared(cx, fresh, gh.pr, StepKind.FOLLOW)
    fresh = loop.apply(fresh, proposal, NOW)
    fresh, _ = loop.schedule(fresh, [AnswerItem(at=NOW, question=fresh.outcome.question, option="yes")], NOW)
    assert follow.declared(cx, fresh, gh.pr, StepKind.FOLLOW) == (("lint", "suite"), None)
    _persisted_partial_returns_empty(cx, clone)


def _persisted_partial_returns_empty(cx, clone):
    gh = cx.gh
    before = cx.store.read_profile()
    cx.profile = profile.detect(clone, gh, before)
    cx.store.write_profile(cx.profile, previous=before)
    consent = cx.profile.entries[profile.DECLARED].ci_consent
    assert consent.basis == CiBasis(declared=(), required=("CI",))
    gh.pr = gh.pr.model_copy(update={"base_branch": consent.target})
    c = change(StepKind.FOLLOW, worktree=str(clone), head=gh.pr.head_sha)
    cx.lock = Lock(c.slug)
    c.names.target = consent.target
    cx.now = NOW + timedelta(seconds=20)
    _, proposal = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, proposal, cx.now)
    c, _ = loop.schedule(c, [AnswerItem(at=cx.now, question=c.outcome.question, option="yes")], cx.now)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == (("lint", "suite"), None)
    saved = cx.store.read_profile().entries[profile.DECLARED]
    assert saved.ci_checks == ("suite",)
    assert saved.ci_named == ("lint",)
    assert saved.ci_consent == consent
    head, _ = ci_head(clone, "${{ inputs.n }} returned to empty")
    gh.pr = gh.pr.model_copy(update={"head_sha": head})
    _, changed = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    assert changed.exit == Exit.ASK
    assert "Detected checks changed from suite to none." in changed.question.text
    redetected = profile.detect(clone, gh, cx.profile)
    assert profile.names(redetected, profile.DECLARED) == ("lint",)
    assert redetected.entries[profile.DECLARED].ci_consent == consent
    cx.now += timedelta(seconds=1)
    c = loop.apply(c, changed, cx.now)
    c, _ = loop.schedule(c, [AnswerItem(at=cx.now, question=c.outcome.question, option="yes")], cx.now)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == (("lint",), None)
    assert len(c.questions) == 2
    assert [q.ci_basis.declared for q in c.questions] == [("suite",), ()]
    assert cx.store.read_profile().entries[profile.DECLARED].ci_named == ("lint",)
    c.step = Step(kind=StepKind.MERGE)
    c.reviews = [Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1)]
    gh.checks = tuple(Check(name=n, status="completed", conclusion="success") for n in ("CI", "lint", "matrix run"))
    merged(gh)
    _, result = merge.run(cx, c)
    assert result.exit == Exit.DONE
    assert [request.expected_head_sha for request in gh.merges] == [head]


def _global_named_then_detected(cx, clone, head):
    cx.store.write_profile(cx.profile, previous=cx.store.read_profile())
    c = change(StepKind.FOLLOW, worktree=str(clone)).model_copy(update={"slug": "fresh"})
    c.brief.approved_version = 1
    c.names.branch, cx.lock = "owlbear/fresh", Lock("fresh")
    cx.gh.pr = pr(head=head, head_branch=c.names.branch)
    _, proposed = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, proposed, NOW + timedelta(seconds=2))
    c, _ = loop.schedule(
        c,
        [AnswerItem(at=NOW + timedelta(seconds=2), question=c.outcome.question, option="yes")],
        NOW + timedelta(seconds=2),
    )
    assert follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW) == (("lint",), None)
    head, _ = ci_head(clone, "new suite")
    cx.gh.pr = pr(head=head, head_branch=c.names.branch)
    _, proposed = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, proposed, NOW + timedelta(seconds=3))
    c, _ = loop.schedule(
        c,
        [AnswerItem(at=NOW + timedelta(seconds=3), question=c.outcome.question, option="yes")],
        NOW + timedelta(seconds=3),
    )
    assert follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW) == (("lint", "new suite"), None)
    return c, head


def test_a_persisted_duplicate_inventory_hold_settles_before_normal_host_scheduling(tmp_path, clone, capsys):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    rules = Rules(state="known", evidence="rules", required_checks=("CI",))
    cx = ctx(
        tmp_path,
        FakeGh(pr(head=head)),
        prof(**(entries | profile.rule_entries(rules))),
    )
    cx.gh.read_rules = lambda _r, _b: rules
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c.brief.approved_version = 1
    _, first = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, first, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    head, _ = ci_head(clone, "${{ inputs.n }} updated")
    cx.gh.pr = pr(head=head)
    duplicate = first.model_copy(deep=True)
    duplicate.cause = duplicate.question.cause = (
        f"{asking.DECLARED}{profile.flows_digest(profile.workflow_texts_at(clone, head))}"
    )
    c = loop.apply(c, duplicate, NOW)
    pending = loop.open_question(c).id
    cx.store.write_profile(cx.profile)
    cx.store.write(cx.lock, c)
    head, _ = ci_head(clone, "lint")
    host = scheduler.Host(
        cx.store, clone, spawn=lambda _slug: scheduler.RunnerRecord(pid=424242, created=1.0, started_at=NOW)
    )
    missing = c.model_copy(deep=True)
    missing.names.worktree = str(tmp_path / "removed-worktree")
    cx.store.write(cx.lock, missing)
    assert host.tick(NOW) == []
    assert f"cannot read CI workflows at {missing.names.worktree}: FileNotFoundError" in capsys.readouterr().out
    client = TestClient(
        api.create_app(cx.store, "t", host), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert "FileNotFoundError" in client.get("/api/next/changes/c1").json()["diagnostics"][0]["reason"]
    cx.store.write(cx.lock, c)
    assert host.tick(NOW) == []  # the now-named inventory cannot settle an empty-inventory proposal.
    assert loop.open_question(cx.store.read("c1")).id == pending
    ci_head(clone, "${{ inputs.n }} restored")
    assert host.tick(NOW) == ["c1"]
    settled = cx.store.read("c1")
    assert loop.next_step(settled, NOW).kind == StepKind.FOLLOW
    old = next(q for q in settled.questions if q.id == pending)
    assert old.answer is None
    assert old.effect_observed_at == NOW
    assert len(settled.questions) == 2  # spent allowance and unanswered history survive.
    rules = rules.model_copy(update={"required_checks": ("CI", "scan")})
    _, changed = follow.declared(cx, settled, cx.gh.pr, StepKind.FOLLOW)
    assert changed.exit == Exit.ASK
    assert "Required checks were CI; now CI, scan." in changed.question.text
    settled.step = Step(kind=StepKind.BUILD, task="t1")
    refused = answers.answer_item(cx.store, settled, answers.AnswerBody(question=pending, option="yes"))
    assert refused == (409, f"question {pending} is not open")
    delayed, dropped = AnswerItem(at=NOW, question=pending, option="yes"), []
    folded, _ = loop.schedule(settled, [delayed], NOW, dropped=dropped)
    assert folded.step == settled.step
    assert next(q for q in folded.questions if q.id == pending).answer is None
    assert dropped == [(delayed, f"question {pending} is no longer open")]


def test_named_approval_cannot_bypass_a_new_fully_detected_inventory(tmp_path, clone):
    ci_head(clone, "CI")
    head = _commit_workflow(clone, "dynamic.yml", "on: pull_request\njobs:\n  t: {name: '${{ inputs.n }}'}\n")
    texts = profile.workflow_texts_at(clone, head)
    entries = profile.ci_entries({n: profile.workflow(t) for n, t in texts.items()}, profile.flows_digest(texts))
    rules = Rules(state="known", evidence="rules", required_checks=("CI",))
    cx = ctx(tmp_path, FakeGh(pr(head=head)), prof(**(entries | profile.rule_entries(rules))))
    cx.profile = profile.confirm(cx.profile, profile.REQUIRED, "CI", NOW)
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    _, proposal = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, proposal, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    assert c.questions[-1].ci_basis == CiBasis(declared=("CI",), required=("CI",))
    assert follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW) == (("CI",), None)
    head = _commit_workflow(clone, "dynamic.yml", "on: pull_request\njobs:\n  t: {name: lint}\n")
    cx.gh.pr = pr(head=head)
    _, proposal = follow.declared(cx, c, cx.gh.pr, StepKind.MERGE)
    assert proposal.exit == Exit.ASK
    assert "Detected checks changed from CI to CI, lint." in proposal.question.text


def _commit_workflow(clone, name, text):
    (clone / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (clone / ".github" / "workflows" / name).write_text(text)
    git(clone, "add", ".github")
    git(clone, "commit", "-q", "-m", f"add {name}")
    return git(clone, "rev-parse", "HEAD")


def ci_head(clone, *names):
    """Commit a pull-request workflow whose jobs report *names*; return the head and the profile's CI entries there."""
    jobs = "".join(f'  j{i}: {{name: "{n}", runs-on: x}}\n' for i, n in enumerate(names))
    head = _commit_workflow(clone, "ci.yml", f"on: pull_request\njobs:\n{jobs}")
    texts = profile.workflow_texts_at(clone, head)
    return head, profile.ci_entries({n: profile.workflow(t) for n, t in texts.items()}, profile.flows_digest(texts))


def test_a_none_confirmation_does_not_survive_a_workflow_the_change_adds(tmp_path, clone):
    texts = profile.workflow_texts_at(clone, A)
    detected = profile.ci_entries({}, profile.flows_digest(texts))[profile.DECLARED]
    p = prof(**{profile.DECLARED: detected.model_copy(update={"state": "unknown"})})
    cx = ctx(tmp_path, FakeGh(pr(head=A)), profile.confirm(p, profile.DECLARED, "none", NOW))
    cx.store.root.mkdir()
    assert follow.declared(cx, change(worktree=str(clone)), cx.gh.pr, StepKind.FOLLOW) == ((), None)
    matrix = "on: pull_request\njobs:\n  t:\n    strategy: {matrix: {os: [a, b]}}\n"
    head = _commit_workflow(clone, "matrix.yml", matrix)
    gh = FakeGh(pr(head=head))
    gh.checks = (Check(name="t (a)", status="completed", conclusion="failure"),)
    cx.gh = gh
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c, result = follow.run(cx, c)
    assert (result.exit, "CI check-detection evidence changed" in result.reason) == (Exit.ASK, True)
    assert follow.run(cx, c)[1].cause == result.cause  # asked once per digest
    c = loop.apply(c, result, NOW)
    answer = AnswerItem(at=NOW, question=c.outcome.question, text="t (a), t (b)")  # as saved before #1168: still read
    c, _ = loop.schedule(c, [answer], NOW)
    _, result = follow.run(cx, c)
    assert (result.exit, result.back_to, result.fix_task.title) == (
        Exit.BACK,
        StepKind.BUILD,
        "Fix the failing CI check t (a)",
    )
    assert profile.value(cx.profile, profile.DECLARED) == "none"  # the Change's answer does not rewrite the profile


def test_the_merge_carries_the_consented_head_as_its_sha_guard(tmp_path, clone):
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    assert git(tmp_path / "origin.git", "rev-parse", "refs/heads/owlbear/c1") == A
    gh = FakeGh(pr(head=A))
    gh.result = MergeResult(status=MergeStatus.MERGED, sha=B)
    gh.after = pr(head=A, state="closed", merged=True, merge_commit_sha=B)
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert (result.exit, gh.merges[0].expected_head_sha) == (Exit.DONE, A)
    assert merge_request_body(gh.merges[0]) == b'{"merge_method":"squash","sha":"' + A.encode() + b'"}'


# Pull-request conversation items (TD-15, TD-16)


class ChatGh(FakeGh):
    def __init__(self, current, *items):
        super().__init__(current)
        self.items, self.posts, self.resolved, self.before_post, self.ack = list(items), [], [], None, True

    def read_conversation(self, _repo, _number):
        return tuple(self.items)

    def post_reply(self, _repo, _number, item, body):
        if self.before_post:
            self.before_post()
        rid = f"reply{len(self.posts) + 1}"
        self.posts.append((item.id, body))
        if item.kind == "thread":
            self.add(item.id, (rid, "delivery", body))
        else:
            quoted = f"> {item.url}\n\n{body}"
            self.items.append(comment(rid, quoted, "delivery"))
        return rid

    def resolve_thread(self, thread_id):
        self.resolved.append(thread_id)
        if self.ack:
            self.items = [i.model_copy(update={"resolved": True}) if i.id == thread_id else i for i in self.items]
        return self.ack

    def add(self, tid, *new):
        old = next(i for i in self.items if i.id == tid)
        notes = [(x.id, x.author, x.body) for x in old.comments]
        self.items[self.items.index(old)] = thread(tid, *notes, *new, resolved=old.resolved, outdated=old.outdated)


def comment(cid, body, author="o", kind="comment", *, bot=False):
    url = f"https://github.com/o/r/pull/7#{cid}"
    return ConversationItem(id=cid, kind=kind, author=author, body=body, url=url, bot=bot)


def thread(tid, *comments, resolved=False, outdated=False):
    notes = tuple(ThreadComment(id=i, author=a, body=b) for i, a, b in comments)
    return ConversationItem(
        id=tid,
        kind="thread",
        author=notes[0].author,
        body="\n".join(f"{n.author}: {n.body}" for n in notes),
        url=f"https://github.com/o/r/pull/7#{tid}",
        path="src/a.py",
        resolved=resolved,
        outdated=outdated,
        comments=notes,
    )


def handled(c, result, how, text, commit=None):
    """Apply the back-to-build result and mark its task done with the Builder's accepted response."""
    c = loop.apply(c, result, NOW)
    task = next(t for t in c.plan.tasks if t.id == result.fix_task.id)
    task.done, task.response = True, Response(how=how, text=text, commit=commit)
    return c


def repair_response(c, root, clone, fix):
    review_, _ = tool_schema.parse(
        tools.ReviewResult,
        {"verdict": "fix", "findings": [{"place": "a", "problem": "p", "fix": "f"}], "covered_paths": ["a.txt"]},
    )
    c.step = Step(kind=StepKind.REVIEW, task=root.id)
    run = Run("s", "result", review_, head=worktree.head(clone))
    repair = review.recorded(c, root, run, clone, loop.StepResult(exit=Exit.RETRY, reason="cut")).fix_task
    assert repair.item == root.item
    repair.done, repair.response = True, Response(how="fixed", text="Repaired.", commit=fix)
    c.plan.tasks.append(repair)


def test_a_bot_comment_handled_as_no_action_posts_nothing_and_records_the_reason(tmp_path):
    gh = ChatGh(pr(head=A), comment("b1", "Coverage: 91%", "github-actions", bot=True))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    assert result.fix_task.item.bot
    c = handled(c, result, "no-action", "automated coverage notice")
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, gh.posts) == (None, [])
    assert [(h.how, h.text, h.reply_id) for h in c.handled] == [("no-action", "automated coverage notice", None)]
    store = Store(tmp_path / "api")
    store.write(Lock("c1"), c)
    app = api.create_app(store, "t", Host())
    client = TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer t"})
    shown = client.get("/api/next/changes/c1").json()["handled"]
    assert [(h["item"], h["how"], h["text"]) for h in shown] == [("b1", "no-action", "automated coverage notice")]


def test_a_fixed_thread_is_published_before_its_reply_names_the_pr_head_then_resolved(tmp_path, clone):
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    base = git(clone, "rev-parse", "HEAD")
    (clone / "a.txt").write_text("fixed\n")
    git(clone, "commit", "-qam", "fix")
    fix = git(clone, "rev-parse", "HEAD")
    gh = ChatGh(pr(head=base), thread("t1", ("h1", "o", "off by one")))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(worktree=str(clone)), gh.pr, StepKind.FOLLOW)
    tid = result.fix_task.id
    c = handled(c, result, "fixed", "Now counts from zero.", fix)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result.exit, result.back_to, gh.posts, c.handled) == (Exit.BACK, StepKind.PUBLISH, [], [])
    (clone / "b.txt").write_text("later\n")
    git(clone, "add", "b.txt")
    git(clone, "commit", "-qm", "later")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    head = git(clone, "rev-parse", "HEAD")
    gh.pr = pr(head=head)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert gh.posts == [("t1", f"Now counts from zero.\n\nFixed in {head[:7]}.\n\n<!-- delivery:c1:t1:{tid} -->")]
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, gh.resolved) == (None, ["t1"])
    assert [(h.item, h.how, h.resolved) for h in c.handled] == [("t1", "fixed", True)]
    gh.items.append(comment("c1", "why?"))
    c, opened = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    c = handled(c, opened, "answered", "First answer.")
    root = next(task for task in c.plan.tasks if task.id == opened.fix_task.id)
    repair_response(c, root, clone, fix)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert gh.posts[-1] == ("c1", f"Repaired.\n\nFixed in {head[:7]}.\n\n<!-- delivery:c1:c1:{root.id} -->")
    assert [(entry.how, entry.text) for entry in c.handled if entry.item == "c1"] == [("fixed", "Repaired.")]

    gh.items.append(comment("c2", "why not a dict?"))
    c.step = Step(kind=StepKind.MERGE)
    c.reviews.append(Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1))
    c = loop.fold(c, [ConsentItem(at=NOW, head=head)], NOW)
    gh.result = MergeResult(status=MergeStatus.MERGED, sha=B)
    gh.after = pr(head=head, state="closed", merged=True, merge_commit_sha=B)
    c, opened = merge.run(cx, c)
    assert opened.exit == Exit.BACK
    assert opened.fix_task.item.kind == "comment"
    c = handled(c, opened, "answered", "A list keeps the order.")
    c.step = Step(kind=StepKind.MERGE)
    c = loop.fold(c, [ConsentItem(at=NOW, head=head)], NOW)
    c, result = merge.run(cx, c)
    assert result.exit == Exit.DONE, result.reason
    assert gh.posts[-1] == ("c2", f"A list keeps the order.\n\n<!-- delivery:c1:c2:{opened.fix_task.id} -->")
    assert follow.conversation(cx, c, gh.pr, StepKind.MERGE)[1] is None
    assert [entry["item"] for entry in cx.events("c1", "reply")] == ["t1", "c1", "c2"]
    assert len(gh.posts) == 3


def test_a_reply_whose_acknowledgement_was_lost_is_not_posted_again(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    c = handled(c, result, "answered", "Answered.")
    gh.items.append(comment("x1", f"> url\n\nAnswered.\n\n<!-- delivery:c1:c1:{result.fix_task.id} -->", "delivery"))
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, gh.posts) == (None, [])
    assert [h.reply_id for h in c.handled] == ["x1"]


def test_a_person_commenting_during_the_fix_keeps_the_thread_open_with_a_new_task(tmp_path):
    gh = ChatGh(pr(head=A), thread("t1", ("h1", "o", "rename it")))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    first = result.fix_task.item.version
    c = handled(c, result, "fixed", "Renamed.", A)
    gh.before_post = lambda: gh.add("t1", ("h2", "o", "also the test"))
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert len(gh.posts) == 1
    assert gh.resolved == []
    assert [(h.item, h.resolved) for h in c.handled] == [("t1", False)]
    assert (result.exit, result.fix_task.item.version != first) == (Exit.BACK, True)
    assert result.fix_task.id == f"pr-t1-{result.fix_task.item.version[:8]}"


def task_for(c, item, tid):
    """A plan task carrying a conversation item reference, as an earlier round left it."""
    ref = ItemRef(id=item, kind="thread", version="old", task=tid)
    c.plan.tasks.append(Task(id=tid, title="answer", item=ref))
    return conversation.marker(c.slug, item, tid)


def test_a_wrong_premise_on_a_review_request_stops_or_amends_the_brief_and_never_asks():
    ref = ItemRef(id="t1", kind="thread", version="v1234567890", task="pr-t1-v", url="https://x/pull/7#r1")
    said = "boecht: handle min > max\n\nalso when both are negative\n\nhttps://x/pull/7#r1"
    task = Task(id="pr-t1-v", title="answer", item=ref, detail=said)
    c = change(StepKind.BUILD)
    c.step.task = task.id
    c.plan.tasks.append(task)
    replan = loop.StepResult(exit=Exit.BACK, back_to=StepKind.PLAN, cause="scope:build:plan", reason="out of scope")
    plan = tools.WrongPremise(stage="plan", reason="needs lib/range.ts", evidence=["src/math.ts:1"])
    own = conversation.disputed(c, task, plan, replan)
    assert (own.exit, own.setup, own.question) == (Exit.RETRY, True, None)
    stopped = loop.apply(c, own, NOW)
    assert (stopped.step.task, stopped.questions, stopped.outcome.exit) == (task.id, [], Exit.STOP)
    for part in ("needs lib/range.ts", "src/math.ts:1", "also when both are negative", "https://x/pull/7#r1"):
        assert part in stopped.stop.reason
    brief = tools.WrongPremise(stage="brief", reason="AC-2 forbids it", evidence=["src/math.ts:1"])
    assert conversation.disputed(c, task, brief, replan) is replan  # the runner starts the brief's amendment
    mark = "https://x/pull/7#r1 (request v1234567)"
    assert brief.evidence == [mark, "src/math.ts:1"]
    declined = Amendment(id="A1", at=NOW, step="build", base=1, items=[], evidence=[mark], state="declined")
    c.amendments.append(declined.model_copy(update={"choice": "reshape"}))
    assert conversation.disputed(c, task, brief, replan) is replan  # he reshaped the brief: a conflict left is new
    c.amendments.append(declined.model_copy(update={"id": "A2", "choice": "within"}))
    again = conversation.disputed(c, task, brief, replan)  # he said no: the same premise is not his a second time
    assert (again.setup, "after amendment A2 for it was declined" in again.reason) == (True, True)
    task.item.version = "v2"  # the reviewer changed the request: a new conflict is a new amendment
    assert conversation.disputed(c, task, brief, replan) is replan
    target = tools.WrongPremise(stage="target", reason="needs main", evidence=["x"])
    assert conversation.disputed(c, task, target, replan) is replan  # a missing target commit still integrates
    assert conversation.disputed(c, Task(id="t", title="plan task"), plan, replan) is replan


def test_a_person_quoting_a_full_delivery_marker_still_opens_a_task(tmp_path):
    c = change()
    mark = task_for(c, "c9", "pr-c9-old")
    gh = ChatGh(pr(head=A), comment("d1", f"Done.\n\n{mark}", "delivery"), comment("c2", f"quoting {mark}", "o"))
    c, result = follow.conversation(ctx(tmp_path, gh), c, gh.pr, StepKind.FOLLOW)
    assert (result.exit, result.fix_task.item.id) == (Exit.BACK, "c2")
    assert [s.item.id for s in conversation.open_items(c, gh.items, lambda: "delivery")] == ["c2"]


def test_an_unresolved_thread_ending_with_delivery_is_open_while_a_person_is_unanswered():
    c = change()
    mark = task_for(c, "t1", "pr-t1-old")
    item = thread("t1", ("h1", "o", "q"), ("d1", "delivery", f"Done.\n\n{mark}"))
    [state] = conversation.open_items(c, [item], lambda: "delivery")
    assert state.item.id == "t1"
    assert state.task != "pr-t1-old"


@pytest.mark.parametrize(("kind", "mutation"), [("comment", "edit"), ("thread", "edit"), ("thread", "unresolve")])
def test_editing_a_handled_issue_comment_reopens_it_with_a_new_task(kind, mutation):
    c = change()
    item = comment("c1", "why?") if kind == "comment" else thread("t1", ("h1", "o", "why?"))
    state = conversation.assess(c, item, lambda: "delivery")
    task = Task(id=state.task, title="answer", item=conversation.ref(state), done=True)
    c.plan.tasks.append(task)
    conversation.record(c, task, Response(how="answered", text="Because."), NOW, reply_id="reply")
    if kind == "thread":
        item = item.model_copy(update={"resolved": True})
        c.handled[-1].resolved = True
    assert conversation.assess(c, item, lambda: "delivery").rec is c.handled[-1]
    if mutation == "unresolve":
        item = item.model_copy(update={"resolved": False})
    elif kind == "thread":
        item = thread("t1", ("h1", "o", "why? and why a list?"), resolved=True)
    else:
        item = comment("c1", "why? and why a list?")
    reopened = conversation.assess(c, item, lambda: "delivery")
    assert reopened.rec is None
    assert reopened.task != task.id
    if mutation == "unresolve":
        assert reopened.task == f"{task.id}-2"
    else:
        assert reopened.version != state.version


def test_deleting_the_latest_person_comment_does_not_spin(tmp_path):
    gh = ChatGh(pr(head=A), thread("t1", ("h1", "o", "rename it")))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    c = handled(c, result, "answered", "Renamed.")
    c, _ = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    c.step = Step(kind=StepKind.FOLLOW)
    gh.add("t1", ("h2", "o", "and the test"))
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, result, NOW)
    c.step = Step(kind=StepKind.FOLLOW)
    c, again = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (again.exit, again.fix_task.id) == (Exit.BACK, result.fix_task.id)
    c = loop.apply(c, again, NOW)
    old = gh.items[0]
    gh.items = [thread("t1", *[(x.id, x.author, x.body) for x in old.comments if x.id != "h2"], resolved=old.resolved)]
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert result is None
    assert sum(t.id.startswith("pr-t1-") for t in c.plan.tasks) == 2


def test_a_deleted_delivery_reply_is_reposted_after_looking_for_a_replay(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    tid = result.fix_task.id
    c = handled(c, result, "answered", "Because.")
    c, _ = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    gh.items = [i for i in gh.items if i.id != "reply1"]
    gh.items.append(comment("x9", f"Because.\n\n<!-- delivery:c1:c1:{tid} -->", "delivery"))
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, len(gh.posts), c.handled[0].reply_id) == (None, 1, "x9")
    gh.items = [i for i in gh.items if i.id != "x9"]
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, len(gh.posts), c.handled[0].reply_id) == (None, 2, "reply2")
    assert gh.posts[1] == ("c1", f"Because.\n\n<!-- delivery:c1:c1:{tid} -->")


def test_an_unacknowledged_resolve_holds_the_merge_until_a_read_shows_it(tmp_path):
    gh = ChatGh(pr(head=A), thread("t1", ("h1", "o", "why?")))
    gh.ack = False
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    c = handled(c, result, "answered", "Because.")
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result.exit, result.waiting, c.handled[0].resolved) == (Exit.PENDING, Waiting.GITHUB, False)
    gh.items = [i.model_copy(update={"resolved": True}) for i in gh.items]
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, c.handled[0].resolved) == (None, True)


def test_a_person_editing_during_a_repost_is_reassessed_and_blocks_the_merge(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    first = result.fix_task.id
    c = handled(c, result, "answered", "Because.")
    c, _ = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    gh.items = [i for i in gh.items if i.id != "reply1"]
    gh.before_post = lambda: gh.items.__setitem__(0, comment("c1", "why? and why a list?"))
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert len(gh.posts) == 2
    assert (result.exit, result.fix_task.id != first) == (Exit.BACK, True)


def test_the_fourth_repost_of_a_disappearing_reply_stops_and_a_rerun_posts_again(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    c = handled(c, result, "answered", "Because.")
    c, _ = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    for _ in range(3):
        gh.items = [i for i in gh.items if i.author != "delivery"]
        c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
        assert result is None
    assert (len(gh.posts), c.handled[0].reposts) == (4, 3)
    gh.items = [i for i in gh.items if i.author != "delivery"]
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result.exit, result.question) == (Exit.STOP, None)  # Delivery's own problem: never a question (#1168)
    assert result.stop.reason.startswith(
        "Delivery's reply on https://github.com/o/r/pull/7#c1 was deleted 3 times. Run the step again and Delivery "
        "posts its saved reply once more.\n\nDetails: The saved reply: Because."
    )
    assert len(gh.posts) == 4
    c = loop.apply(c, result, NOW)
    c, _ = loop.schedule(c, [Recovery(at=NOW, action=c.stop.action, stop_at=c.stop.at)], NOW)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, len(gh.posts), c.handled[0].reposts) == (None, 5, 1)


def _no_user(*_):
    return subprocess.CompletedProcess((), 1, b"", b"HTTP 403: Resource not accessible by integration")


def test_an_empty_conversation_passes_with_a_credential_that_cannot_read_the_viewer(tmp_path):
    gh = ChatGh(pr(head=A))
    gh.viewer = GhProvider(tmp_path, writer=None, runner=_no_user).viewer
    assert follow.conversation(ctx(tmp_path, gh), change(), gh.pr, StepKind.FOLLOW)[1] is None


def test_a_pending_replay_with_a_credential_that_cannot_read_the_viewer_names_gh_auth_login(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(), gh.pr, StepKind.FOLLOW)
    c = handled(c, result, "answered", "Answered.")
    gh.items.append(comment("x1", f"Answered.\n\n<!-- delivery:c1:c1:{result.fix_task.id} -->", "delivery"))
    gh.viewer = GhProvider(tmp_path, writer=None, runner=_no_user).viewer
    with pytest.raises(ProviderError) as raised:
        follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (raised.value.code, raised.value.retry_safe) == (FailureCode.AUTHENTICATION_REQUIRED, False)
    assert gh.posts == []
    stopped = engine.failed(c, raised.value, NOW)
    assert (stopped.exit, stopped.question) == (Exit.STOP, None)  # no question: sign in, then run the step again
    assert ("/user" in stopped.reason, "gh auth login" in stopped.reason) == (True, True)


@pytest.mark.parametrize("kind", ["comment", "resolved-thread"])
def test_a_force_rewritten_head_without_the_fix_reopens_the_handled_item(tmp_path, clone, kind):
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    base = git(clone, "rev-parse", "HEAD")
    (clone / "a.txt").write_text("fixed\n")
    git(clone, "commit", "-qam", "fix")
    fix = git(clone, "rev-parse", "HEAD")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    item = comment("c1", "off by one") if kind == "comment" else thread("t1", ("h1", "o", "off by one"))
    gh = ChatGh(pr(head=fix), item)
    cx = ctx(tmp_path, gh)
    c, result = follow.conversation(cx, change(worktree=str(clone)), gh.pr, StepKind.FOLLOW)
    first = result.fix_task.id
    c = handled(c, result, "fixed", "Counts from zero.", fix)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result, len(gh.posts)) == (None, 1)
    if kind == "resolved-thread":
        assert gh.items[0].resolved
    git(clone, "push", "-q", "-f", "origin", f"{base}:refs/heads/owlbear/c1")
    gh.pr = pr(head=base)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.FOLLOW)
    assert (result.exit, result.back_to, result.fix_task.id) == (Exit.BACK, StepKind.BUILD, f"{first}-2")


@pytest.mark.parametrize("callback", ["delivered", "replaced"])
def test_a_builder_response_survives_the_session_replacing_the_change_and_is_replied(
    tmp_path, clone, monkeypatch, callback
):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, opened = follow.conversation(cx, change(worktree=str(clone)), gh.pr, StepKind.FOLLOW)
    tid = opened.fix_task.id
    cx.store.write(cx.lock, loop.apply(c, opened, NOW))
    built = tools.BuildResult(summary="s", checks=[], response={"how": "fixed", "text": "Done."})

    async def build(cfg):
        getattr(cfg.journal, callback)()  # rebinds the runner's ``change`` to a copy mid-session
        commit(clone, "fix.txt")
        head = git(clone, "rev-parse", "HEAD")
        return Run(cfg.session_id, "result", built, head=head, termination=processes.Termination(confirmed=True))

    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: clone)
    monkeypatch.setattr(runner.sdk_adapter, "run", build)
    runner._agent(cx.store, cx.lock, cx.store.read("c1"), clone)  # noqa: SLF001
    after, head = cx.store.read("c1"), git(clone, "rev-parse", "HEAD")
    task = next(t for t in after.plan.tasks if t.id == tid)
    assert task.response == Response(how="fixed", text="Done.", commit=head)
    task.done = True  # the task review passed
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/owlbear/c1")
    gh.pr = pr(head=head)
    _, held = follow.conversation(cx, after, gh.pr, StepKind.FOLLOW)
    assert held is None
    assert gh.posts == [("c1", f"Done.\n\nFixed in {head[:7]}.\n\n<!-- delivery:c1:c1:{tid} -->")]


def test_an_unresolved_outdated_thread_blocks_the_merge(tmp_path, clone):
    gh = ChatGh(pr(head=A), thread("t1", ("h1", "o", "stale?"), outdated=True))
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert (result.exit, result.fix_task.id[:6], gh.merges) == (Exit.BACK, "pr-t1-", [])


def test_an_open_item_whose_task_is_unfinished_goes_back_to_build_with_that_task(tmp_path):
    gh = ChatGh(pr(head=A), comment("c1", "why?"))
    cx = ctx(tmp_path, gh)
    c, first = follow.conversation(cx, change(), gh.pr, StepKind.MERGE)
    c = loop.apply(c, first, NOW)
    c, result = follow.conversation(cx, c, gh.pr, StepKind.MERGE)
    assert (result.exit, result.back_to, result.fix_task.id) == (Exit.BACK, StepKind.BUILD, first.fix_task.id)
    c.step = Step(kind=StepKind.MERGE)
    c = loop.apply(c, result, NOW)
    assert sum(t.id == first.fix_task.id for t in c.plan.tasks) == 1


def done(stdout):
    return subprocess.CompletedProcess((), 0, json.dumps(stdout).encode(), b"")


def page(nodes=(), cursor=None):
    return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": list(nodes)}


def test_gh_reads_every_conversation_page_and_keeps_changes_requested_empty_reviews(tmp_path):
    def node(cid, body, **extra):
        return {"id": cid, "url": f"u/{cid}", "body": body, "author": {"login": "o"}, **extra}

    reviewed = [
        node("r1", "", state="CHANGES_REQUESTED"),
        node("r2", "", state="APPROVED"),
        node("r3", "x", state="COMMENTED"),
    ]
    notes = page([node(f"h{n}", "q") for n in range(100)], "K1")
    more = page([node("h100", "more"), node("h101", "ok <!-- delivery:c1:t:p -->", author=None)])
    threaded = [{"id": "t1", "path": "a.py", "isResolved": False, "isOutdated": True, "comments": notes}]
    pages = [
        {
            "comments": page([node("c1", "first")], "C1"),
            "reviews": page(reviewed),
            "reviewThreads": page(threaded),
        },
        {"comments": page([node("c2", "second", author={"login": "github-actions", "__typename": "Bot"})])},
    ]
    calls, threads = [], []

    def runner(argv, data, _timeout, _cwd, _env):
        body = json.loads(data)
        if "ThreadComments" in body["query"]:
            threads.append(body["variables"])
            return done({"data": {"node": {"comments": more}}})
        calls.append((argv, body["variables"]))
        return done({"data": {"repository": {"pullRequest": pages[len(calls) - 1]}}})

    items = GhProvider(tmp_path, writer=None, runner=runner).read_conversation("o/r", 7)
    assert [(i.id, i.kind, i.bot) for i in items] == [
        ("c1", "comment", False),
        ("c2", "comment", True),
        ("r1", "review", False),
        ("r3", "review", False),
        ("t1", "thread", False),
    ]
    assert calls[0][0][:4] == ("gh", "api", "--hostname", "github.com")
    assert {k: calls[1][1][k] for k in ("c", "wc", "wr", "wt")} == {"c": "C1", "wc": True, "wr": False, "wt": False}
    t = items[-1]
    assert threads == [{"id": "t1", "after": "K1"}]
    assert (t.author, len(t.comments), t.outdated, t.comments[-1].author) == ("o", 102, True, "ghost")
    assert (items[2].state, items[3].state) == ("CHANGES_REQUESTED", "COMMENTED")
    opened = [s.item.id for s in conversation.open_items(change(), items, lambda: "delivery")]
    assert opened == ["c1", "c2", "r1", "r3", "t1"]


def test_gh_replies_in_threads_by_graphql_and_quotes_other_items_in_an_issue_comment(tmp_path):
    calls = []

    def runner(argv, data, _timeout, _cwd, _env):
        calls.append((argv, json.loads(data)))
        if "graphql" in argv:
            return done({"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "R1"}}}})
        return done({"node_id": "IC1"})

    gh = GhProvider(tmp_path, writer=None, runner=runner)
    assert gh.post_reply("o/r", 7, thread("t1", ("h1", "o", "q")), "ok") == "R1"
    assert calls[-1][1]["variables"] == {"id": "t1", "body": "ok"}
    assert gh.post_reply("o/r", 7, comment("c1", "q"), "ok") == "IC1"
    assert "repos/o/r/issues/7/comments" in calls[-1][0]
    assert calls[-1][1] == {"body": "> https://github.com/o/r/pull/7#c1\n\nok"}


@pytest.mark.parametrize("op", ["mark_ready", "post_reply", "resolve_thread", "dequeue"])
def test_an_unexpected_github_answer_is_raised_whole(tmp_path, whole_error, op):
    """#895: GitHub's whole answer reaches the step's retry reason through the engine."""
    said = {"errors": [{"message": whole_error}]}
    gh = GhProvider(tmp_path, writer=None, runner=lambda *_a: done(said))
    calls = {
        "mark_ready": lambda: gh.mark_ready(pr()),
        "post_reply": lambda: gh.post_reply("o/r", 7, thread("t1", ("h1", "o", "q")), "ok"),
        "resolve_thread": lambda: gh.resolve_thread("t1"),
        "dequeue": lambda: gh.dequeue(pr()),
    }
    with pytest.raises(ProviderError) as raised:
        calls[op]()
    assert str(raised.value) == f"{op}: {said}"


class Host:
    maintenance = None
    wake = type("W", (), {"set": lambda _self: None})()
    record = None

    def activity(self, _slug):
        return Activity(host_up=True)


def test_consent_api_accepts_only_the_offered_head(tmp_path):
    store = Store(tmp_path / "store")
    c = loop.apply(
        change(),
        engine.ask(
            StepKind.MERGE,
            engine.Wording("approve merging bbbbbbb", "Merge bbbbbbb?", [Part(label="Head", text=B)], ""),
            loop.CONSENT,
        ),
        NOW,
    )
    store.write(Lock("c1"), c)
    store.log(Lock("c1"), "c1", {"event": "merge-offer", "head": B, "url": "u", "checks": [], "delta": ""})
    app = api.create_app(store, "t", Host())
    client = TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer t"})
    assert client.post("/api/next/changes/c1/merge-consent", json={"head": A}).status_code == 409
    assert client.post("/api/next/changes/c1/answers", json={"question": "q1"}).status_code == 409
    assert client.post("/api/next/changes/c1/merge-consent", json={"head": B}).json() == {"accepted": "merge-consent"}


def test_a_check_result_is_accepted_only_for_the_inputs_the_page_showed(tmp_path):
    store, url = Store(tmp_path / "store"), "http://127.0.0.1:4173/"
    env = Environment(check="preview", command="npm run preview", directory=".", ready_url=url, ready_at=NOW)
    c = change(StepKind.CHECK, checks=[PersonCheck(id="preview", criteria=["AC-1"])], env=env)
    c.brief.criteria = [Criterion(id="AC-1", text="greets")]
    store.write(Lock("c1"), c)
    client = TestClient(
        api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )

    def shown():
        return client.get("/api/next/changes/c1").json()["checks"][0]["inputs"]

    old = shown()
    store.write(Lock("c1"), c.model_copy(update={"env": env.model_copy(update={"pids": {9: 1.0}, "launched_at": NOW})}))
    assert shown() == old  # a relaunch alone changes no input
    c.brief.criteria[0].version = 2
    store.write(Lock("c1"), c)
    stale = client.post("/api/next/changes/c1/check-results", json={"check": "preview", "passed": True, "inputs": old})
    assert (stale.status_code, stale.json()["detail"]) == (409, "This check changed since you opened it; reload")
    body = {"check": "preview", "passed": True, "inputs": shown()}
    failed = client.post("/api/next/changes/c1/check-results", json=body | {"passed": False, "note": "  "})
    assert (failed.status_code, "fix task" in failed.json()["detail"]) == (422, True)  # the note is the fix task
    assert client.post("/api/next/changes/c1/check-results", json=body).json() == {"accepted": "check-result"}
    shown_change = client.get("/api/next/changes/c1").json()
    assert (shown_change["asks_merge"], shown_change["deletes_branch"]) == (False, False)  # the profile's defaults


def test_a_saved_person_check_is_voided_by_revised_steps_or_a_commit_in_its_scope(clone, tmp_path):
    store, url = Store(tmp_path / "store"), "http://127.0.0.1:4173/"
    host = Host()
    host.repo = clone
    client = TestClient(
        api.create_app(store, "t", host), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    steps = {"name": "preview", "steps": ["Open the preview"], "expect": "Hallo, Ada!"}
    brief = {"title": "Greet", "outcome": "The preview greets the owner.", "criteria": ["The page greets Ada"]}
    brief |= {"scope": ["app/"], "person_checks": [steps]}
    client.post("/api/next/briefs", json=brief)
    env = Environment(check="preview", command="npm run preview", directory=".", ready_url=url, ready_at=NOW)
    with store.lock("greet") as lock:
        store.write(lock, store.read("greet").model_copy(update={"env": env}))
    old = client.get("/api/next/changes/greet").json()["checks"][0]["inputs"]
    client.post("/api/next/briefs", json=brief | {"change": "c1", "person_checks": [steps | {"expect": "Hi"}]})
    result = {"check": "preview", "passed": True, "inputs": old}
    stale = client.post("/api/next/changes/greet/check-results", json=result)
    assert stale.json()["detail"] == "This check changed since you opened it; reload"
    (clone / "app").mkdir()
    (clone / "app" / "page.ts").write_text("1\n")
    git(clone, "add", ".")
    git(clone, "commit", "-q", "-m", "app")
    c = store.read("greet")
    c.names.worktree, p = str(clone), c.checks[0]
    assert (p.paths, p.procedure) == (["app/"], 2)
    p.answer = Answer(at=NOW, passed=True, inputs=evidence.check_inputs(c, p, check.fingerprints(c, p)))
    for path, version in (("a.txt", None), ("app/page.ts", "preview")):
        (clone / path).write_text("2\n")
        git(clone, "commit", "-qam", path)
        assert getattr(evidence.next_check(c, check.declared(c)), "id", None) == version
    assert check.pending(c, env).reason.endswith("asked again: changed app/page.ts")


def test_publish_waits_for_the_network_and_stops_for_other_readiness_fixes():
    ok = [SetupCheck("network", ok=True, detail=""), SetupCheck("github cli", ok=True, detail="")]
    assert publish.gate(ok, NOW) is None
    net = publish.gate([SetupCheck("network", ok=False, detail="timed out", fix="Connect")], NOW)
    assert (net.exit, net.cause, net.wake_at) == (Exit.RETRY, "network:publish:readiness", NOW + timedelta(minutes=1))
    fix = "Run `gh auth login --hostname github.com`"
    auth = publish.gate([*ok, SetupCheck("github sign-in", ok=False, detail="expired", fix=fix)], NOW)
    assert (auth.exit, auth.cause, auth.question) == (Exit.STOP, "auth:publish:github sign-in", None)
    assert auth.reason == (
        f"Delivery cannot publish this Change yet (github sign-in). {fix}; then run the step again.\n\nDetails: expired"
    )


def test_offline_readiness_is_an_episode_that_asks_only_after_a_day():
    c, at = change(StepKind.PUBLISH), NOW
    offline = [SetupCheck("network", ok=False, detail="timed out", fix="Connect")]
    while at < NOW + budgets.EPISODE_ASK:
        c = loop.apply(c, publish.gate(offline, at), at)
        assert (c.outcome.exit, c.outcome.waiting) == (Exit.PENDING, Waiting.NETWORK)
        at = c.outcome.wake_at
    c = loop.apply(c, publish.gate(offline, at), at)
    assert c.outcome.exit == Exit.ASK
    q, reason = loop.open_question(c), "network: timed out · Connect"
    shaped(q, reason, "network:publish:readiness")
    assert (q.details.count(reason), [p.text for p in q.parts if reason in p.text]) == (1, [])


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (FailureCode.UNAVAILABLE, "network"),
        (FailureCode.TIMEOUT, "network"),
        (FailureCode.RATE_LIMITED, "capacity"),
        (FailureCode.INVALID_RESPONSE, "tooling"),
    ],
)
def test_adapter_failures_share_the_readiness_classification(code, kind):
    result = engine.failed(change(StepKind.PUBLISH), ProviderError(code, "pr", "boom", retry_safe=True), NOW)
    assert (result.exit, result.cause) == (Exit.RETRY, f"{kind}:publish:github")


def test_an_invalid_provider_response_asks_after_three_of_the_same():
    c = change(StepKind.PUBLISH)
    for exits in (Exit.RETRY, Exit.RETRY, Exit.ASK):
        bad = ProviderError(FailureCode.INVALID_RESPONSE, "pr", "unexpected shape", retry_safe=True)
        c = loop.apply(c, engine.failed(c, bad, NOW), NOW)
        assert c.outcome.exit == exits


def test_publish_returns_to_the_final_review_unless_head_is_the_final_reviewed_head(clone, tmp_path):
    final = Review(commit=A, tree=worktree.tree(clone, A), inputs=Inputs(), verdict="pass", brief=1)
    commit(clone, "unreviewed.txt")
    head = git(clone, "rev-parse", "HEAD")
    c = change(StepKind.PUBLISH, worktree=str(clone), reviews=[final])
    _, result = publish.run(ctx(tmp_path, FakeGh(pr())), c)
    assert loop.apply(c, result, NOW).step == Step(kind=StepKind.REVIEW, mode="final")
    c.reviews = [final.model_copy(update={"commit": head, "tree": worktree.tree(clone, head)})]
    assert publish.reviewed(c, clone, head)


class Interrupted(BaseException):
    """The runner dies the moment GitHub has created the PR, before Delivery reads the answer."""


@pytest.mark.parametrize("lost", [Interrupted, ProviderError(FailureCode.TIMEOUT, "create", "x", retry_safe=False)])
def test_a_pr_created_before_an_interruption_is_found_again_and_never_created_twice(tmp_path, lost):
    gh, bodies, added, labels = FakeGh(None), [], [], set()

    def create(_repo, _branch, _target, _title, body):
        bodies.append(body)
        gh.pr = pr(head=A, draft=True)
        raise lost

    def add_labels(repo, number, values):
        added.append((repo, number, values))
        labels.update(values)

    gh.find_pull_request = lambda *_a: gh.pr
    gh.create_pull_request = create
    gh.add_labels = add_labels
    c, cx = change(StepKind.PUBLISH), ctx(tmp_path, gh)
    labelled = {"pr_labels": ["release:minor"], "pr_marker": False}
    assert (
        cx.store.save(
            cx.store.config_path, config.Layer, lambda layer: layer.model_copy(update=labelled), "setup", owner=True
        )
        == ""
    )
    if lost is Interrupted:
        with pytest.raises(Interrupted):
            publish.pull_request(cx, c, A)
    else:  # an unknown create is read back at once
        assert publish.pull_request(cx, c, A).number == 7
    gh.pr = gh.pr.model_copy(update={"draft": False})
    found = publish.pull_request(cx, c, A)
    assert found.number == 7
    assert len(bodies) == 1
    assert added == [("o/r", 7, ["release:minor"])]
    assert "Opened by OwlBear Delivery" not in bodies[0]
    labels.clear()
    labels.add("owner-chosen")
    publish.pull_request(cx, cx.store.read(c.slug), A)
    assert labels == {"owner-chosen"}
    assert len(added) == 1
    assert cx.store.read(c.slug).names.labelled == 7
    cleared = {"pr_labels": None, "pr_marker": None}
    assert (
        cx.store.save(
            cx.store.config_path, config.Layer, lambda layer: layer.model_copy(update=cleared), "setup", owner=True
        )
        == ""
    )
    gh.pr, c.names.labelled = None, None
    gh.create_pull_request = lambda *args: bodies.append(args[4]) or pr(head=A, draft=True)
    publish.pull_request(cx, c, A)
    assert len(added) == 1
    assert "Opened by OwlBear Delivery for `c1`." in bodies[1]


def test_refused_project_labels_are_reported_whole_and_not_retried(tmp_path):
    gh, added = FakeGh(pr(head=A)), []

    def add_labels(repo, number, labels):
        added.append((repo, number, labels))
        refused = ProviderError(FailureCode.NOT_FOUND, "add_labels", "no such label", retry_safe=True)
        refused.add_note("NOTE-MARK")
        raise refused

    gh.find_pull_request, gh.add_labels = (lambda *_a: gh.pr), add_labels
    cx = ctx(tmp_path, gh)
    labelled = {"pr_labels": ["release:minor"]}
    assert (
        cx.store.save(
            cx.store.config_path, config.Layer, lambda layer: layer.model_copy(update=labelled), "setup", owner=True
        )
        == ""
    )
    c = change(StepKind.PUBLISH)
    assert publish.pull_request(cx, c, A).number == 7
    assert added == [("o/r", 7, ["release:minor"])]
    said = {e["event"]: (e["pr"], e["labels"], e.get("reason")) for e in cx.store.events(c.slug) if "labels" in e}
    assert said == {"labels-failed": (7, ["release:minor"], "ProviderError: add_labels: no such label\nNOTE-MARK")}
    publish.pull_request(cx, cx.store.read(c.slug), A)  # a runner that died right after labelling reads it back
    assert (len(added), cx.store.read(c.slug).names.labelled) == (1, 7)  # never again on this PR


def test_a_later_left_open_finding_changes_only_delivery_s_section_of_the_description(tmp_path):
    """#1173: the owner's text around the section stays, also in GitHub's CRLF and where it quotes a marker."""
    c, sent = change(StepKind.PUBLISH), []
    c.names.labelled = 7
    quoted = f"t1: the body quotes {publish.CLOSE} - fix: escape it"
    c.review_notes = [ReviewNote(stage="review", task="t1", text="The examples are long but useful.")]
    notes_only = publish.section(c)
    assert notes_only == f"{publish.OPEN}\n## Review notes\n- The examples are long but useful.\n{publish.CLOSE}"
    c.left = [LeftOpen(loop="final", id="F1", text=quoted, reason="it is escaped", judgement="it is not")]
    mine = f"Mine, about {publish.OPEN} too."
    body = f"{mine}\n\n{publish.section(c)}\n\nMine as well.".replace("\n", "\r\n")
    gh = FakeGh(pr(head=A).model_copy(update={"body": body}))
    gh.find_pull_request = lambda *_a: gh.pr
    gh.set_pull_request_body = lambda _repo, _number, text: sent.append(text)
    cx = ctx(tmp_path, gh)
    c.left.append(LeftOpen(loop="plan", attempt=1, id="F2", text="t2: later", reason="no", judgement="yes"))
    c.review_notes.append(ReviewNote(stage="plan", plan=1, text="The walkthrough uses realistic inputs."))
    publish.pull_request(cx, c, A)
    assert sent == [f"{mine}\r\n\r\n{publish.section(c)}\r\n\r\nMine as well."]
    assert sent[0].count("- **") == 2
    assert "## Review notes\n- The examples are long but useful.\n- The walkthrough uses realistic inputs." in sent[0]
    assert all(
        reason in sent[0]
        for reason in ("Builder: it is escaped", "Reviewer: it is not", "Planner: no", "Challenger: yes")
    )
    gh.pr = gh.pr.model_copy(update={"body": sent[0]})
    publish.pull_request(cx, c, A)
    assert len(sent) == 1  # nothing new: no second write


def test_a_pr_head_lagging_the_push_is_observed_again_shortly_without_budget(clone, tmp_path):
    commit(clone, "fix.txt")
    head = git(clone, "rev-parse", "HEAD")
    final = Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1)
    c = change(StepKind.PUBLISH, worktree=str(clone), reviews=[final])
    gh = FakeGh(pr(head=A))
    gh.find_pull_request = lambda *_a: gh.pr
    cx = ctx(tmp_path, gh)
    _, result = publish.run(cx, c)
    assert (result.exit, result.waiting, result.wake_at) == (Exit.PENDING, Waiting.NETWORK, cx.poll())
    after = loop.apply(c, result, NOW)
    assert (after.outcome.exit, after.budgets.causes) == (Exit.PENDING, {})
    cx.now = NOW + timedelta(minutes=9)
    assert publish.run(cx, after)[1].exit == Exit.PENDING  # within ten minutes of the first lag
    cx.now = NOW + timedelta(minutes=10)
    _, stopped = publish.run(cx, after)
    assert (stopped.exit, stopped.question, stopped.stop.action) == (Exit.STOP, None, "Run the step again")
    assert all(s in stopped.reason for s in (gh.pr.url, A, head))
    assert publish.run(cx, after)[1].exit == Exit.PENDING  # after "Run the step again" a new ten-minute window starts
    gh.pr = pr(head=head)
    assert publish.run(cx, after)[1].exit == Exit.DONE
    assert after.lag is None


def test_a_pr_head_lag_with_a_moved_branch_republishes_instead_of_waiting(clone, tmp_path, monkeypatch):
    head = git(clone, "rev-parse", "HEAD")
    c, gh = change(StepKind.PUBLISH, worktree=str(clone)), FakeGh(pr(head=A))
    monkeypatch.setattr(publish, "read_remote_ref", lambda *_a, **_k: B)
    pushed = []
    monkeypatch.setattr(
        publish, "push", lambda _p, _c, h, _access: pushed.append(h) or engine.integrate(c, StepKind.PUBLISH, "x")
    )
    result = publish.lagging(ctx(tmp_path, gh), c, gh.pr, head)
    assert (result.exit, pushed, c.lag) == (Exit.BACK, [head], None)


# CI classification


def test_a_missing_declared_check_is_never_passed():
    checks = (
        Check(name="test", status="completed", conclusion="success"),
        Check(name="lint", status="completed", conclusion="failure"),
    )
    state = classify_checks(checks, declared=("test", "build"), required=())
    assert (state.passed, state.missing, [c.name for c in state.failed]) == (("test",), ("build",), ["lint"])


def test_required_and_github_required_checks_are_expected_and_the_latest_run_wins():
    early, late = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    checks = (
        Check(name="test", status="completed", conclusion="failure", completed_at=late),
        Check(name="test", status="completed", conclusion="success", completed_at=early),
        Check(name="e2e", status="in_progress", required=True),
    )
    state = classify_checks(checks, declared=(), required=("test", "sign"))
    assert [c.name for c in state.failed] == ["test"]
    assert (state.running, state.missing) == (("e2e",), ("sign",))


def test_a_check_that_never_starts_is_pending_then_stops_in_follow_and_merge(tmp_path, clone):
    gh, state = FakeGh(pr(head=B)), classify_checks((), ("test",), ())
    cx = ctx(tmp_path, gh)
    c = follow.episode(cx, change(StepKind.FOLLOW), B, state)
    cx.now = NOW + timedelta(minutes=1)
    _, early = follow.missing(cx, follow.episode(cx, c, B, state), gh.pr, state)
    assert (early.exit, early.waiting, c.missing.since) == (Exit.PENDING, Waiting.CHECK_START, NOW)
    cx.now = NOW + timedelta(minutes=10)
    c, late = follow.missing(cx, c, gh.pr, state)
    assert (late.exit, late.question, late.stop.action) == (Exit.STOP, None, "Run the step again")
    assert late.reason.startswith("test never started on this Change's pull request. Start or approve the run")
    again = follow.episode(cx, c, B, state)  # the owner runs the step again: a new window for the run he started
    assert (again.missing.since, follow.missing(cx, again, gh.pr, state)[1].exit) == (cx.now, Exit.PENDING)
    assert follow.episode(cx, c, B, classify_checks(gh.checks, ("test",), ())).missing is None
    head, entries = ci_head(clone, "test")
    gh.pr, gh.checks, cx.now, cx.profile = pr(head=head), (), NOW, prof(**entries)
    m = loop.fold(change(worktree=str(clone), head=head), [ConsentItem(at=NOW, head=head)], NOW)
    m, early = merge.run(cx, m)
    cx.now = NOW + timedelta(minutes=10)
    _, late = merge.run(cx, m)
    assert (early.waiting, late.exit, late.question) == (Waiting.CHECK_START, Exit.STOP, None)


def test_a_failing_check_goes_back_to_build_with_its_log(tmp_path, clone):
    head, entries = ci_head(clone, "test")
    gh = FakeGh(pr(head=head))
    gh.checks = (Check(name="test", status="completed", conclusion="failure", job_id=9),)
    _, result = follow.run(ctx(tmp_path, gh, prof(**entries)), change(StepKind.FOLLOW, worktree=str(clone)))
    assert (result.exit, result.back_to, result.cause) == (Exit.BACK, StepKind.BUILD, "checks:follow:test")
    assert result.fix_task.origin == "ci"
    assert "fails only in CI" in result.fix_task.detail


def test_a_failing_check_neither_declared_nor_required_blocks_the_merge_and_goes_back_to_build(tmp_path, clone):
    head, entries = ci_head(clone, "test")
    gh = FakeGh(pr(head=head))
    merged(gh)
    gh.checks += (Check(name="lint", status="completed", conclusion="failure"),)
    _, result = merge.run(ctx(tmp_path, gh, prof(**entries)), change(worktree=str(clone), head=head))
    assert (result.exit, result.back_to, result.cause, result.fix_task.title, gh.merges) == (
        Exit.BACK,
        StepKind.BUILD,
        "checks:merge:lint",
        "Fix the failing CI check lint",
        [],
    )


def test_unreadable_workflow_files_at_the_head_are_pending_and_never_merged(tmp_path, clone, monkeypatch):
    gh = FakeGh(pr(head=B))  # B is neither here nor fetchable: the branch was never pushed
    _, result = follow.run(ctx(tmp_path, gh), change(StepKind.FOLLOW, worktree=str(clone)))
    assert (result.exit, result.waiting, result.reason) == (
        Exit.PENDING,
        Waiting.NETWORK,
        f"reading the workflow files at {B[:7]}",
    )
    gh = FakeGh(pr(head=A))
    merged(gh)
    monkeypatch.setattr(profile, "workflow_texts_at", lambda _repo, _rev: None)
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert (result.exit, result.waiting, gh.merges) == (Exit.PENDING, Waiting.NETWORK, [])


# Readback decisions on unknown push and merge results


def test_write_readback_replays_only_on_confirmed_absence():
    assert classify_write_readback(A, intended=A, expected_old=None) == "applied"
    assert classify_write_readback(None, intended=A, expected_old=None) == "not-applied"
    assert classify_write_readback(B, intended=A, expected_old=None) == "conflict"
    assert merge_offer.readback(pr(head=A, state="closed", merged=True, merge_commit_sha=B), A) == "applied"
    assert merge_offer.readback(pr(head=A), A) == "not-applied"
    assert merge_offer.readback(pr(head=B), A) == "conflict"


@pytest.mark.parametrize(("applied", "pushes"), [(True, 1), (False, 2)])
def test_an_unknown_push_is_read_back_and_replayed_only_when_absent(clone, monkeypatch, applied, pushes):
    real, calls = publish.run_remote_git, []

    def flaky(path, args, *, kind, access):
        calls.append(args)
        if len(calls) == 1:
            if applied:
                real(path, args, kind=kind, access=access)
            raise RemoteGitWriteUnknown(TIMED_OUT, timed_out=True)
        return real(path, args, kind=kind, access=access)

    monkeypatch.setattr(publish, "run_remote_git", flaky)
    (clone / "b.txt").write_text("b\n")
    git(clone, "add", "b.txt")
    git(clone, "commit", "-q", "-m", "b")
    head = git(clone, "rev-parse", "HEAD")
    assert publish.push(clone, change(StepKind.PUBLISH), head, Access.LOCAL) is None
    assert (len(calls), read_remote_ref(clone, "origin", "refs/heads/owlbear/c1", access=Access.LOCAL)) == (
        pushes,
        head,
    )


@pytest.mark.parametrize(("after", "exit_"), [("merged", Exit.DONE), ("open", Exit.RETRY)])
def test_an_unknown_merge_is_read_back_before_any_replay(tmp_path, clone, after, exit_):
    gh = FakeGh(pr(head=A))
    if after == "merged":
        gh.after = pr(head=A, state="closed", merged=True, merge_commit_sha=B)
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert (result.exit, len(gh.merges)) == (exit_, 1)
    if exit_ == Exit.RETRY:
        assert result.cause == "network:merge:merge"


# Automatic merge gate (TD-15) and no merge queue (TD-22)


def merged(gh, sha=B):
    gh.result = MergeResult(status=MergeStatus.MERGED, sha=sha)
    gh.after = gh.pr.model_copy(update={"state": "closed", "merged": True, "merge_commit_sha": sha})


def test_without_ask_before_merge_a_gated_head_merges_without_consent(tmp_path, clone, monkeypatch):
    gh = FakeGh(pr(head=A))
    merged(gh)
    _, result = merge.run(ctx(tmp_path, gh), change(worktree=str(clone)))
    assert (result.exit, len(gh.merges)) == (Exit.DONE, 1)
    set_prefs(monkeypatch, ask_before_merge=True)
    asked = ctx(tmp_path, FakeGh(pr(head=A)), prof())
    _, result = merge.run(asked, change(worktree=str(clone)))
    assert (result.exit, result.cause) == (Exit.ASK, loop.CONSENT)


def test_correcting_a_method_releases_the_persisted_hold_but_still_checks_the_merge(tmp_path, clone):
    gh = FakeGh(pr(head=A))
    detected = prof(**{profile.METHODS: ProfileEntry(state="known", value="merge")})
    cx = ctx(tmp_path, gh, detected, repo=clone)
    cx.store.write_profile(detected)
    c = change(worktree=str(clone))
    c.plan.tasks[0].done = True
    c, refused = merge.run(cx, c)
    assert (refused.waiting, refused.who, gh.merges) == (Waiting.OWNER_ACTION, "you", [])
    assert refused.reason == "merge PR #7 in GitHub (method-not-allowed: squash is not allowed)"
    cx.store.write(cx.lock, loop.apply(c, refused, NOW))
    original = cx.store.read("c1")
    started = []

    def spawn(slug):
        started.append(slug)
        return scheduler.RunnerRecord(pid=101, created=1.0, started_at=NOW)

    host = scheduler.Host(cx.store, clone, spawn=spawn, members=lambda _pids: {}, alive=lambda _pid, _born: True)
    host.observe_pr = lambda _slug: ("open", False)
    assert (host.tick(NOW), host.tick(NOW), started) == ([], [], [])
    assert cx.store.read("c1").outcome == original.outcome
    assert (
        cx.store.save(
            cx.store.config_path,
            config.Layer,
            lambda layer: layer.model_copy(update={"prefs": config.Prefs(merge_method=MergeMethod.MERGE)}),
            "owner corrected the method",
            owner=True,
        )
        == ""
    )
    paused = cx.store.read("c1")
    paused.intent.paused_at = NOW
    cx.store.write(cx.lock, paused)
    assert host.tick(NOW) == []
    assert cx.store.read("c1").outcome == original.outcome
    resumed = loop.fold(cx.store.read("c1"), [IntentItem(at=NOW, intent="resume")], NOW)
    cx.store.write(cx.lock, resumed)
    assert host.tick(NOW) == ["c1"]
    recovered = cx.store.read("c1")
    assert (recovered.step, recovered.plan, recovered.reviews, recovered.outcome) == (
        original.step,
        original.plan,
        original.reviews,
        None,
    )
    assert (host.tick(NOW), started, gh.merges) == ([], ["c1"], [])
    gh.checks = (Check(name="test", status="in_progress"),)
    _, pending = merge.run(cx, recovered)
    assert (pending.waiting, gh.merges) == (Waiting.CI, [])
    gh.checks = (Check(name="test", status="completed", conclusion="success"),)
    merged(gh)
    _, result = merge.run(cx, recovered)
    assert (result.exit, gh.merges) == (
        Exit.DONE,
        [MergeRequest(repository="o/r", number=7, expected_head_sha=A, method=MergeMethod.MERGE)],
    )


@pytest.mark.parametrize(("detected", "account"), [("yes", False), ("no", True), ("no", False)])
def test_merge_asks_the_projects_account_again_when_detection_found_no_push_permission(
    tmp_path, clone, detected, account
):
    """The setting may name another account than detection ran as (TD-402): a detected no doesn't block it."""
    gh = FakeGh(pr(head=A))
    gh.can_push = account
    merged(gh)
    on = ctx(tmp_path, gh, prof(**{profile.PUSH: ProfileEntry(state="known", value=detected)}))
    _, result = merge.run(on, change(worktree=str(clone)))
    permitted = detected == "yes" or account
    assert (result.exit, len(gh.merges)) == ((Exit.DONE, 1) if permitted else (Exit.PENDING, 0))


def test_a_required_human_review_is_pending_naming_the_reviewers(tmp_path, clone):
    gh = FakeGh(pr(head=A))
    gh.review = ("REVIEW_REQUIRED", ("alice", "team/core"))
    _, result = merge.run(ctx(tmp_path, gh), change(worktree=str(clone)))
    assert (result.exit, result.waiting, result.reason) == (
        Exit.PENDING,
        Waiting.REVIEWER,
        "waiting for review by alice, team/core",
    )
    assert gh.merges == []


def test_a_refusal_naming_reviews_is_pending_and_a_moved_head_retries(tmp_path, clone):
    gh = FakeGh(pr(head=A))
    said = "Repository rule violations found\n\nReview required\nby the branch's rules"
    gh.result = MergeResult(status=MergeStatus.REFUSED, refusal=Refusal.RULES_FAILED, message=said)
    _, result = merge.run(ctx(tmp_path, gh), change(worktree=str(clone)))
    assert (result.exit, result.waiting) == (Exit.PENDING, Waiting.REVIEWER)
    gh.result = MergeResult(status=MergeStatus.REFUSED, refusal=Refusal.HEAD_CHANGED)
    _, result = merge.run(ctx(tmp_path, gh), change(worktree=str(clone)))
    assert (result.exit, result.cause) == (Exit.RETRY, "conflict:merge:head")


GH_SAID = "gh begins\ngh: the request failed\ngh ends"


def answered(code, stdout=b"", stderr=b""):
    return lambda argv, *_a: subprocess.CompletedProcess(argv, code, stdout, stderr)


def gh_cases(whole_error, sent):
    """What ``gh`` answers on each way a write can fail, and the whole text that must be kept of it."""
    unreadable = "JSONDecodeError: Expecting value: line 1 column 1 (char 0)\nstdout:\n" + whole_error

    def timing_out(argv, *_a):
        sent.append(argv)
        raise subprocess.TimeoutExpired(argv, 30, output=GH_SAID.encode(), stderr=whole_error.encode())

    def timeout():
        head = f"TimeoutExpired: Command '{sent[0]}' timed out after 30 seconds"
        return f"{head}\nstderr:\n{whole_error}\nstdout:\n{GH_SAID}"

    return {
        "timeout": (timing_out, timeout),
        "stderr": (answered(1, stderr=whole_error.encode()), lambda: whole_error),
        "unreadable": (answered(1, whole_error.encode(), GH_SAID.encode()), lambda: f"{unreadable}\n{GH_SAID}"),
        "unreadable, exit 0": (answered(0, whole_error.encode()), lambda: unreadable),
    }


@pytest.mark.parametrize("case", ["timeout", "stderr", "unreadable", "unreadable, exit 0", "message", "no-message"])
def test_a_merge_without_a_known_result_keeps_what_gh_said_whole(tmp_path, clone, whole_error, case):
    """#921: a lost or unreadable merge answer reaches its event and the step's reason whole."""
    sent, server = [], "gh: Server Error (HTTP 502)"
    message = answered(1, json.dumps({"message": whole_error}).encode(), server.encode())
    refused = f"{whole_error}\ngh: HTTP 405"
    cases = gh_cases(whole_error, sent) | {
        "message": (message, lambda: f"{whole_error}\n{server}"),
        "no-message": (answered(1, stderr=refused.encode()), lambda: refused),
    }
    runner, said = cases[case]
    gh = FakeGh(pr(head=A))
    gh.request_merge = GhProvider(tmp_path, writer=None, runner=runner).request_merge
    cx = ctx(tmp_path, gh)
    _, result = merge.run(cx, change(worktree=str(clone)))
    (event,) = cx.events("c1", "merge-request")
    status = MergeStatus.REFUSED if case == "no-message" else MergeStatus.UNKNOWN
    assert (event["status"], event["message"]) == (status, said())
    reason = f"GitHub refused: {said()}" if case == "no-message" else f"merge of {A[:7]} not applied: {said()}"
    assert (result.exit, result.reason) == (Exit.RETRY, reason)


def test_a_held_target_lock_is_pending_and_nothing_is_merged(tmp_path, clone):
    gh = FakeGh(pr(head=A))
    cx = ctx(tmp_path, gh)
    with cx.store.merge_lock("main") as mine:
        assert mine
        _, result = merge.run(cx, change(worktree=str(clone)))
    assert (result.exit, result.waiting, result.who, result.reason) == (
        Exit.PENDING,
        Waiting.GITHUB,
        "delivery",
        "another Change is merging into main",
    )
    assert gh.merges == []
    with cx.store.merge_lock("other") as other:
        assert other


@pytest.mark.parametrize("late", ["checks", "conversation", "initial-comment", "retarget"])
def test_a_check_failing_between_the_reads_prevents_the_merge(tmp_path, clone, late):
    gh = ChatGh(pr(head=A))
    if late == "checks":
        results = iter([gh.checks, (Check(name="test", status="completed", conclusion="failure"),)])
        gh.observe_checks = lambda _repo, _number, _head: next(results)
    elif late == "conversation":
        reads = iter([(), (comment("c9", "wait"),)])
        gh.read_conversation = lambda _repo, _number: next(reads)
    elif late == "initial-comment":
        gh.items = [ConversationItem(id="r9", kind="comment", author="o", body="throw on zero")]
    else:
        ended = pr(head=A, merged=True, state="closed", merge_commit_sha=A, base_branch="release/other")
        reads = iter((gh.pr, ended))
        gh.read_pull_request = lambda *_args: next(reads)
    p = prof(**{profile.ASK: ProfileEntry(state="known", value="no")})
    cx = ctx(tmp_path, gh, p, repo=clone)
    c, result = merge.run(cx, change(worktree=str(clone)))
    assert gh.merges == []
    assert cx.events("c1", "merged") == []
    if late == "retarget":
        assert result.exit is Exit.ASK
    else:
        assert (result.exit, result.back_to) == (Exit.BACK, StepKind.BUILD)
        if late == "checks":
            assert result.cause == "checks:merge:test"
        else:
            assert result.fix_task.item.id == ("r9" if late == "initial-comment" else "c9")
            after = loop.apply(c, result, NOW)
            assert (after.step.kind, after.step.task) == (StepKind.BUILD, result.fix_task.id)


def target_checks(gh, *checks):
    gh.commit_checks = tuple(Check(name=n, status=s, conclusion=k, url="https://ci/1") for n, s, k in checks)


def test_a_failing_check_on_the_merged_target_drafts_one_fix_change_and_cleanup_completes(worktree_with_work, tmp_path):
    clone, wt = worktree_with_work
    gh = FakeGh(pr(head=A, state="closed", merged=True, merge_commit_sha=B, head_branch="owlbear/c2"))
    target_checks(gh, ("test", "completed", "failure"))
    cx = ctx(tmp_path, gh, repo=clone)
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch = "owlbear/c2"
    assert cleanup.target_check(cx, c, gh.pr)[1] is None
    _, result = cleanup.run(cx, c)  # re-entry: the same failure drafts nothing more
    assert result.exit == Exit.DONE, result.reason
    [slug] = cx.store.slugs()
    fix = cx.store.read(slug)
    assert (fix.step.kind, "https://ci/1" in fix.brief.outcome) == (StepKind.SHAPE, True)
    assert [e["fix"] for e in cx.events("c1", "fix-drafted")] == [slug]


def test_a_pause_never_holds_cleanup():
    c = change(StepKind.CLEANUP)
    c.intent.paused_at = NOW
    assert loop.next_step(c, NOW) == c.step


def test_running_target_checks_have_no_deadline_and_a_late_failure_drafts_one_fix(tmp_path):
    gh = FakeGh(pr(head=A, state="closed", merged=True, merge_commit_sha=B))
    target_checks(gh, ("test", "in_progress", None))
    cx = ctx(tmp_path, gh)
    cx.store.root.mkdir()
    c, held = cleanup.target_check(cx, change(StepKind.CLEANUP), gh.pr)
    assert (held.exit, held.waiting, held.reason) == (Exit.PENDING, Waiting.CI, "1 of 1 checks running on main")
    first = held.wake_at - cx.now
    cx.now = NOW + timedelta(seconds=301)
    c, held = cleanup.target_check(cx, c, gh.pr)
    assert (held.exit, held.wake_at - cx.now > first) == (Exit.PENDING, True)  # still running: pending, slower poll
    target_checks(gh, ("test", "completed", "failure"))
    c, held = cleanup.target_check(cx, c, gh.pr)
    assert (held, len(cx.events("c1", "fix-drafted")), len(cx.store.slugs())) == (None, 1, 1)


def test_a_failed_target_check_drafts_its_fix_and_waits_for_the_others(tmp_path):
    gh = FakeGh(pr(head=A, state="closed", merged=True, merge_commit_sha=B))
    target_checks(gh, ("test", "completed", "failure"), ("lint", "in_progress", None))
    cx = ctx(tmp_path, gh)
    cx.store.root.mkdir()
    c, held = cleanup.target_check(cx, change(StepKind.CLEANUP), gh.pr)
    assert (held.exit, len(cx.events("c1", "fix-drafted"))) == (Exit.PENDING, 1)
    c, held = cleanup.target_check(cx, c, gh.pr)
    assert (held.exit, len(cx.store.slugs())) == (Exit.PENDING, 1)  # the same failure drafts once
    target_checks(gh, ("test", "completed", "failure"), ("lint", "completed", "failure"))
    c, held = cleanup.target_check(cx, c, gh.pr)
    assert (held, [e["key"].split(":")[1] for e in cx.events("c1", "fix-drafted")]) == (None, ["test", "lint"])
    assert len(cx.store.slugs()) == 2


def test_never_started_target_checks_wait_within_the_window_then_cleanup_proceeds(tmp_path):
    gh = FakeGh(pr(head=A, state="closed", merged=True, merge_commit_sha=B))
    target_checks(gh)
    cx = ctx(tmp_path, gh)
    c, held = cleanup.target_check(cx, change(StepKind.CLEANUP), gh.pr)
    assert (held.exit, held.reason) == (Exit.PENDING, "waiting up to 5 min for test to start on main")
    cx.now = NOW + timedelta(seconds=301)
    c, held = cleanup.target_check(cx, c, gh.pr)
    assert (held, c.missing) == (None, None)
    assert cx.events("c1", "target-checks-unfinished")[-1] | {"at": 0} == {
        "event": "target-checks-unfinished",
        "at": 0,
        "sha": B,
        "missing": ["test"],
    }


def test_unknown_rules_make_merging_human_assisted(tmp_path, clone):
    gh = FakeGh(pr(head=A))
    p = prof().model_copy(update={"entries": prof().entries | profile.rule_entries(FORBIDDEN)})
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh, p), c)
    assert (result.exit, result.who, result.waiting) == (Exit.PENDING, "you", Waiting.OWNER_ACTION)
    assert "merge PR #7 in GitHub" in result.reason
    assert gh.merges == []


# Preservation: nothing is lost before the worktree is removed


@pytest.fixture
def worktree_with_work(clone, tmp_path):
    git(clone, "switch", "-q", "main")
    wt = tmp_path / "wt"
    git(clone, "worktree", "add", "-q", str(wt), "-b", "owlbear/c2")
    (wt / "kept.txt").write_text("unmerged\n")
    git(wt, "add", "kept.txt")
    git(wt, "commit", "-q", "-m", "unmerged")
    (wt / "a.txt").write_text("edited\n")
    (wt / "staged.txt").write_text("staged\n")
    git(wt, "add", "staged.txt")
    (wt / "new.txt").write_text("untracked\n")
    return clone, wt


@pytest.fixture
def restorable_work(worktree_with_work, tmp_path, request):
    clone, wt = worktree_with_work
    replacement = request.param
    subtree = wt / "tracked"
    subtree.mkdir()
    (subtree / "child.txt").write_text("original subtree content\n")
    git(wt, "add", "tracked/child.txt")
    git(wt, "commit", "-qm", "track subtree", "--", "tracked/child.txt")
    head = git(wt, "rev-parse", "HEAD")
    (subtree / "child.txt").unlink()
    subtree.rmdir()
    if replacement:
        subtree.write_text("replacement file\n")
    git(wt, "mv", "kept.txt", "néw kept.txt")
    (wt / "a.txt").write_text("staged B\n")
    git(wt, "add", "a.txt")
    (wt / "a.txt").write_text("worktree C\n")
    (wt / "run.sh").write_text("#!/bin/sh\n")
    (wt / "run.sh").chmod(0o755)
    for name, target in (("live-link", "a.txt"), ("dangling-link", "missing-target"), ("local-link", "missing-target")):
        (wt / name).symlink_to(target)
    (tmp_path / "ignore").write_text(".env\nlocal-link\nnode_modules/\n")
    git(wt, "config", "core.excludesFile", str(tmp_path / "ignore"))
    (wt / ".env").write_text("OWNER=1\n")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("x\n")
    index = git(wt, "ls-files", "--stage")
    return clone, wt, head, index, replacement


def restore_archive(restored, archive, index):
    with tarfile.open(archive) as tar:
        assert tar.extractfile("index/0/a.txt").read() == b"staged B\n"
        assert tar.extractfile("index/0/tracked/child.txt").read() == b"original subtree content\n"
        assert "files/tracked/child.txt" not in tar.getnames()
        staged = restored.parent / "staged.diff"
        staged.write_bytes(tar.extractfile("staged.diff").read())
        git(restored, "apply", "--index", str(staged))
        assert git(restored, "show", ":a.txt") == "staged B"
        assert git(restored, "ls-files", "--stage") == index
        git(restored, "reset", "-q", "--hard", "HEAD")
        changes = restored.parent / "changes.diff"
        changes.write_bytes(tar.extractfile("changes.diff").read())
        assert b"tracked/child.txt" in changes.read_bytes()
        git(restored, "apply", str(changes))
        for member in tar:
            if not member.name.startswith("files/"):
                continue
            dest = restored / member.name.removeprefix("files/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                if dest.is_symlink():
                    dest.unlink()
                dest.symlink_to(member.linkname)
            else:
                dest.write_bytes(tar.extractfile(member).read())
                dest.chmod(member.mode)
        assert not any("node_modules" in name for name in tar.getnames())


@pytest.mark.parametrize("restorable_work", [False, True], indirect=True)
def test_cleanup_removes_the_worktree_only_after_bundle_and_archive_verify(restorable_work, tmp_path):
    clone, wt, head, index, replacement = restorable_work
    cleanup.inventory(wt, "owlbear/c2", ["origin/main", "absent-ref"])
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.names.pr = "owlbear/c2", None
    _, result = cleanup.run(ctx(tmp_path, FakeGh(pr()), repo=clone), c)
    assert result.exit == Exit.DONE
    assert not wt.exists()
    bundle, archive = result.preserved
    restored = tmp_path / "restored"
    git(tmp_path, "clone", "-q", "-b", "owlbear/c2", bundle, str(restored))
    assert git(restored, "rev-parse", "HEAD") == head
    assert (restored / "kept.txt").read_bytes() == b"unmerged\n"
    assert (restored / "tracked/child.txt").read_bytes() == b"original subtree content\n"
    restore_archive(restored, archive, index)
    for name, contents in {
        "a.txt": b"worktree C\n",
        "new.txt": b"untracked\n",
        "staged.txt": b"staged\n",
        "néw kept.txt": b"unmerged\n",
        "run.sh": b"#!/bin/sh\n",
        ".env": b"OWNER=1\n",
    }.items():
        assert (restored / name).read_bytes() == contents
    assert not (restored / "kept.txt").exists()
    assert not (restored / "tracked/child.txt").exists()
    if replacement:
        assert (restored / "tracked").read_bytes() == b"replacement file\n"
    else:
        assert not (restored / "tracked").exists()
    assert (restored / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (restored / "live-link").readlink().as_posix() == "a.txt"
    for name in ("dangling-link", "local-link"):
        assert (restored / name).readlink().as_posix() == "missing-target"
        assert not (restored / name).exists()


@pytest.mark.parametrize("how", ["worktree", "index", "chained"])
def test_the_inventory_lists_a_renamed_file_by_its_real_names_once(worktree_with_work, how):
    _clone, wt = worktree_with_work
    first = {"worktree": " R ", "index": "R  ", "chained": "R  "}[how]
    if how == "worktree":
        (wt / "kept.txt").rename(wt / "néw kept.txt")
        git(wt, "add", "-N", "néw kept.txt")  # " R new\0old": a rename in the worktree column (#744)
    else:
        git(wt, "mv", "kept.txt", "néw kept.txt")
    if how == "chained":
        (wt / "néw kept.txt").rename(wt / "third.txt")
        git(wt, "add", "-N", "third.txt")
    assert f"{first}néw kept.txt\0kept.txt\0" in worktree.git(wt, "status", "--porcelain=v1", "-z")
    inv = cleanup.inventory(wt, "owlbear/c2", ["origin/main"])
    renamed = ["néw kept.txt", "third.txt"] if how == "chained" else ["néw kept.txt"]
    assert sorted(inv.dirty) == sorted(["a.txt", "new.txt", "staged.txt", *renamed])  # the source is in the diff


def test_cleanup_removes_the_change_s_read_only_worktree_with_its_own(worktree_with_work, tmp_path):
    clone, wt = worktree_with_work
    cx = ctx(tmp_path, FakeGh(pr()), repo=clone)
    copy = disposable.prepare(wt, cx.store, "c1")
    (copy.path / "note.txt").write_text("a reviewer's scratch\n")
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.names.pr = "owlbear/c2", None
    _, result = cleanup.run(cx, c)
    assert (result.exit, wt.exists(), copy.path.exists()) == (Exit.DONE, False, False)
    assert str(copy.path) not in git(clone, "worktree", "list")
    assert not any("note.txt" in p for p in result.preserved)


@pytest.mark.parametrize("step", ["inventory", "preserve"])
def test_failed_preservation_stops_and_leaves_the_worktree_untouched(
    worktree_with_work, tmp_path, monkeypatch, whole_error, step
):
    """#971: Git's whole refusal (its stderr and notes) is the stop's reason, at either stage."""
    clone, wt = worktree_with_work
    refused = subprocess.CalledProcessError(128, ["git", "status"], stderr=f"{whole_error}\n")
    refused.add_note("NOTE-MARK")

    def broken(*_args):
        raise refused

    monkeypatch.setattr(cleanup, step, broken)
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.names.pr = "owlbear/c2", None
    _, result = cleanup.run(ctx(tmp_path, FakeGh(pr()), repo=clone), c)
    said = (
        f"CalledProcessError: Command '['git', 'status']' returned non-zero exit status 128.\n{whole_error}\nNOTE-MARK"
    )
    reason = f"could not {'inventory' if step == 'inventory' else 'save'} {wt}: {said}"
    assert (result.exit, result.reason, result.stop.reason) == (Exit.STOP, reason, reason)
    assert result.stop.action.startswith(f"Copy or delete {wt}")
    assert (wt / "new.txt").read_text() == "untracked\n"
    assert (wt / "kept.txt").exists()


def test_ignored_files_are_archived_unless_regenerable_and_large_ones_keep_the_worktree(
    worktree_with_work, tmp_path, monkeypatch
):
    clone, wt = worktree_with_work
    git(wt, "config", "core.excludesFile", str(tmp_path / "ignore"))
    (tmp_path / "ignore").write_text(".env\nnode_modules/\n.cache/\n")
    (wt / ".env").write_text("SECRET=1\n")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("x\n")
    cache = wt / ".cache/uv/sdists-v10"
    cache.mkdir(parents=True)
    for name in (".git", ".gitignore"):
        (cache / name).touch()
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.names.pr = "owlbear/c2", None
    monkeypatch.setattr(cleanup, "LARGE", 1)
    _, kept = cleanup.run(ctx(tmp_path, FakeGh(pr()), repo=clone), c)
    assert (kept.exit, "workspace kept" in kept.reason, wt.exists()) == (Exit.DONE, True, True)
    monkeypatch.setattr(cleanup, "LARGE", 50 * 1024 * 1024)
    _, result = cleanup.run(ctx(tmp_path, FakeGh(pr()), repo=clone), c)
    assert (result.exit, wt.exists()) == (Exit.DONE, False)
    with tarfile.open(result.preserved[-1]) as tar:
        assert tar.extractfile("files/.env").read() == b"SECRET=1\n"
        for name in (".git", ".gitignore"):
            marker = tar.getmember(f"files/.cache/uv/sdists-v10/{name}")
            assert marker.isreg()
            assert tar.extractfile(marker).read() == b""
        assert not any("node_modules" in n for n in tar.getnames())


def make_nested_repo(where):
    where.mkdir(parents=True)
    git(where, "init", "-q")
    (where / "unique.txt").write_text("only here\n")
    git(where, "add", "unique.txt")
    git(where, "-c", "user.name=Owlbear", "-c", "user.email=owlbear@example.test", "commit", "-q", "-m", "unique")
    return git(where, "rev-parse", "HEAD")


@pytest.mark.parametrize("ignored", [False, True])
def test_a_nested_repository_stops_the_cleanup_and_keeps_its_unique_work(worktree_with_work, tmp_path, ignored):
    clone, wt = worktree_with_work
    if ignored:
        (tmp_path / "ignore").write_text("vendor/\n")
        git(wt, "config", "core.excludesFile", str(tmp_path / "ignore"))
    nested = wt / "vendor" / "lib"
    head = make_nested_repo(nested)
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.names.pr = "owlbear/c2", None
    _, result = cleanup.run(ctx(tmp_path, FakeGh(pr()), repo=clone), c)
    assert (result.exit, wt.exists()) == (Exit.STOP, True)
    assert result.stop.action.startswith(f"Copy or delete {wt}")
    assert "vendor" in result.reason
    assert (wt / "new.txt").read_text() == "untracked\n"
    assert (git(nested, "rev-parse", "HEAD"), (nested / "unique.txt").read_text()) == (head, "only here\n")


def test_an_entry_that_cannot_be_kept_is_refused_before_anything_is_written(worktree_with_work, tmp_path):
    _, wt = worktree_with_work
    os.mkfifo(wt / "pipe")
    dest = tmp_path / "kept"
    with pytest.raises(cleanup.PreservationError):
        cleanup.preserve(wt, "owlbear/c2", cleanup.Inventory((), ("pipe",)), dest, "fifo")
    assert not dest.exists()
    git(wt, "checkout", "-q", "--detach")
    with pytest.raises(cleanup.PreservationError):
        cleanup.inventory(wt, "owlbear/c2", ["origin/main"])


def test_preservation_never_reads_through_a_link_in_a_dirty_paths_parent(worktree_with_work, tmp_path):
    _, wt = worktree_with_work
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "only-outside.txt").write_text("not part of the worktree\n")
    (wt / "linked").symlink_to(outside, target_is_directory=True)
    dest = tmp_path / "kept"
    with pytest.raises(OSError, match=r"Not a directory|Too many levels"):
        cleanup.preserve(wt, "owlbear/c2", cleanup.Inventory((), ("linked/only-outside.txt",)), dest, "linked")
    assert not dest.exists()
    assert (outside / "only-outside.txt").read_text() == "not part of the worktree\n"


# CI detection from workflow files


@pytest.mark.parametrize(
    ("text", "events"),
    [
        ("on: pull_request", {"pull_request"}),
        ("on: [push, pull_request]", {"push", "pull_request"}),
        ("on:\n  pull_request_target:\n    types: [opened]\n  push:\n", {"pull_request_target", "push"}),
        ("'on': merge_group", {"merge_group"}),
    ],
)
def test_workflow_triggers_parse_in_every_form(text, events):
    assert profile.workflow(text).events == frozenset(events)


def test_unresolved_triggers_or_check_names_stay_unknown_never_no_ci():
    flows = {
        "ci.yml": profile.workflow("on: [push, pull_request]\njobs:\n  test:\n    name: Unit tests\n  lint: {}\n"),
        "queue.yml": profile.workflow("on: merge_group\njobs:\n  e2e: {}\n"),
        "push.yml": profile.workflow("on: push\njobs:\n  deploy: {}\n"),
        "release.yml": profile.workflow(
            "on:\n  pull_request_target:\n    types: [labeled]\njobs:\n  release: {name: Release}\n"
        ),
        "mixed.yml": profile.workflow("on: [pull_request, pull_request_target]\njobs:\n  audit: {}\n"),
    }
    e = profile.ci_entries(flows)
    assert (e[profile.WORKFLOWS].value, e[profile.DECLARED].value) == (
        "ci.yml, queue.yml, release.yml, mixed.yml", "Unit tests, lint, audit"
    )  # fmt: skip
    assert e[profile.DECLARED].state == "known"
    flows["matrix.yml"] = profile.workflow("on: pull_request\njobs:\n  t:\n    strategy: {matrix: {os: [a, b]}}\n")
    flows["bad.yml"] = profile.workflow("on: [unclosed")
    assert profile.workflow("on: push\nenv:\n  RELEASE_TAG: 2026-02-30\njobs:\n  a: {}\n") == flows["bad.yml"]
    e = profile.ci_entries(flows)
    assert (e[profile.WORKFLOWS].state, e[profile.DECLARED].state) == ("unknown", "unknown")
    assert "matrix.yml" in e[profile.DECLARED].evidence


# Integration triggers


def test_a_moved_target_integrates_before_merging_whatever_github_reports(tmp_path, clone):
    git(clone, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(clone, "reset", "-q", "--hard", "HEAD~1")
    gh = FakeGh(pr(head=A))
    c = loop.fold(change(worktree=str(clone)), [ConsentItem(at=NOW, head=A)], NOW)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert (result.back_to, result.cause, result.fix_task.origin) == (
        StepKind.BUILD,
        None,
        "integration",
    )
    assert gh.merges == []


def test_a_builder_needing_target_work_integrates_then_resumes_its_task(clone):
    git(clone, "switch", "-q", "main")
    git(clone, "commit", "-q", "--allow-empty", "-m", "required target work")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(clone, "switch", "-q", "owlbear/c1")
    c = change(StepKind.BUILD, worktree=str(clone))
    c.step.task = "t1"
    c = loop.apply(c, engine.needs_target(c, clone, "greet() exists only on main", NOW, Writer.rule(clone)), NOW)
    assert (c.step.task, c.plan.tasks[-1].origin) == ("t2", "integration")
    assert "greet() exists only on main" in c.plan.tasks[-1].detail
    c = loop.apply(c, loop.StepResult(exit=Exit.DONE), NOW)  # its build; the task's next round reviews the merge
    assert (c.step.kind, c.step.task, c.plan.tasks[-1].done) == (StepKind.BUILD, "t1", True)


def test_a_target_premise_from_a_session_whose_processes_remain_is_never_acted_on(tmp_path, clone, monkeypatch):
    cx = ctx(tmp_path, FakeGh(pr(head=A)))
    c = change(StepKind.BUILD, worktree=str(clone))
    c.step.task = "t1"
    cx.store.write(cx.lock, c)
    premise, _ = tool_schema.parse(
        tools.WrongPremise, {"stage": "target", "reason": "greet() exists only on main", "evidence": ["main"]}
    )

    async def build(cfg):
        return Run(cfg.session_id, "premise", premise, termination=processes.Termination(confirmed=False, unknown=(7,)))

    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: clone)
    monkeypatch.setattr(runner.sdk_adapter, "run", build)
    runner._agent(cx.store, cx.lock, cx.store.read("c1"), clone)  # noqa: SLF001
    after = cx.store.read("c1")
    assert (after.outcome.exit, [t.id for t in after.plan.tasks]) == (Exit.STOP, ["t1"])


@pytest.fixture
def integration_collision_setup(tmp_path, clone):
    (clone / "src").mkdir()
    (clone / "src/app.py").write_text("mine\n")
    git(clone, "add", "src/app.py")
    git(clone, "commit", "-q", "-m", "mine")
    mine = git(clone, "rev-parse", "HEAD")
    git(clone, "switch", "-q", "main")
    (clone / "src").mkdir(exist_ok=True)
    (clone / "src/app.py").write_text("theirs\n")
    git(clone, "add", "src/app.py")
    git(clone, "commit", "-q", "-m", "theirs")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(clone, "switch", "-q", "owlbear/c1")
    store, lock = Store(tmp_path / "store"), Lock("c1")
    c = change(StepKind.MERGE, worktree=str(clone))
    c.plan.tasks[0].done = True
    c = loop.apply(c, engine.integrate(c, StepKind.MERGE, "origin/main"), NOW)
    tid = c.step.task
    assert (c.step.kind, tid, c.plan.tasks[-1].origin) == (StepKind.BUILD, "t2", "integration")
    store.write(lock, c)
    return clone, mine, store, lock, tid


@pytest.mark.parametrize("lose_base", [False, True], ids=["base-present", "base-missing"])
def test_an_integration_build_collision_asks_the_owner_once_across_a_restart_then_continues(
    tmp_path, integration_collision_setup, monkeypatch, lose_base
):
    clone, mine, store, lock, tid = integration_collision_setup
    report = {"this": "The page shows an empty chart.", "other": "The page hides the chart."}
    built = tools.MergedResult(summary="s", checks=[], merge=report)
    runs = []

    async def build(cfg):
        assert cfg.submit is tools.MERGED  # a merge task's result carries its report
        if not runs:
            with pytest.raises(subprocess.CalledProcessError):
                git(clone, "merge", "-q", "--no-edit", "origin/main")
            (clone / "src/app.py").write_text("both\n")
            git(clone, "add", "src/app.py")
            git(clone, "commit", "-q", "-m", "merge origin/main")
        runs.append(cfg.session_id)
        head = git(clone, "rev-parse", "HEAD")
        return Run(cfg.session_id, "result", built, head=head, termination=processes.Termination(confirmed=True))

    real, died = runner.overlap.integrated, []

    def dies_once(*args):
        if not died:
            died.append(True)
            raise Interrupted
        return real(*args)

    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: clone)
    monkeypatch.setattr(runner.sdk_adapter, "run", build)
    monkeypatch.setattr(runner.overlap, "integrated", dies_once)
    with pytest.raises(Interrupted):
        runner._agent(store, lock, store.read("c1"), clone)  # noqa: SLF001
    paused = store.read("c1")
    base = next(t.base for t in paused.plan.tasks if t.id == tid)
    assert (paused.step.kind, base, paused.questions) == (StepKind.BUILD, mine, [])
    if lose_base:
        paused.plan.tasks[-1].base = None
        store.write(lock, paused)
    restarted = Store(tmp_path / "store")
    runner._agent(restarted, Lock("c1"), restarted.read("c1"), clone)  # noqa: SLF001
    asked = restarted.read("c1")
    if lose_base:
        assert asked.outcome.exit == Exit.STOP
        assert "start head" in asked.stop.reason
        assert len(runs) == 1
        return
    q = loop.open_question(asked)
    assert (len(asked.questions), q.step) == (1, StepKind.BUILD)
    assert [(o.id, o.next) for o in q.options] == [
        ("keep", StepKind.BUILD),
        ("adopt", StepKind.BUILD),
        ("pause", "pause"),
    ]
    assert q.subject == "product"
    assert [o.label for o in q.options[:2]] == [
        "Yes: The page shows an empty chart.",
        "No, the merged-in work's: The page hides the chart.",
    ]
    answered, step = loop.schedule(asked, [AnswerItem(at=NOW, question=q.id, option="keep")], NOW)
    assert (step.kind, step.task) == (StepKind.BUILD, tid)
    restarted.write(Lock("c1"), answered)
    runner._agent(restarted, Lock("c1"), restarted.read("c1"), clone)  # noqa: SLF001
    after = restarted.read("c1")
    assert (len(after.questions), after.step.kind) == (1, StepKind.REVIEW)
    assert [t.id for t in after.plan.tasks] == ["t1", "t2"]


@pytest.mark.parametrize("option", ["retry", "accept"])
@pytest.mark.parametrize("evidence", ["spans", "built_by"])
def test_owner_usage_continuation_cannot_replace_a_missing_integration_base(
    integration_collision_setup, monkeypatch, option, evidence
):
    clone, mine, store, lock, tid = integration_collision_setup
    with pytest.raises(subprocess.CalledProcessError):
        git(clone, "merge", "-q", "--no-edit", "origin/main")
    (clone / "src/app.py").write_text("both\n")
    git(clone, "add", "src/app.py")
    git(clone, "commit", "-q", "-m", "integration completed before continuation")
    head = git(clone, "rev-parse", "HEAD")
    c = store.read("c1")
    task = c.plan.tasks[-1]
    task.base = None
    if evidence == "spans":
        task.spans = [f"{mine}..{head}"]
    else:
        task.built_by = "prior-integration"
    c.step.session, c.step.started_at = "prior-integration", NOW
    held_run = Run("prior-integration", "result", usage_unread="metrics unavailable", head=head)
    c = loop.apply(c, session_result.usage_gate(held_run, StepKind.BUILD, accept=True), NOW)
    q = loop.open_question(c)
    shaped(q, "metrics unavailable", "without the model check")
    c, step = loop.schedule(c, [AnswerItem(at=NOW, question=q.id, option=option)], NOW)
    assert (step.kind, step.task, step.session, step.started_at) == (StepKind.BUILD, tid, None, None)
    store.write(lock, c)
    calls = []

    async def forbidden(_cfg):
        calls.append(True)
        pytest.fail("A continuation with missing integration provenance must not start an SDK session")

    monkeypatch.setattr(runner.worktree, "ensure", lambda *_: clone)
    monkeypatch.setattr(runner.sdk_adapter, "run", forbidden)

    runner._agent(store, lock, store.read("c1"), clone)  # noqa: SLF001

    stopped = store.read("c1")
    assert stopped.outcome.exit == Exit.STOP
    assert "start head" in stopped.stop.reason
    assert stopped.plan.tasks[-1].base is None
    assert calls == []


def commit(cwd, name):
    (cwd / name).write_text(f"{name}\n")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)


def test_a_task_is_measured_from_its_own_start_without_merged_target_paths(clone):
    commit(clone, "b.txt")
    since = worktree.head(clone)
    git(clone, "switch", "-q", "main")
    commit(clone, "d.txt")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "switch", "-q", "owlbear/c1")
    commit(clone, "c.txt")
    git(clone, "merge", "-q", "--no-edit", "origin/main")
    assert (worktree.observe(clone, "main", since).changed, worktree.observe(clone, "main").changed) == (
        ("c.txt",),
        ("b.txt", "c.txt"),
    )


def test_findings_beyond_one_tasks_detail_limit_are_kept_whole_across_repair_tasks(clone):
    findings = [
        {"place": f"a.txt:{i}", "problem": "AC-1: " + "p" * 400, "fix": "f" * 400, "case": f"check: test_{i}"}
        for i in range(10)
    ]
    note = "The helper name is similar to another helper, so the caller is useful context."
    review_, _ = tool_schema.parse(
        tools.CaseReviewResult, {"verdict": "fix", "findings": findings, "covered_paths": ["a.txt"], "notes": [note]}
    )
    c = change(StepKind.REVIEW)
    c.step.task = "t1"
    run = Run("s", "result", review_, head=worktree.head(clone))
    r = review.recorded(c, None, run, clone, loop.StepResult(exit=Exit.RETRY, reason="cut"))
    lines = review.lines(review_)
    assert (len("\n".join(lines)) > 4000, r.review.findings) == (True, lines)  # the record keeps every finding
    tasks = [r.fix_task, *r.more_fixes]
    assert len(tasks) == 3
    assert all(len(t.detail) <= 4000 for t in tasks)
    assert "\n".join(t.detail for t in tasks).splitlines() == lines  # none lost, none cut
    assert note not in "\n".join(t.detail for t in tasks)
    assert c.review_notes == [ReviewNote(stage="review", task="t1", text=note)]
    later = Task(id="later", title="later plan work")
    c.plan.tasks.append(later)
    c = loop.apply(c, r, NOW)
    assert c.step.task == tasks[0].id
    tasks = c.plan.tasks[-len(tasks) :]
    assert {task.fixes for task in tasks} == {"t1"}
    root, steps = c.plan.tasks[0].id, []
    c.step = Step(kind=StepKind.REVIEW, task=c.step.task)
    for _ in tasks:
        c = loop.apply(c, loop.StepResult(exit=Exit.DONE, reason="pass"), NOW)
        steps.append((c.step.task, next(task for task in c.plan.tasks if task.id == root).done))
        c.step = Step(kind=StepKind.REVIEW, task=c.step.task)
    assert steps == [(tasks[1].id, False), (tasks[2].id, False), (later.id, True)]


# Reopen and the pre-push hook


@pytest.mark.parametrize(("push", "account"), [("yes", False), ("no", True), ("no", False)])
def test_reopen_reopens_the_pr_when_permitted_else_stops(tmp_path, clone, push, account):
    """A detected no is asked again of the project's account, which the setting may have changed (TD-402)."""
    head, entries = ci_head(clone, "test")
    gh = FakeGh(pr(head=head, state="closed"))
    gh.can_push = account
    c, _ = loop.schedule(change(StepKind.FOLLOW, worktree=str(clone)), [], NOW, "closed")
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question="q1", option="reopen")], NOW, "closed")
    pushing = {profile.PUSH: ProfileEntry(state="known", value=push)}
    c, result = follow.run(ctx(tmp_path, gh, prof(**entries, **pushing)), c)
    if push == "yes" or account:
        assert (result.exit, gh.reopened, bool(c.questions[0].effect_observed_at)) == (Exit.DONE, [7], True)
    else:
        assert (result.exit, gh.reopened, c.questions[0].effect_observed_at) == (Exit.STOP, [], None)
        assert result.question is None  # Delivery's own problem: never a question (#1168)
        assert result.reason.startswith("Delivery could not reopen pull request #7. Reopen it on GitHub")


def test_a_refused_reopen_is_logged_with_its_whole_error(tmp_path, clone, whole_error):
    """#895: GitHub's whole refusal reaches the reopen event and the stop that tells the owner to reopen it."""
    head, entries = ci_head(clone, "test")

    class Refusing(FakeGh):
        def reopen_pull_request(self, _repo, _number):
            refused = ProviderError(FailureCode.CONFLICT, "reopen_pull_request", whole_error, retry_safe=True)
            refused.add_note("NOTE-MARK")
            raise refused

    gh = Refusing(pr(head=head, state="closed"))
    c, _ = loop.schedule(change(StepKind.FOLLOW, worktree=str(clone)), [], NOW, "closed")
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question="q1", option="reopen")], NOW, "closed")
    on = ctx(tmp_path, gh, prof(**entries, **{profile.PUSH: ProfileEntry(state="known", value="yes")}))
    c, result = follow.run(on, c)
    (event,) = [e for e in on.store.events("c1") if e.get("event") == "reopen"]
    said = f"ProviderError: reopen_pull_request: {whole_error}\nNOTE-MARK"
    assert (result.exit, event["error"], result.reason.endswith(f"Details: {said}")) == (Exit.STOP, said, True)
    c = loop.apply(c, result, NOW)
    c, _ = loop.schedule(c, [Recovery(at=NOW, action=c.stop.action, stop_at=c.stop.at)], NOW)
    assert follow.run(on, c)[1].exit == Exit.STOP  # the rerun tries the reopen again, still on the owner's answer


def test_a_silent_rejecting_pre_push_hook_becomes_a_builder_fix_after_readback(clone):
    hook = clone / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    result = publish.push(clone, change(StepKind.PUBLISH), git(clone, "rev-parse", "HEAD"), Access.LOCAL)
    assert (result.back_to, result.cause) == (StepKind.BUILD, "commit-policy:publish:pre-push")
    assert read_remote_ref(clone, "origin", "refs/heads/owlbear/c1", access=Access.LOCAL) is None
    assert not publish.hook_rejected(128, b"fatal: Could not read from remote repository.", hook=True)
    assert not publish.hook_rejected(1, b" ! [remote rejected] main (protected branch)", hook=True)


# TD-226: merging through a merge queue, with a provider fake shaped by the live proof (TD-279)

QUEUED = Rules(
    state="known",
    evidence="rules merge_queue",
    types=("merge_queue",),
    queue_required=True,
    queue_method=MergeMethod.MERGE,
)
GROUP = "c" * 40
ADDED = QueueEvent(id="ATMQE_1", kind="added", at=NOW, actor="maba-pag")


def removal(reason, rid="RFMQE_1", actor="github-merge-queue", before=GROUP):
    return QueueEvent(id=rid, kind="removed", at=NOW + timedelta(minutes=1), actor=actor, reason=reason, before=before)


def entry(state="QUEUED", position=1, group=None):
    return QueueEntry(state=state, position=position, group_sha=group, enqueued_at=NOW)


class QueueGh(FakeGh):
    """The provider fake with a merge queue; ``state`` is what each read returns."""

    def __init__(self, current):
        super().__init__(current)
        self.state = QueueState(merged=False, open=True, head_sha=current.head_sha)
        self.enqueued, self.dequeued, self.answer = [], [], EnqueueResult(status=EnqueueStatus.ENQUEUED)
        self.runs, self.dequeue_fails, self.ordered = (), False, False

    def read_rules(self, _repo, _branch):
        return QUEUED

    def read_queue(self, _repo, _number):
        s = self.state
        if self.ordered or not (s.added and s.removed):
            return s
        return s.model_copy(update={"removed_last": s.removed.at >= s.added.at})  # timeline order follows time here

    def enqueue(self, _pull, head):
        self.enqueued.append(head)
        if self.answer.status == EnqueueStatus.ENQUEUED:
            self.state = self.state.model_copy(update={"entry": entry(), "added": ADDED})
            return self.answer.model_copy(update={"queued_at": NOW})
        return self.answer

    def dequeue(self, pull):
        if self.dequeue_fails:
            raise ProviderError(FailureCode.UNAVAILABLE, "dequeue", "down", retry_safe=True)
        self.dequeued.append(pull.number)
        self.state = self.state.model_copy(update={"entry": None, "removed": removal("manual", "RFMQE_9", "maba-pag")})

    def group_runs(self, _repo, sha):
        return tuple(r for r in self.runs if r.head_sha == sha)

    def group_log(self, _repo, run_id, _lines=40):
        return f"##[error]run {run_id} failed in the group"


def qprof():
    return profile.confirm(prof(**profile.rule_entries(QUEUED)), profile.RULES, "merge_queue", NOW)


def queue_step(tmp_path, gh, c):
    cx = ctx(tmp_path, gh, qprof())
    cx.store.root.mkdir(exist_ok=True)
    return merge.run(cx, c)


def queued_change(clone, **fields):
    c = change(worktree=str(clone), **fields)
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    return c


@pytest.mark.parametrize("arrival", ["enqueue", "adopt", "under-lock"])
def test_a_passing_gate_enqueues_the_exact_head_once_and_never_merges_directly(tmp_path, clone, arrival):
    gh = QueueGh(pr(head=A))
    if arrival == "adopt":
        gh.state = gh.state.model_copy(update={"entry": entry("AWAITING_CHECKS", group=GROUP), "added": ADDED})
    elif arrival == "under-lock":
        reads = iter([gh.state, gh.state.model_copy(update={"entry": entry(), "added": ADDED})])
        gh.read_queue = lambda _repo, _number: next(reads)
    c, result = queue_step(tmp_path, gh, change(worktree=str(clone)))
    assert (result.exit, result.waiting, gh.merges) == (Exit.PENDING, Waiting.GITHUB, [])
    assert (gh.enqueued, c.queue.head, c.queue.settled) == ([A] if arrival == "enqueue" else [], A, True)
    if arrival == "enqueue":
        assert result.reason == "PR #7 added to the merge queue"
        c, result = queue_step(tmp_path, gh, c)
        assert (result.reason, gh.enqueued) == ("PR #7 in the merge queue: position 1, queued", [A])
    else:
        assert c.queue.adopted
        if arrival == "adopt":
            assert result.reason == "PR #7 in the merge queue: position 1, awaiting checks"
    gh.pr = pr(head=A, merged=True, state="closed", merge_commit_sha=B)
    gh.state = QueueState(merged=True, open=False, head_sha=A, added=ADDED, removed=removal("merged"))
    gh.read_queue = lambda _repo, _number: gh.state
    c, result = queue_step(tmp_path, gh, c)
    assert (result.exit, c.queue, gh.merges) == (Exit.DONE, None, [])


def test_an_already_queued_refusal_settles_and_a_stale_head_retries(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    already = "GitHub refused it:\nPull request is already in the queue\nnothing was changed"
    gh.answer = EnqueueResult(status=EnqueueStatus.REFUSED, message=already)
    c, result = queue_step(tmp_path, gh, change(worktree=str(clone)))
    assert (result.exit, c.queue.settled) == (Exit.PENDING, True)
    stale = "GitHub refused it:\nFailed to add PR #7: expected head oid does not match the current head oid\nretry"
    gh.answer = EnqueueResult(status=EnqueueStatus.REFUSED, message=stale)
    c, result = queue_step(tmp_path, gh, change(worktree=str(clone)))
    assert (result.exit, result.cause, c.queue) == (Exit.RETRY, "conflict:merge:head", None)


@pytest.mark.parametrize("case", ["timeout", "stderr", "unreadable", "unreadable, exit 0", "refused"])
def test_an_enqueue_without_a_known_result_keeps_what_github_said_whole(tmp_path, clone, whole_error, case):
    """#921: a lost, unreadable or refused enqueue reaches its event whole, and a refusal the owner's question."""
    sent = []
    cases = gh_cases(whole_error, sent) | {
        "refused": (answered(0, json.dumps({"errors": [{"message": whole_error}]}).encode()), lambda: whole_error),
    }
    runner, said = cases[case]
    gh = QueueGh(pr(head=A))
    gh.enqueue = GhProvider(tmp_path, writer=None, runner=runner).enqueue
    _, result = queue_step(tmp_path, gh, change(worktree=str(clone)))
    (event,) = [e for e in Store(tmp_path / "store").events("c1") if e.get("event") == "merge-enqueue"]
    status = EnqueueStatus.REFUSED if case == "refused" else EnqueueStatus.UNKNOWN
    assert (event["status"], event["message"]) == (status, said())
    if case == "refused":
        assert result.reason == f"add PR #7 to the merge queue in GitHub: {whole_error}"


@pytest.mark.parametrize("status", [EnqueueStatus.UNKNOWN, EnqueueStatus.ENQUEUED])
def test_an_attempt_without_evidence_is_never_sent_again_and_then_asks(tmp_path, clone, status):
    gh = QueueGh(pr(head=A))
    gh.answer = EnqueueResult(status=status)
    c, _ = queue_step(tmp_path, gh, change(worktree=str(clone)))
    gh.state = QueueState(merged=False, open=True, head_sha=A)  # GitHub shows nothing of it
    for _ in range(queue.QUIET - 1):
        c, result = queue_step(tmp_path, gh, c)
        assert (result.exit, result.waiting) == (Exit.PENDING, Waiting.GITHUB)
    c, result = queue_step(tmp_path, gh, c)
    assert (result.exit, result.cause, gh.enqueued) == (Exit.ASK, queue.UNSEEN, [A])
    shaped(result.question, "GitHub refuses the second, so nothing merges twice")
    c = loop.apply(c, result, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="again")], NOW)
    gh.answer = EnqueueResult(status=EnqueueStatus.ENQUEUED)
    c, result = queue_step(tmp_path, gh, c)
    assert (gh.enqueued, result.reason) == ([A, A], "PR #7 added to the merge queue")


def test_a_gate_failing_while_queued_takes_the_pr_out_before_routing(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED})
    c, result = queue_step(tmp_path, gh, queued_change(clone, reviews=[]))  # no valid final review of the head
    assert (result.exit, result.back_to, gh.dequeued) == (Exit.BACK, StepKind.PUBLISH, [7])
    assert (c.queue, c.queue_seen) == (None, "RFMQE_9")


@pytest.mark.parametrize(
    ("diagnostics", "owner_again"), [("readable", False), ("unreadable", False), ("readable", True)]
)
def test_failed_group_checks_become_one_fix_task_from_that_group_handled_once(
    tmp_path, clone, diagnostics, owner_again
):
    gh = QueueGh(pr(head=A))
    run = {"branch": "gh-readonly-queue/main/pr-7-x", "status": "completed", "conclusion": "failure", "updated_at": NOW}
    gh.runs = (
        GroupRun(id=41, name="Python", head_sha=GROUP, **run),
        GroupRun(id=43, name="Static", head_sha=GROUP, **run),
        GroupRun(id=42, head_sha="d" * 40, **run),
    )
    if diagnostics == "unreadable":
        gh.group_runs = lambda _repo, _sha: (_ for _ in ()).throw(
            ProviderError(FailureCode.UNAVAILABLE, "runs", "x", retry_safe=True)
        )
    gh.state = gh.state.model_copy(update={"added": ADDED, "removed": removal("failed_checks")})
    c = queued_change(clone)
    if owner_again:
        asked = Question(id="q1", step=StepKind.MERGE, text="no trace", cause=queue.UNSEEN, options=[queue.AGAIN])
        asked.answer = Answer(option="again", at=NOW)
        c.questions.append(asked)
    c, result = queue_step(tmp_path, gh, c)
    assert (result.exit, result.back_to, c.queue, c.queue_seen) == (Exit.BACK, StepKind.BUILD, None, "RFMQE_1")
    assert gh.enqueued == []
    if diagnostics == "readable":
        assert "run 41 failed in the group" in result.fix_task.detail
        assert "run 42" not in result.fix_task.detail
        assert (result.score.failing, result.score.findings) == (2, ["Python", "Static"])
    else:
        assert "could not be read" in result.fix_task.detail
    c.queue = QueueClaim(head=A, at=NOW, settled=True)  # a later attempt never handles that removal again
    gh.state = gh.state.model_copy(update={"entry": entry()})
    _, result = queue_step(tmp_path, gh, c)
    assert result.exit == Exit.PENDING


@pytest.mark.parametrize(
    ("reason", "actor", "cause"),
    [
        ("checks_timed_out", "github-merge-queue", queue.TIMED_OUT),
        ("manual", "maba-pag", queue.REMOVED),
        ("something_new", "github-merge-queue", queue.REMOVED),
    ],
)
def test_other_removals_stop_or_ask_and_are_never_enqueued_again_on_their_own(tmp_path, clone, reason, actor, cause):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"added": ADDED, "removed": removal(reason, actor=actor)})
    _, result = queue_step(tmp_path, gh, queued_change(clone))
    assert (result.cause, gh.enqueued) == (cause, [])
    if cause == queue.TIMED_OUT:  # Delivery's own problem: a stop, never a question (#1168)
        assert (result.exit, result.question, result.stop.action) == (Exit.STOP, None, "Run the step again")
        return
    assert (result.exit, result.question.subject) == (Exit.ASK, "reserved")
    assert [o.id for o in result.question.options] == ["again", "pause"]
    assert result.question.text.endswith("Put it back in the queue so it merges?")
    shaped(result.question, f"taken out of the merge queue by {actor}")


def test_a_removal_before_any_attempt_is_not_handled(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"added": ADDED, "removed": removal("manual", actor="maba-pag")})
    c, result = queue_step(tmp_path, gh, change(worktree=str(clone)))
    assert (result.reason, c.queue_seen, gh.enqueued) == ("PR #7 added to the merge queue", "RFMQE_1", [A])


def test_the_gate_lets_the_queue_merge_with_its_own_method_and_ignores_blocked():
    blocked = pr(head=A, merge_state="blocked")
    args = {
        "target": "main",
        "ci": CiState(),
        "rules_confirmed": True,
        "can_push": True,
        "methods": (MergeMethod.MERGE,),
    }
    queued = merge_offer.decide(blocked, rules=QUEUED, method=MergeMethod.SQUASH, **args)
    direct = merge_offer.decide(blocked, rules=Rules(state="known", evidence="x"), method=MergeMethod.MERGE, **args)
    assert (queued.action, direct.block) == ("merge", merge_offer.Block.PROTECTION)


def test_restart_is_refused_for_a_direct_merge_in_flight_but_not_while_queued():
    c = change(consent=MergeConsent(head=A, at=NOW), loops={"final": RoundLoop(subject="final", policy=RoundPolicy())})
    assert round_flow.restartable(c) == "a merge is under way"
    c.queue = QueueClaim(head=A, at=NOW, settled=True)
    assert round_flow.restartable(c) == ""


def fold_store(tmp_path, monkeypatch, gh, c):
    store = Store(tmp_path / "s")
    store.root.mkdir()
    store.write_profile(qprof())
    with store.lock("c1") as lock:
        store.write(lock, c)
    monkeypatch.setattr(profile, "provider", lambda _p, _r, _w: gh)
    store.put_inbox("c1", IntentItem(at=NOW, intent="pause"))
    return store


def fold_pause(store, tmp_path):
    with store.lock("c1") as lock:
        folded, _ = store.fold(lock, "c1", NOW, leave=queue.barrier(store, tmp_path))
    return folded


def test_a_pause_takes_the_queued_pr_out_before_it_folds(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED})
    c = change()
    c.queue = QueueClaim(head=A, at=NOW, settled=True)
    folded = fold_pause(fold_store(tmp_path, monkeypatch, gh, c), tmp_path)
    assert (folded.intent.paused_at, folded.queue, folded.queue_seen, gh.dequeued) == (NOW, None, "RFMQE_9", [7])


def test_a_failed_dequeue_keeps_the_pause_waiting_and_unacknowledged(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED})
    gh.dequeue_fails = True
    store = fold_store(tmp_path, monkeypatch, gh, change())  # a person's entry: no claim of Delivery's
    assert fold_pause(store, tmp_path).intent.paused_at is None
    with store.db.read() as db:
        assert db.execute("SELECT count(*) FROM inbox WHERE slug = 'c1'").fetchone() == (1,)
    gh.dequeue_fails = False
    assert (fold_pause(store, tmp_path).intent.paused_at, gh.dequeued) == (NOW, [7])


def test_a_paused_host_takes_the_queued_pr_out_before_the_pause_applies(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A))
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED})
    gh.dequeue_fails = True
    c = change()
    c.queue = QueueClaim(head=A, at=NOW, settled=True)
    store = fold_store(tmp_path, monkeypatch, gh, c)
    paused = scheduler.Host(store, tmp_path, paused=lambda: True)
    paused.observe_pr = lambda _slug: ("open", True)  # only a PR's end applies while paused (TD-303)
    assert paused.tick(NOW) == []
    assert (store.read("c1").intent.paused_at, store.read("c1").queue is not None) == (None, True)  # waits (TD-226)
    gh.dequeue_fails = False
    assert paused.tick(NOW) == []
    after = store.read("c1")
    assert (after.intent.paused_at, after.queue, gh.dequeued) == (NOW, None, [7])  # TD-284


@pytest.mark.parametrize("settled", [False, True])
def test_an_attempt_without_a_trace_keeps_the_pause_waiting_until_the_owner_answers(tmp_path, monkeypatch, settled):
    gh = QueueGh(pr(head=A))
    asked = Question(id="q1", step=StepKind.MERGE, text="no trace", cause=queue.UNSEEN, options=[queue.PAUSE])
    c = change(questions=[asked])
    c.queue = QueueClaim(head=A, at=NOW, settled=settled, quiet=queue.QUIET)
    store = fold_store(tmp_path, monkeypatch, gh, c)
    assert (fold_pause(store, tmp_path).intent.paused_at, gh.dequeued) == (None, [])
    store.put_inbox("c1", AnswerItem(at=NOW, question="q1", option="pause"))
    folded = fold_pause(store, tmp_path)
    assert (folded.intent.paused_at is not None, folded.queue) == (True, None)


def test_a_merged_pr_keeps_a_restart_waiting_until_the_fold_sees_the_merge(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A, merged=True, state="closed", merge_commit_sha=B))
    gh.state = QueueState(merged=True, open=False, head_sha=A, removed=removal("merged"))
    c = change(loops={"final": RoundLoop(subject="final", policy=RoundPolicy())})
    store = fold_store(tmp_path, monkeypatch, gh, c)
    store.put_inbox("c1", RestartItem(at=NOW))
    with store.lock("c1") as lock:
        assert store.fold(lock, "c1", NOW, leave=queue.barrier(store, tmp_path))[0].step.kind == StepKind.MERGE
        folded, _ = store.fold(lock, "c1", NOW, "merged", leave=queue.barrier(store, tmp_path))
    assert (folded.step.kind, folded.step.mode) == (StepKind.CLEANUP, None)


def test_a_rules_question_takes_a_queued_pr_out_first(tmp_path, clone):
    gh = QueueGh(pr(head=A))  # the target now requires a queue; the profile still says it does not
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED})
    p = profile.confirm(prof(**profile.rule_entries(Rules(state="known", evidence="before"))), profile.RULES, "x", NOW)
    cx = ctx(tmp_path, gh, p)
    cx.store.root.mkdir()
    c, result = merge.run(cx, change(worktree=str(clone)))
    assert (result.exit, gh.dequeued, c.queue) == (Exit.ASK, [7], None)


def test_a_restart_never_counts_as_the_owners_answer_about_an_untraced_attempt(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A))
    asked = Question(id="q1", step=StepKind.MERGE, text="no trace", cause=queue.UNSEEN, options=[queue.PAUSE])
    c = change(questions=[asked], loops={"final": RoundLoop(subject="final", policy=RoundPolicy())})
    c.queue = QueueClaim(head=A, at=NOW, quiet=queue.QUIET)
    store = fold_store(tmp_path, monkeypatch, gh, c)
    store.put_inbox("c1", RestartItem(at=NOW))
    with store.lock("c1") as lock:
        folded, _ = store.fold(lock, "c1", NOW, leave=queue.barrier(store, tmp_path))
    assert (folded.step.kind, folded.queue is not None) == (StepKind.MERGE, True)


def test_a_removal_at_the_adopted_entrys_own_time_stays_to_be_handled(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    same = removal("failed_checks").model_copy(update={"at": NOW})
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED, "removed": same})
    c, _ = queue_step(tmp_path, gh, change(worktree=str(clone)))
    assert (c.queue.adopted, c.queue_seen) == (True, "")


def test_a_removal_older_than_the_attempt_is_not_its_own(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    old = removal("failed_checks").model_copy(update={"at": NOW - timedelta(hours=1)})
    gh.state = gh.state.model_copy(update={"entry": entry(), "added": ADDED, "removed": old})
    _, result = queue_step(tmp_path, gh, queued_change(clone))
    assert (result.exit, result.reason) == (Exit.PENDING, "PR #7 in the merge queue: position 1, queued")


def test_a_removal_is_this_attempts_only_after_the_added_event_of_its_own_entry(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    gh.ordered = True  # an earlier attempt's added and removed events; this attempt's added is not visible yet
    gh.state = gh.state.model_copy(update={"added": ADDED, "removed": removal("failed_checks"), "removed_last": True})
    c = change(worktree=str(clone))
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW + timedelta(minutes=5), settled=True)
    c, result = queue_step(tmp_path, gh, c)
    assert (result.exit, c.queue is not None) == (Exit.PENDING, True)
    c.queue = QueueClaim(head=A, at=NOW, settled=False)  # an unknown send is bound to no entry: nothing is its own
    c, result = queue_step(tmp_path, gh, c)
    assert (result.exit, c.queue is not None) == (Exit.PENDING, True)


def test_a_restart_waits_for_the_owners_answer_about_an_untraced_attempt(tmp_path, monkeypatch):
    gh = QueueGh(pr(head=A))
    asked = Question(id="q1", step=StepKind.MERGE, text="no trace", cause=queue.UNSEEN, options=[queue.PAUSE])
    c = change(questions=[asked], loops={"final": RoundLoop(subject="final", policy=RoundPolicy())})
    c.queue = QueueClaim(head=A, at=NOW, quiet=queue.QUIET)
    assert round_flow.restartable(c) == "answer the merge-queue question first"
    store = fold_store(tmp_path, monkeypatch, gh, c)
    store.put_inbox("c1", RestartItem(at=NOW))
    store.put_inbox("c1", AnswerItem(at=NOW, question="q1", option="pause"))
    folded = fold_pause(store, tmp_path)
    assert (folded.intent.paused_at is not None, folded.queue, folded.step.kind) == (True, None, StepKind.MERGE)


def test_a_replacement_entry_rebinds_so_its_removal_is_repaired(tmp_path, clone):
    gh = QueueGh(pr(head=A))
    later = NOW + timedelta(minutes=3)
    b = QueueEvent(id="ATMQE_2", kind="added", at=later, actor="maba-pag")
    replaced = entry().model_copy(update={"enqueued_at": later})
    gh.state = gh.state.model_copy(
        update={"entry": replaced, "added": b, "removed": removal("manual", actor="maba-pag")}
    )
    c, _ = queue_step(tmp_path, gh, queued_change(clone))  # bound to the first entry at NOW
    assert c.queue.queued_at == later
    gone = removal("failed_checks", rid="RFMQE_2").model_copy(update={"at": later + timedelta(minutes=1)})
    gh.state = gh.state.model_copy(update={"entry": None, "removed": gone})
    _, result = queue_step(tmp_path, gh, c)
    assert result.back_to == StepKind.BUILD


def test_the_profile_keeps_only_the_merge_methods_the_pull_request_rule_allows(clone):
    gh = FakeGh(pr(head=A))
    methods = (MergeMethod.SQUASH, MergeMethod.MERGE, MergeMethod.REBASE)
    gh.read_repository = lambda: Repository(
        repository="o/r", url="https://github.com/o/r", default_branch="main", methods=methods, can_push=True,
        delete_branch_on_merge=False,
    )  # fmt: skip
    gh.read_rules = lambda _r, _b: Rules(
        state="known", evidence="rules pull_request", allowed_methods=(MergeMethod.MERGE,)
    )
    found = profile.detect(clone, gh, None)
    assert (profile.value(found, profile.METHODS), profile.value(found, profile.METHOD)) == ("merge", "")


@pytest.mark.parametrize(
    "changed",
    [
        {"repository": "o/other"},
        {"number": 8},
        {"head_branch": "owlbear/another"},
        {"base_branch": "release/other"},
    ],
)
def test_terminal_pr_identity_mismatch_is_not_observed_as_delivery(changed):
    gh = FakeGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A, **changed))
    assert engine.pr_state(gh, "o/r", change()) == ("misdelivered", False)


@pytest.mark.parametrize("paused", [False, True])
def test_observing_a_wrong_target_merge_asks_the_owner_without_scheduling_cleanup(paused):
    c = change()
    c.names.target = target = "release/" + "x" * 180
    if paused:
        c.intent.paused_at = NOW
    gh = FakeGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A, base_branch="release/other"))
    state, moved = engine.pr_state(gh, "o/r", c)
    held, ready = loop.schedule(c, [], NOW, state, moved=moved)
    assert ready is None
    q = loop.open_question(held)
    assert q is not None
    assert {o.id for o in q.options} == {"abandon", "pause"}
    assert target in q.text
    assert "not" in q.text
    shaped(q, f"PR #7 merged, but not as owlbear/c1 into {target}", "the merge that happened is not undone")
    shown = " ".join([q.headline, *(p.text for p in q.parts), q.details, *(o.effect for o in q.options)])
    assert ([p.label for p in q.parts], shown.count(target)) == (["What merged"], 1)


def test_paused_build_discrepancy_restores_its_owner_gate_after_restart_and_resume_without_a_pr_read(tmp_path):
    store = Store(tmp_path)
    c, _ = loop.schedule(change(StepKind.BUILD), [], NOW, "misdelivered")
    q = loop.open_question(c)
    store.write(Lock("c1"), c)
    store.put_inbox("c1", AnswerItem(at=NOW, question=q.id, option="pause"))
    with store.lock("c1") as lock:
        paused, ready = store.fold(lock, "c1", NOW, None)
    assert ready is None
    assert paused.intent.paused_at is not None
    assert paused.outcome is None

    store = Store(tmp_path)
    later = NOW + timedelta(hours=1)
    store.put_inbox("c1", IntentItem(at=later, intent="resume"))
    with store.lock("c1") as lock:
        resumed, ready = store.fold(lock, "c1", later, None)
    assert ready is None
    restored = loop.open_question(resumed)
    assert restored is not None
    assert {o.id for o in restored.options} == {"abandon", "pause"}
    assert restored.id != q.id
    assert resumed.questions[0].answer.option == "pause"
    again, ready = loop.schedule(resumed, [], later, None)
    assert ready is None
    assert loop.open_question(again).id == restored.id


def test_paused_delivery_discrepancy_owns_accounting_even_without_a_current_ask():
    c, _ = loop.schedule(change(StepKind.BUILD), [], NOW, "misdelivered")
    q = loop.open_question(c)
    paused, _ = loop.schedule(c, [AnswerItem(at=NOW, question=q.id, option="pause")], NOW, None)
    assert paused.outcome is None
    cause = failures.cause_key(ErrorKind.LIVENESS, StepKind.BUILD, "runner-gone")
    retry = loop.StepResult(exit=Exit.RETRY, cause=cause, reason="runner disappeared")
    after = delivery_target.accounted(paused, retry, NOW)
    assert after.outcome is None
    assert after.stop == paused.stop
    assert after.budgets.causes[cause].count == 1


def test_correct_external_delivery_uses_the_stored_nonmain_target_and_allows_owner_head_updates(tmp_path):
    c = change()
    c.names.target = "release"
    gh = FakeGh(pr(head=B, merged=True, state="closed", merge_commit_sha=B, base_branch="release", repository="O/R"))
    gh.read_rules = lambda *_a: pytest.fail("a known terminal delivery does not need another rule observation")
    assert engine.pr_state(gh, "o/r", c) == ("merged", False)
    _, result = merge.run(ctx(tmp_path, gh), c)
    assert result.exit is Exit.DONE
    assert c.names.target == "release"


@pytest.mark.parametrize("scenario", ["build", "consent", "queued"])
@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("wrong", [False, True])
def test_host_terminal_observation_preserves_delivery_and_curation_boundaries(
    tmp_path,
    monkeypatch,
    scenario,
    paused,
    wrong,
):
    c = change(StepKind.BUILD if scenario == "build" else StepKind.MERGE)
    if scenario == "consent":
        c = loop.apply(
            c,
            loop.StepResult(
                exit=Exit.ASK,
                question=Question(
                    step=StepKind.MERGE,
                    text="Merge?",
                    headline="Merge?",
                    parts=[Part(label="Head", text=A)],
                    cause=loop.CONSENT,
                    options=[Option(id="merge", label="Merge", next=StepKind.MERGE)],
                ),
            ),
            NOW,
        )
    if scenario == "queued":
        c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    if paused:
        c.intent.paused_at = NOW
    store = Store(tmp_path)
    store.write(Lock("c1"), c)
    provider = QueueGh if scenario == "queued" else FakeGh
    gh = provider(pr(head=A, merged=True, state="closed", merge_commit_sha=A,
                     base_branch="release/other" if wrong else "main"))  # fmt: skip
    if scenario == "queued":
        gh.state = gh.state.model_copy(update={"merged": True})
    store.write_profile(prof())
    host = scheduler.Host(store, tmp_path)
    host.observe_pr = lambda slug: engine.pr_state(gh, "o/r", store.read(slug))
    curated = []
    host.merged = lambda: curated.append("merged")
    monkeypatch.setattr(profile, "provider", lambda *_a: gh)
    with store.lock("c1") as lock:
        folded = host._folded(lock, "c1", None, NOW, paused=paused)  # noqa: SLF001 - scheduler observation seam
        store.write(lock, folded)
    restored = Store(tmp_path).read("c1")
    if wrong:
        assert loop.next_step(restored, NOW) is None
        assert loop.open_question(restored) is not None
        assert restored.finished_at is None
        assert curated == []
        if scenario == "queued":
            assert restored.queue == c.queue
    else:
        assert restored.step.kind is StepKind.CLEANUP
        assert curated == ["merged"]


@pytest.mark.parametrize("merged", [False, True])
def test_a_queue_readback_keeps_its_claim_without_valid_terminal_delivery(tmp_path, merged):
    c = change()
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    before = c.queue.model_copy(deep=True)
    observed = pr(head=A, merged=merged, state="closed" if merged else "open",
                  base_branch="release/other" if merged else "main")  # fmt: skip
    result = queue._merged(ctx(tmp_path, FakeGh(observed)), c, pr(head=A, merged=True))  # noqa: SLF001
    assert result.exit is (Exit.ASK if merged else Exit.PENDING)
    assert c.queue == before


@pytest.mark.parametrize(
    "changed",
    [{"repository": "o/other"}, {"number": 8}, {"head_branch": "owlbear/other"}, {"base_branch": "release/other"}],
)
def test_a_stale_nonterminal_queue_readback_does_not_create_a_permanent_delivery_discrepancy(tmp_path, changed):
    c = change()
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    before = c.queue.model_copy(deep=True)
    stale = pr(head=A, merged=False, state="open", **changed)

    waiting = queue._merged(ctx(tmp_path, FakeGh(stale)), c, pr(head=A, merged=True))  # noqa: SLF001

    assert waiting.exit is Exit.PENDING
    assert c.stop is None
    assert c.queue == before
    pending = loop.apply(c, waiting, NOW)
    terminal = pr(head=A, merged=True, state="closed", merge_commit_sha=A)
    landed = queue._merged(ctx(tmp_path, FakeGh(terminal)), pending, terminal)  # noqa: SLF001
    assert landed.exit is Exit.DONE
    after = loop.apply(pending, landed, NOW)
    assert after.step.kind is StepKind.CLEANUP
    assert after.stop is None
    assert after.queue is None


@pytest.mark.parametrize("machine_paused", [False, True])
def test_lost_build_runner_is_charged_without_displacing_the_terminal_owner_gate(tmp_path, machine_paused):
    store = Store(tmp_path)
    store.write(Lock("c1"), change(StepKind.BUILD))
    gh = FakeGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A, base_branch="release/other"))
    host = scheduler.Host(store, tmp_path)
    host.observe_pr = lambda slug: engine.pr_state(gh, "o/r", store.read(slug))
    lost = scheduler.RunnerRecord(pid=4242, created=1.0, started_at=NOW - timedelta(seconds=1), sessions=1)
    with store.lock("c1") as lock:
        after = host._folded(lock, "c1", lost, NOW, paused=machine_paused)  # noqa: SLF001
        store.write(lock, after)
        again = host._folded(lock, "c1", lost, NOW + timedelta(hours=1), paused=machine_paused)  # noqa: SLF001
    q = loop.open_question(after)
    assert q is not None
    assert {o.id for o in q.options} == {"abandon", "pause"}
    assert loop.next_step(after, NOW + timedelta(hours=1)) is None
    assert loop.open_question(again).id == q.id
    cause = failures.cause_key(ErrorKind.LIVENESS, StepKind.BUILD, "runner-gone")
    assert after.budgets.causes[cause].count == 1
    assert again.budgets.causes[cause].count == 1


def test_owner_abandonment_of_a_queued_misdelivery_crosses_the_actual_queue_barrier(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.write_profile(prof())
    c = change()
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    c, _ = loop.schedule(c, [], NOW, "misdelivered")
    q = loop.open_question(c)
    store.write(Lock("c1"), c)
    gh = QueueGh(pr(head=A, merged=True, state="closed", merge_commit_sha=A, base_branch="release/other"))
    gh.state = gh.state.model_copy(update={"merged": True})
    monkeypatch.setattr(profile, "provider", lambda *_a: gh)
    store.put_inbox("c1", AnswerItem(at=NOW, question=q.id, option="abandon"))

    after, ready = store.fold(Lock("c1"), "c1", NOW, "misdelivered", leave=queue.barrier(store, tmp_path))

    assert ready is not None
    assert after.step.kind is StepKind.CLEANUP
    assert after.step.mode == "abandon"
    assert after.queue is None
    assert store.read("c1").questions[-1].answer.option == "abandon"


@pytest.mark.parametrize(
    ("read", "head", "parts"),
    [
        ("direct", "owlbear/c1", [("What merged", "PR #7 merged into release/other, not main.")]),
        ("unknown", "owlbear/c1", [("What merged", "PR #7 merged into release/other, not main.")]),
        (
            "direct",
            "owlbear/main-fix",
            [("What merged", "PR #7 came from owlbear/main-fix, not owlbear/c1."), ("Intended target", "main")],
        ),
    ],
)
def test_uncertain_merge_readback_cannot_credit_a_different_terminal_target(tmp_path, read, head, parts):
    gh = FakeGh(
        pr(head=A, merged=True, state="closed", merge_commit_sha=A, base_branch="release/other", head_branch=head)
    )
    cx, c = ctx(tmp_path, gh), change()
    request = MergeRequest(repository="o/r", number=7, expected_head_sha=A, method=MergeMethod.MERGE)
    if read == "direct":
        _, result = merge.run(cx, c)
        assert gh.merges == []
        assert {option.id for option in result.question.options} == {"abandon", "pause"}
    else:
        result = merge._readback(cx, c, request, MergeResult(status=MergeStatus.UNKNOWN))  # noqa: SLF001
    assert result.exit is Exit.ASK
    assert cx.events("c1", "merged") == []
    shaped(result.question, *(text for _, text in parts))
    assert [(p.label, p.text) for p in result.question.parts] == parts


@pytest.mark.parametrize("mode", [None, "abandon"])
def test_abandoning_misdelivery_preserves_target_unmerged_work_and_records_no_credit(
    tmp_path,
    shared_repo,
    worktree_with_work,
    mode,
):
    clone, wt = worktree_with_work
    head = git(wt, "rev-parse", "HEAD")
    gh = FakeGh(pr(head=head, merged=True, state="closed", merge_commit_sha=head,
                   base_branch="release/other", head_branch="owlbear/c2"))  # fmt: skip
    store = Store(tmp_path / "store", DataRepo(shared_repo[0]), "shop-site")
    c = change(StepKind.CLEANUP, worktree=str(wt))
    c.names.branch, c.step.mode, c.brief.approved_at = "owlbear/c2", mode, NOW
    c.decisions_baseline = DecisionBaseline(
        commit=A,
        at=NOW,
        revisions={"rule": A},
        said={"rule": Said(title="A rule", statement="Do this")},
    )
    store.write(Lock("c1"), c)
    cx = engine.Ctx(store, Lock("c1"), clone, prof(), gh, NOW)

    after, result = cleanup.run(cx, c)

    if mode is None:
        assert result.exit is Exit.ASK
        assert wt.exists()
        assert git(wt, "rev-parse", "HEAD") == head
        assert not (store.root / "history.jsonl").exists()
        assert after.pullback is None
        return
    assert result.exit is Exit.DONE
    assert not wt.exists()
    assert any(path.endswith(".bundle") for path in result.preserved)
    assert after.pullback is None
    history = [json.loads(line) for line in (store.root / "history.jsonl").read_text().splitlines()]
    assert history[-1]["merged"] is False


def test_the_queue_read_takes_the_group_commit_and_the_latest_events():
    added = {
        "__typename": "AddedToMergeQueueEvent",
        "createdAt": "2026-10-17T17:30:40Z",
        "actor": {"login": "maba-pag"},
    }
    gone = {"__typename": "RemovedFromMergeQueueEvent", "id": "R1", "createdAt": "2026-10-17T17:33:45Z"}
    gone |= {"reason": "failed_checks", "actor": {"login": "github-merge-queue"}, "beforeCommit": {"oid": GROUP}}
    queued = {
        "state": "AWAITING_CHECKS",
        "position": 1,
        "enqueuedAt": "2026-10-17T17:35:01Z",
        "headCommit": {"oid": GROUP},
    }
    nodes = [added | {"id": "A1"}, gone, added | {"id": "A2", "actor": None}]
    pull = {
        "state": "OPEN",
        "merged": False,
        "headRefOid": A,
        "mergeQueueEntry": queued,
        "timelineItems": {"nodes": nodes},
    }
    q = gh_queue._state(pull)  # noqa: SLF001 - the parser of GitHub's answer as recorded live
    assert (q.entry.group_sha, q.added.id, q.removed.reason, q.removed.before) == (GROUP, "A2", "failed_checks", GROUP)
    assert q.removed_last is False  # A2 was added after R1
    assert gh_queue._state(pull | {"timelineItems": {"nodes": nodes[:2]}}).removed_last is True  # noqa: SLF001
    building = pull | {"mergeQueueEntry": queued | {"headCommit": None, "state": "QUEUED"}}
    assert gh_queue._state(building).entry.group_sha is None  # noqa: SLF001 - no group is built yet


# Owner-control RED (item 2): an unset merge method withdraws the queued PR before the owner is asked.


def merge_method_unset(_cx, _c, _pull, _rules):
    raise config.SettingsUnset(["merge_method"])


def queued_unset_case(tmp_path):
    gh = QueueGh(pr(head=A))
    gh.state = QueueState(merged=False, open=True, head_sha=A, entry=entry(), added=ADDED)
    c = change(worktree=str(tmp_path))
    c.queue = QueueClaim(head=A, at=NOW, queued_at=NOW, settled=True)
    cx = ctx(tmp_path, gh, qprof())
    cx.store.root.mkdir(exist_ok=True)
    return gh, c, cx


def test_an_unset_merge_method_withdraws_the_queued_pr_before_the_owner_is_asked(tmp_path):
    gh, c, cx = queued_unset_case(tmp_path)
    with pytest.raises(config.SettingsUnset):
        queue.run(cx, c, pr(head=A), QUEUED, merge_method_unset)
    assert (gh.dequeued, gh.state.entry) == ([7], None)


def test_an_unknown_withdrawal_keeps_the_barrier_and_asks_nothing(tmp_path):
    gh, c, cx = queued_unset_case(tmp_path)
    gh.dequeue_fails = True
    c, result = queue.run(cx, c, pr(head=A), QUEUED, merge_method_unset)
    assert (result.exit, result.waiting, c.queue is not None, gh.state.entry is not None) == (
        Exit.PENDING,
        Waiting.GITHUB,
        True,
        True,
    )


@pytest.fixture
def both_prefs_unset(tmp_path, monkeypatch):
    """A real Store with a queued merge, no settings layer but the GitHub account, and the synthetic queue provider."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config, "BASE", config.GlobalLayer(github_account=account.REPOSITORY_OWNER))
    for args in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(  # noqa: S603 - Inline fixture Git init/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=tmp_path, check=True, capture_output=True
        )
    store = Store.open(tmp_path)
    remote = tmp_path / "remote.git"
    for args in (
        ["init", "-q", "--bare", str(remote)],
        ["remote", "add", "origin", str(remote)],
        ["push", "-q", "origin", "HEAD:refs/heads/main"],
    ):
        subprocess.run(  # noqa: S603 - Inline fixture Git init/remote/add/push loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=tmp_path, check=True, capture_output=True
        )
    head = git(tmp_path, "rev-parse", "HEAD")
    gh = QueueGh(pr(head=head))
    gh.state = QueueState(merged=False, open=True, head_sha=head, entry=entry(), added=ADDED)
    monkeypatch.setattr(runner.profile, "provider", lambda *_a: gh)
    monkeypatch.setattr(runner, "_agent", lambda *_a, **_k: pytest.fail("paid work must not start"))
    store.write_profile(qprof())
    c = Change(
        slug="c1",
        brief=Brief(version=1),
        plan=Plan(tasks=[Task(id="t1", title="one", scope=["src"], checks=["npm test"])]),
        step=Step(kind=StepKind.MERGE),
        names=Names(target="main", worktree=str(tmp_path), pr=7),
        reviews=[Review(commit=head, tree=worktree.tree(tmp_path, head), inputs=Inputs(), verdict="pass", brief=1)],
        queue=QueueClaim(head=head, at=NOW, queued_at=NOW, settled=True),
    )
    with store.lock("c1") as lock:
        store.write(lock, c)
    return store, gh


def run_merge_step(store, capsys):
    with store.lock("c1") as lock:
        runner._step(store, lock, c := store.read("c1"), Step(kind=StepKind.MERGE), Path(c.names.worktree))  # noqa: SLF001
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.mark.parametrize("uncertainty", ["provider_error", "still_queued"])
def test_an_uncertain_withdrawal_with_both_prefs_unset_waits_and_a_later_confirmed_removal_stops(
    both_prefs_unset, capsys, uncertainty
):
    store, gh = both_prefs_unset
    if uncertainty == "provider_error":
        gh.dequeue_fails = True
    else:
        gh.dequeue = lambda pull: gh.dequeued.append(pull.number)  # the call returns, GitHub still shows the entry
    event = run_merge_step(store, capsys)
    first = store.read("c1")
    assert (event["exit"], first.queue is not None, gh.state.entry is not None) == ("pending", True, True), event[
        "reason"
    ]
    assert (first.stop, first.questions) == (None, [])
    gh.__dict__.pop("dequeue", None)  # the next pass reaches GitHub normally and reads back the removal
    gh.dequeue_fails = False
    with store.lock("c1") as lock:
        runner._step(store, lock, c := store.read("c1"), Step(kind=StepKind.MERGE), Path(c.names.worktree))  # noqa: SLF001
    after = store.read("c1")
    assert (after.queue, gh.state.entry) == (None, None)
    assert after.questions == []  # the unset setting stops the step: never a question (#1168)
    assert "Settings page" in after.stop.reason
    assert [e["reason"] for e in store.events("c1") if e.get("event") == "settings-unset"] == ["prefs.merge_method"]


def test_a_dequeue_not_read_back_as_removed_keeps_the_barrier_and_asks_nothing(tmp_path):
    gh, c, cx = queued_unset_case(tmp_path)
    gh.dequeue = lambda pull: gh.dequeued.append(pull.number)  # the call returns, GitHub still shows the entry
    c, result = queue.run(cx, c, pr(head=A), QUEUED, merge_method_unset)
    assert (result.exit, result.waiting, c.queue is not None, gh.state.entry is not None) == (
        Exit.PENDING,
        Waiting.GITHUB,
        True,
        True,
    )


def test_a_failed_fetch_keeps_gits_whole_output(clone, whole_error, monkeypatch):
    c = change(StepKind.BUILD, worktree=str(clone))
    c.step.task = "t1"

    def refused(_path, argv, **_k):
        return subprocess.CompletedProcess(argv, 1, b"", f"{whole_error}\n".encode())

    monkeypatch.setattr(engine, "run_remote_git", refused)
    result = engine.needs_target(c, clone, "greet() exists only on main", NOW, Writer.rule(clone))
    spec = "+refs/heads/main:refs/remotes/origin/main"
    ran = ("fetch", "--quiet", "--no-tags", "origin", spec)
    said = f"RemoteGitFailed: fetch of main failed: {whole_error}\n"  # the stderr is said once, after the command
    said += f"CalledProcessError: Command '{ran}' returned non-zero exit status 1."
    assert (result.exit, result.reason) == (Exit.RETRY, said)


def _remote_failure(path: Path, monkeypatch, whole_error: str, which: str) -> Exception:
    """The remote Git failure *which*, whose detail stays the same while Git said more; its output names the network.

    Every Git command it would run is replaced, so *path* is only named, never read.
    """
    said = b"fatal: unable to access 'https://github.com/o/r/': Connection timed out\n"

    def refused(_path, argv, **_k):
        return subprocess.CompletedProcess(argv, 128, b"", said)

    def invalid(_path, argv, **_k):
        return subprocess.CompletedProcess(argv, 0, said, b"")

    def slow(argv, **_k):
        raise subprocess.TimeoutExpired(argv, 5, output=said)

    def no_remote(argv, **_k):
        return subprocess.CompletedProcess(argv, 2, f"OUT-BEGIN\n{whole_error}\nOUT-END".encode(), NO_REMOTE.encode())

    if which.endswith("-timeout"):
        return _stalled(path, monkeypatch, which.removesuffix("-timeout"), stalled_streams(whole_error))
    if which == "write":
        return RemoteGitWriteUnknown(
            "remote Git write did not confirm its outcome", timed_out=False,
            result=subprocess.CompletedProcess(["git", "push", "origin", "CMD-MARK"], 1, b"", said),
        )  # fmt: skip
    if which in {"refused", "invalid"}:
        monkeypatch.setattr(remote_git, "run_remote_git", refused if which == "refused" else invalid)
        with pytest.raises(remote_git.RemoteGitFailed) as raised:
            read_remote_ref(path, "origin", "refs/heads/CMD-MARK", access=Access.LOCAL)
        return raised.value
    urls = which == "urls"
    monkeypatch.setattr(git_access.subprocess, "run", slow if urls else no_remote)
    with pytest.raises(remote_git.RemoteGitError) as raised:
        Access("ada", "chosen", "github.com", "tok", "gh").destinations(path, "origin" if urls else "CMD-MARK", 5)
    return raised.value


NO_REMOTE = "error: No such remote 'CMD-MARK'"


def stalled_streams(whole_error: str) -> tuple[str, str]:
    """What a stalled remote Git printed before its bound: two long streams, each with its own marks."""
    return f"OUT-BEGIN\n{whole_error}\nOUT-END", "ERR-BEGIN\nConnection timed out\nERR-END"


def _stalled(clone: Path, monkeypatch, kind: str, streams: tuple[str, str]) -> Exception:
    """A remote Git command that printed some of its output, then passed its bound."""

    class Stalled:
        pid = 0

        def __init__(self, command, **_k) -> None:
            self.args = command

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(self.args, timeout, streams[0].encode(), streams[1].encode())

    with monkeypatch.context() as m:
        m.setattr(remote_git.subprocess, "Popen", Stalled)
        m.setattr(remote_git, "_terminate_group", lambda _process: None)
        m.setattr(remote_git, "_configured_ssh_command", lambda *_a: None)
        m.setattr(Access, "destinations", lambda *_a: [])
        with pytest.raises(remote_git.RemoteGitError) as raised:
            remote_git.run_remote_git(clone, ("fetch", "origin"), kind=kind, access=Access.LOCAL)
    return raised.value


@pytest.mark.parametrize(
    "which", ["refused", "invalid", "write", "urls", "urls-refused", "read-timeout", "write-timeout"]
)
def test_a_remote_git_failure_is_whole_and_retries_as_its_detail_always_did(tmp_path, monkeypatch, whole_error, which):
    """#971 R7: the reason says what Git printed, but the cause and the wait still read the detail alone: Git
    saying "Connection timed out" never turns a defect into a network episode."""
    exc = _remote_failure(tmp_path, monkeypatch, whole_error, which)
    out, err = stalled_streams(whole_error)
    said = "fatal: unable to access 'https://github.com/o/r/': Connection timed out"
    git_url = (resolve_git_executable(), "-C", str(tmp_path), "remote", "get-url", "--push", "--all", "origin")
    fetch = (resolve_git_executable(), "-C", str(tmp_path), "fetch", "origin")
    ls = ("ls-remote", "--exit-code", "--refs", "origin", "refs/heads/CMD-MARK")
    push = ["git", "push", "origin", "CMD-MARK"]
    no_remote = (*git_url[:-1], "CMD-MARK")
    expected = {
        "refused": "RemoteGitFailed: remote ref could not be observed\n"
        f"CalledProcessError: Command '{ls}' returned non-zero exit status 128.\n{said}",
        "invalid": f"RemoteGitFailed: remote ref response is invalid\nCommand '{ls}' returned exit status 0.\n{said}",
        "write": "RemoteGitWriteUnknown: remote Git write did not confirm its outcome\n"
        f"CalledProcessError: Command '{push}' returned non-zero exit status 1.\n{said}",
        "urls-refused": f"RemoteGitError: the push URLs of CMD-MARK in {tmp_path} could not be read: {NO_REMOTE}\n"
        f"CalledProcessError: Command '{no_remote}' returned non-zero exit status 2.\n"
        f"stderr:\n{NO_REMOTE}\nstdout:\nOUT-BEGIN\n{whole_error}\nOUT-END",
        "urls": f"RemoteGitError: the push URLs of origin in {tmp_path} could not be read in 5 s\n"
        f"TimeoutExpired: Command '{git_url}' timed out after 5 seconds\n{said}",
    } | {
        f"{kind}-timeout": f"{name}: remote Git {kind} exceeded 120 s\nTimeoutExpired: Command '{fetch}' timed out "
        f"after 120.0 seconds\nstderr:\n{err}\nstdout:\n{out}"
        for kind, name in (("read", "RemoteGitTimeout"), ("write", "RemoteGitWriteUnknown"))
    }
    assert failures.transient(str(exc)) is None  # the detail alone, as classified before #971
    result = engine.failed(change(StepKind.BUILD), exc, NOW)
    error = ErrorKind.NETWORK if which.endswith("timeout") else ErrorKind.TOOLING  # by its type, as before
    cause = failures.cause_key(error, StepKind.BUILD, "git")
    assert (result.exit, result.cause, result.wake_at) == (Exit.RETRY, cause, NOW + timedelta(minutes=1))
    assert result.reason == expected[which]


@pytest.mark.parametrize("which", ["account", "credential", "conflict"])
def test_a_provider_failure_the_owner_handles_says_its_whole_error(whole_error, which):
    """#971: the question or stop names GitHub's whole error, notes included, beside the owner's words."""
    exc = {
        "account": account.AccountMissing(whole_error),
        "credential": ProviderError(FailureCode.AUTHENTICATION_REQUIRED, "read_pr", whole_error, retry_safe=False),
        "conflict": ProviderError(FailureCode.CONFLICT, "merge", whole_error, retry_safe=False),
    }[which]
    exc.add_note("NOTE-MARK")
    result = engine.failed(change(StepKind.MERGE), exc, NOW)
    said = f"{type(exc).__name__}: {exc}\nNOTE-MARK"
    expected = {
        "account": "Delivery cannot reach GitHub as this project's account. Once it can, run the step again."
        f"\n\nDetails: {said}",
        "credential": "GitHub refused Delivery's sign-in. Sign in again in a terminal (`gh auth login`, or "
        f"`gh auth refresh`), then run the step again.\n\nDetails: {said}",
        "conflict": said,
    }
    assert result.reason == expected[which]
    assert (result.exit, result.question) == (Exit.STOP, None)  # Delivery's own problem: never a question (#1168)
    if which == "conflict":
        assert (result.exit, result.stop.reason) == (Exit.STOP, said)


class PlanLimitedGh(FakeGh):
    """A private repository whose GitHub plan allows no rules: the real read of GitHub's plan-limit 403 (#936)."""

    def read_rules(self, repo, branch):
        def limited(argv, _body, _timeout, _cwd, _env):
            said = b"gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)\n"
            return subprocess.CompletedProcess(argv, 1, b"", said)

        return GhProvider(Path(), writer=None, runner=limited).read_rules(repo, branch)


def test_a_plan_limited_repository_merges_without_the_owner_on_its_detected_profile(tmp_path, clone):
    gh = PlanLimitedGh(pr(head=A))
    merged(gh)
    base = {k: e for k, e in prof().entries.items() if k not in profile.rule_entries(FORBIDDEN)}
    detected = Profile(version=1, entries=base | profile.rule_entries(gh.read_rules("o/r", "main")))
    assert not any(profile.is_confirmed(e) for e in detected.entries.values())  # no confirmation lets it through
    _, result = merge.run(ctx(tmp_path, gh, detected), change(worktree=str(clone)))
    assert (result.exit, len(gh.merges)) == (Exit.DONE, 1)


def test_a_yes_to_changed_merge_rules_records_only_the_rules_it_was_shown(tmp_path):
    """#1168: the owner's yes binds to the differences he saw; other rules and other entries stay as they were."""
    gh = FakeGh(pr(head=A))
    shown = Rules(state="known", evidence="rules", required_checks=("ci",))
    gh.read_rules = lambda _r, _b: shown
    cx = ctx(tmp_path, gh)
    cx.store.root.mkdir()
    before = dict(cx.profile.entries)
    c = change(StepKind.PUBLISH)
    asked, _ = engine.rules_changed(cx, c)
    assert (asked.exit, asked.question.subject, [o.id for o in asked.question.options]) == (
        Exit.ASK, "reserved", ["yes", "pause"]
    )  # fmt: skip
    assert "checks GitHub requires before merging: was not readable, now ci" in asked.question.text
    shaped(asked.question, "checks GitHub requires before merging: was not readable, now ci")
    c = loop.apply(c, asked, NOW)
    c, step = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    assert step.kind == StepKind.PUBLISH

    later = Rules(state="known", evidence="rules", required_checks=("ci", "lint"))
    gh.read_rules = lambda _r, _b: later  # the rules moved again before the step ran: his yes does not cover them
    again, _ = engine.rules_changed(cx, c)
    assert (again.exit, again.cause != asked.cause, cx.profile.entries == before) == (Exit.ASK, True, True)

    gh.read_rules = lambda _r, _b: shown
    saved = profile.confirm(
        cx.profile, profile.STRICT, "yes", NOW
    )  # another Change's newer rule entry, saved meanwhile
    cx.store.write_profile(saved)
    wider, _ = engine.rules_changed(cx, c)
    assert (wider.exit, wider.cause != asked.cause, cx.store.read_profile().entries == saved.entries) == (
        Exit.ASK, True, True
    )  # fmt: skip
    cx.store.write_profile(cx.profile.model_copy(update={"entries": before}))
    cx.profile = cx.store.read_profile()
    assert engine.rules_changed(cx, c)[0] is None  # recorded, and the step goes on
    assert profile.value(cx.profile, profile.REQUIRED) == "ci"
    assert profile.reread(cx.store.read_profile(), gh, "main")[0] == []
    kept = [k for k in before if k not in profile.rule_entries(shown)]
    assert all(cx.profile.entries[k] == before[k] for k in kept)
    assert engine.rules_changed(cx, c)[0] is None  # and it is not asked again


def test_required_basis_approval_covers_only_the_delta_the_rules_question_showed(tmp_path, clone):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    gh = FakeGh(pr(head=head))
    rules = Rules(state="known", evidence="rules", required_checks=("ci",))
    cx = ctx(tmp_path, gh, prof(**(entries | profile.rule_entries(rules))))
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    c.brief.approved_version = 1
    _, inventory = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, inventory, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    later = rules.model_copy(update={"required_checks": ("ci", "lint")})
    gh.read_rules = lambda _r, _b: later
    c.step = Step(kind=StepKind.PUBLISH)  # a repair returns through Publish before Follow.
    _, proposal = publish.run(cx, c)
    assert proposal.question.ci_basis == CiBasis(required=("ci", "lint"))
    c = loop.apply(c, proposal, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    other = c.model_copy(deep=True, update={"slug": "c2"})
    with cx.store.lock("c2") as lock:
        assert engine.rules_changed(replace(cx, lock=lock), other)[0] is None  # another Change applies it first.
    cx.profile = cx.store.read_profile()
    assert engine.rules_changed(cx, c)[0] is None
    assert c.questions[-1].effect_observed_at is None  # no remaining profile delta to apply for this Change.
    c.step = Step(kind=StepKind.FOLLOW)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == ((), None)  # one approval, not two.

    refreshed = Rules(state="known", evidence="rules", required_checks=("ci", "lint", "scan"))
    cx.profile = cx.profile.model_copy(
        update={"entries": cx.profile.entries | {profile.REQUIRED: profile.rule_entries(refreshed)[profile.REQUIRED]}}
    )
    cx.store.write_profile(cx.profile)  # profile refresh is observation, not an answer.
    stricter = refreshed.model_copy(update={"strict": True})
    gh.read_rules = lambda _r, _b: stricter
    strict, _ = engine.rules_changed(cx, c)
    assert strict.question.ci_basis == CiBasis(required=("ci", "lint", "scan"))
    assert "Added: scan." in strict.question.text  # observed requirements are now shown for project renewal.
    spent = loop.apply(c, strict, NOW)
    assert spent.stop is not None  # project renewal does not reset the shared inventory question allowance.
    newer = loop.apply(change(StepKind.FOLLOW, worktree=str(clone)), strict, NOW)
    newer, _ = loop.schedule(
        newer,
        [AnswerItem(at=NOW + timedelta(seconds=1), question=newer.outcome.question, option="yes")],
        NOW + timedelta(seconds=1),
    )
    strict, _ = engine.rules_changed(cx, newer)
    assert strict.question.ci_basis is None  # the remaining strictness proposal grants no unseen CI authority.
    newer = loop.apply(newer, strict, NOW)
    newer, _ = loop.schedule(newer, [AnswerItem(at=NOW, question=newer.outcome.question, option="yes")], NOW)
    assert engine.rules_changed(cx, newer)[0] is None
    assert follow.declared(cx, newer, gh.pr, StepKind.FOLLOW) == ((), None)
    # An ordinary requirements answer does not cover a later set of required checks.
    cx.store = Store(tmp_path / "separate-store")
    cx.profile = profile.confirm(cx.profile, profile.DECLARED, "none", NOW + timedelta(seconds=2))
    _, inventory = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    assert inventory.exit == Exit.ASK
    assert "Required checks were ci; now ci, lint, scan." in inventory.question.text
    c.questions = [c.questions[0].model_copy(update={"ci_basis": CiBasis(declared=())})]
    _, unreadable = follow.declared(cx, c, gh.pr, StepKind.FOLLOW)
    assert "Required checks were not readable; now ci, lint, scan." in unreadable.question.text


def test_completed_project_yes_seeds_shared_intent_releases_a_hold_and_renews_once(
    tmp_path, clone, shared_repo, monkeypatch, whole_error
):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    rules = Rules(state="known", evidence="rules", required_checks=("CI",))
    gh = FakeGh(pr(head=head))
    gh.read_rules = lambda _r, _b: rules
    cx = ctx(tmp_path, gh, prof(**(entries | profile.rule_entries(rules))))
    cx.store = Store(tmp_path / "store", DataRepo(shared_repo[0]), "shop-site")
    cx.store.write_profile(cx.profile)
    c, held = _completed_and_held(cx, clone, head)
    stale = cx.profile
    consent = _seed_completed_consent(cx, c, monkeypatch, whole_error)
    head, _ = ci_head(clone, "${{ inputs.n }} updated")
    gh.pr = pr(head=head)
    fresh = change(StepKind.FOLLOW, worktree=str(clone)).model_copy(update={"slug": "c3"})
    cx.lock = Lock("c3")
    cx.profile = stale
    assert follow.declared(cx, fresh, gh.pr, StepKind.FOLLOW) == ((), None)
    version = cx.profile.version
    assert follow.declared(cx, fresh, gh.pr, StepKind.FOLLOW) == ((), None)
    assert cx.profile.version == version
    obsolete = held.model_copy(deep=True, update={"slug": "c4"})
    ci_basis.settle(cx.store, Lock("c2"), held, NOW)
    assert held.questions[0].answer is None
    assert held.questions[0].effect_observed_at == NOW
    assert loop.open_question(held) is None
    assert len(held.questions) == 1
    cx.store.write(Lock("c2"), held)
    refused_change = held.model_copy(deep=True)
    refused_change.questions[0].answer = Answer(option="pause", at=NOW)
    refused_change.intent.paused_at = NOW
    ci_basis.settle(cx.store, Lock("c2"), refused_change, NOW)
    assert refused_change.intent.paused_at == NOW
    assert not ci_basis.compatible(refused_change, consent)

    rules = rules.model_copy(update={"required_checks": ("CI", "scan")})
    fresh.step = Step(kind=StepKind.PUBLISH)
    renewal, _ = engine.rules_changed(cx, fresh)
    assert renewal.question.ci_basis == CiBasis(required=("CI", "scan"))
    assert "Added: scan." in renewal.question.text
    shaped(renewal.question, "Added: scan.", "Existing confirmed named checks and pauses still hold.")
    fresh = loop.apply(fresh, renewal, NOW + timedelta(seconds=2))
    fresh, _ = loop.schedule(
        fresh,
        [AnswerItem(at=NOW + timedelta(seconds=2), question=fresh.outcome.question, option="yes")],
        NOW + timedelta(seconds=2),
    )
    assert engine.rules_changed(cx, fresh)[0] is None
    fresh.step = Step(kind=StepKind.FOLLOW)
    assert follow.declared(cx, fresh, gh.pr, StepKind.FOLLOW) == ((), None)
    assert len(fresh.questions) == 1  # Publish and inventory do not ask for the same required update twice.
    _named_after_rules(cx, fresh, clone, rules, obsolete)
    _profile_error_after_activity(cx, monkeypatch, whole_error)


def test_project_ci_snapshot_preserves_a_required_matrix_check_name(tmp_path, clone):
    head, entries = ci_head(clone, "${{ inputs.n }}")
    required = "Tests (Python 3.14, macOS)"
    rules = Rules(state="known", evidence="rules", required_checks=(required,))
    gh = FakeGh(pr(head=head))
    gh.read_rules = lambda _r, _b: rules
    cx = ctx(tmp_path, gh, prof(**(entries | profile.rule_entries(rules))))
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    _, proposal = follow.run(cx, c)
    assert proposal.question.ci_basis == CiBasis(declared=(), required=(required,))
    c = loop.apply(c, proposal, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    assert follow.declared(cx, c, gh.pr, StepKind.FOLLOW) == ((), None)
    head, _ = ci_head(clone, "${{ inputs.n }} updated")
    gh.pr = pr(head=head)
    fresh = change(StepKind.MERGE, worktree=str(clone), head=head)
    cx.profile = cx.store.read_profile()
    assert follow.declared(cx, fresh, gh.pr, StepKind.MERGE) == ((), None)
    named = "Lint (Ruff, Biome)"
    before = cx.store.read_profile()
    direct = profile.confirm(
        before, profile.DECLARED, '"Lint (Ruff, Biome)"', NOW, consent=before.entries[profile.DECLARED].ci_consent
    )
    assert direct.entries[profile.DECLARED].ci_named == (named,)
    cx.profile = setup_profile.confirmed(before, {profile.DECLARED: '"Lint (Ruff, Biome)"'}, by="prompt")
    cx.store.write_profile(cx.profile, previous=before)
    assert project_ci.confirm_value(cx, fresh, '"Lint (Ruff, Biome)"', explicit=True) is None
    assert cx.store.read_profile().entries[profile.DECLARED].ci_named == (named,)
    consent = cx.profile.entries[profile.DECLARED].ci_consent
    head, _ = ci_head(clone, "${{ inputs.n }} changed again")
    gh.pr = pr(head=head)
    fresh = change(StepKind.MERGE, worktree=str(clone), head=head)
    assert follow.declared(cx, fresh, gh.pr, StepKind.MERGE) == ((named,), None)
    assert cx.store.read_profile().entries[profile.DECLARED].ci_checks == (named,)
    assert cx.profile.entries[profile.DECLARED].ci_consent == consent
    fresh, added = _renew_exact_ci_names(cx, fresh, required, named)
    gh.checks = tuple(Check(name=n, status="completed", conclusion="success") for n in (required, added))
    _, held = merge.run(cx, fresh)
    assert held.exit == Exit.PENDING
    assert gh.merges == []
    gh.checks += (Check(name=named, status="completed", conclusion="success"),)
    merged(gh)
    _, result = merge.run(cx, fresh)
    assert result.exit == Exit.DONE
    assert [request.expected_head_sha for request in gh.merges] == [head]


def _renew_exact_ci_names(cx, fresh, required, named):
    before = cx.profile
    cx.profile = before.model_copy(
        update={"entries": before.entries | {profile.REQUIRED: ProfileEntry(state="known", value="none")}}
    )
    cx.store.write_profile(cx.profile, previous=before)
    assert engine.rules_changed(cx, fresh)[0] is None
    assert profile.names(cx.store.read_profile(), profile.REQUIRED) == (required,)
    added = "Audit (uv, deps)"
    rules = cx.gh.read_rules(cx.repository, fresh.names.target).model_copy(
        update={"required_checks": (required, added)}
    )
    cx.gh.read_rules = lambda _r, _b: rules
    proposal, _ = engine.rules_changed(cx, fresh)
    assert proposal.question.ci_basis.required == tuple(sorted((required, added)))
    fresh = loop.apply(fresh, proposal, NOW)
    fresh, _ = loop.schedule(fresh, [AnswerItem(at=NOW, question=fresh.outcome.question, option="yes")], NOW)
    assert engine.rules_changed(cx, fresh)[0] is None
    assert cx.store.read_profile().entries[profile.DECLARED].ci_checks == (named,)
    assert follow.declared(cx, fresh, cx.gh.pr, StepKind.MERGE) == ((named,), None)
    assert len(fresh.questions) == 1
    return fresh, added


def _named_after_rules(cx, c, clone, rules, obsolete):
    ci_basis.settle(cx.store, Lock("c4"), obsolete, NOW)
    assert loop.open_question(obsolete) is None
    assert obsolete.questions[0].answer is None
    saved = Question(  # a rules question saved before headlines: only its text says what it showed
        id="q1",
        step=StepKind.FOLLOW,
        text="The merge rules of main on GitHub differ from what Delivery recorded for this project: "
        "checks GitHub requires before merging: was old-ci, now CI. Go on under the rules as they are now?",
        cause="gate:follow:rules-legacy",
        subject="reserved",
    )
    waiting = Outcome(exit=Exit.ASK, cause=saved.cause, reason=saved.text, who="you", question=saved.id, at=NOW)
    legacy = change(StepKind.FOLLOW, worktree=str(clone)).model_copy(
        update={"slug": "c5", "questions": [saved], "outcome": waiting}
    )
    legacy.questions[0].ci_basis = CiBasis(required=("CI",))
    unrelated = legacy.model_copy(deep=True, update={"slug": "c6"})
    unrelated.questions[0].text += " the branch must be up to date before merging: was no, now yes"
    ci_basis.settle(cx.store, Lock("c5"), legacy, NOW)
    assert loop.open_question(legacy) is None
    assert legacy.questions[0].answer is None
    ci_basis.settle(cx.store, Lock("c6"), unrelated, NOW)
    assert loop.open_question(unrelated) is not None
    cx.gh.read_rules = lambda _r, _b: rules.model_copy(update={"strict": True})
    proposal, _ = engine.rules_changed(cx, c)
    assert proposal.question.ci_basis is None
    c = loop.apply(c, proposal, NOW + timedelta(seconds=3))
    c, _ = loop.schedule(
        c,
        [AnswerItem(at=NOW + timedelta(seconds=3), question=c.outcome.question, option="yes")],
        NOW + timedelta(seconds=3),
    )
    assert engine.rules_changed(cx, c)[0] is None
    assert follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW) == ((), None)
    head, _ = ci_head(clone, "lint")
    head = _commit_workflow(clone, "dynamic.yml", "on: pull_request\njobs:\n  t: {name: '${{ inputs.n }}'}\n")
    cx.gh.pr = pr(head=head)
    _, named = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    assert named.question.ci_basis == CiBasis(declared=("lint",), required=("CI", "scan"))
    c = loop.apply(c, named, NOW + timedelta(seconds=4))
    c, _ = loop.schedule(
        c,
        [AnswerItem(at=NOW + timedelta(seconds=4), question=c.outcome.question, option="yes")],
        NOW + timedelta(seconds=4),
    )
    assert follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW) == (("lint",), None)
    c.step = Step(kind=StepKind.MERGE)
    c.reviews = [Review(commit=head, tree=worktree.tree(clone, head), inputs=Inputs(), verdict="pass", brief=1)]
    cx.gh.checks = tuple(Check(name=n, status="completed", conclusion="success") for n in rules.required_checks)
    _, missing = merge.run(cx, c)
    assert missing.exit == Exit.PENDING
    assert cx.gh.merges == []


def _seed_completed_consent(cx, c, monkeypatch, whole_error):
    clone = Path(c.names.worktree)
    publish_profile = DataRepo.publish

    def refused(self, path, message, until=None):
        if path.name == "profile.json":
            return whole_error
        return publish_profile(self, path, message, until)

    monkeypatch.setattr(DataRepo, "publish", refused)
    ci_basis.settle(cx.store, cx.lock, c, NOW)
    saved = cx.store.read_profile()
    consent = saved.entries[profile.DECLARED].ci_consent
    assert consent.basis == CiBasis(declared=(), required=("old-ci",))
    assert not ci_consent.project_ci(saved, "main", saved.entries[profile.DECLARED])
    assert cx.store.read("c1").questions == c.questions  # no fabricated historical answer or effect.
    cx.profile = saved
    _, mismatch = follow.declared(cx, change(StepKind.FOLLOW, worktree=str(clone)), cx.gh.pr, StepKind.FOLLOW)
    assert "Required checks were old-ci; now CI." in mismatch.question.text
    monkeypatch.setattr(DataRepo, "publish", publish_profile)
    c.questions.append(
        Question(
            id="q2",
            step=StepKind.FOLLOW,
            text="Merge on required plus started checks?",
            cause="gate:follow:declared-later",
            ci_basis=CiBasis(declared=()),
            answer=Answer(option="yes", at=NOW + timedelta(milliseconds=500)),
        )
    )
    c.questions.append(
        Question(
            id="q3",
            step=StepKind.PUBLISH,
            text="Require CI?",
            cause="gate:publish:rules-fixture",
            ci_basis=CiBasis(required=("CI",)),
            answer=Answer(option="yes", at=NOW + timedelta(seconds=1)),
        )
    )
    c.questions.append(
        Question(
            id="q4",
            step=StepKind.FOLLOW,
            text="Also wait for lint on this Change?",
            cause="gate:follow:declared-named",
            ci_basis=CiBasis(declared=("lint",), required=("CI",)),
            answer=Answer(option="yes", at=NOW + timedelta(milliseconds=1500)),
        )
    )
    cx.store.write(cx.lock, c)
    ci_basis.settle(cx.store, cx.lock, c, NOW)
    cx.profile = cx.store.read_profile()
    consent = cx.profile.entries[profile.DECLARED].ci_consent
    assert consent.basis == CiBasis(declared=(), required=("CI",))
    assert consent.at == NOW + timedelta(seconds=1)
    proposal = Question(
        id="q1",
        step=StepKind.PUBLISH,
        text="Required plus started for all project Changes?",
        cause="gate:publish:rules-ci-saved",
        ci_basis=CiBasis(required=("CI",)),
        answer=Answer(option="yes", at=NOW + timedelta(milliseconds=1700)),
    )
    named = c.questions[-1].model_copy(deep=True)
    named.answer.at = NOW + timedelta(milliseconds=1800)
    renewed = c.model_copy(deep=True, update={"slug": "completed-renewal", "questions": [proposal, named]})
    with cx.store.lock(renewed.slug) as lock:
        cx.store.write(lock, renewed)
        ci_basis.settle(cx.store, lock, renewed, NOW)
    cx.profile = cx.store.read_profile()
    consent = cx.profile.entries[profile.DECLARED].ci_consent
    assert consent.at == proposal.answer.at
    return consent


def _completed_and_held(cx, clone, head):
    c = change(StepKind.FOLLOW, worktree=str(clone), head=head)
    _, first = follow.declared(cx, c, cx.gh.pr, StepKind.FOLLOW)
    c = loop.apply(c, first, NOW)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option="yes")], NOW)
    c.questions[0].ci_basis = CiBasis(declared=(), required=("old-ci",))
    c.step, c.finished_at = Step(kind=StepKind.CLEANUP), NOW + timedelta(seconds=2)
    cx.store.write(cx.lock, c)
    held = loop.apply(change(StepKind.FOLLOW, worktree=str(clone)).model_copy(update={"slug": "c2"}), first, NOW)
    cx.store.write(Lock("c2"), held)
    return c, held


def _profile_error_after_activity(cx, monkeypatch, whole_error):
    """Diagnostics survive successful retry and later activity on the existing API."""
    monkeypatch.setattr("owlbear_delivery_next.state_store.store.ACTIVITY_LIMIT", 1)
    for i in range(3):
        cx.store.log(Lock("c1"), "c1", {"event": "ci", "passed": [str(i)]})
    host = scheduler.Host(cx.store, cx.repo)  # never started; its activity holds the events, as a running host's
    client = TestClient(
        api.create_app(cx.store, "t", host), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert client.get("/api/next/changes/c1").json()["diagnostics"][0]["reason"] == whole_error


def test_an_integration_can_finish_without_a_builder(clone):
    c = change(StepKind.BUILD, worktree=str(clone))
    c.step.task = "t1"
    built = tools.BuildResult(summary="nothing to merge", checks=[])
    events = []
    assert engine.completed_integration(c, clone, events.append) is None
    assert any("no commit" in error for error in tools.check_build(built, worktree.observe(clone, "main", A), []))
    c.plan.tasks[0].checks = ["git rev-parse --verify MERGE_HEAD", 'test "$(cat a.txt)" = target']
    c.plan.tasks[0].done = True
    c = loop.apply(c, engine.integrate(c, StepKind.BUILD, "origin/main"), NOW)
    task = c.plan.tasks[-1]
    (clone / "a.txt").write_text("target\n")
    git(clone, "commit", "-qam", "target work")
    target = git(clone, "rev-parse", "HEAD")
    git(clone, "update-ref", "refs/remotes/origin/main", target)
    git(clone, "reset", "-q", "--hard", A)

    _integration_left_to_the_builder(c, clone, task, events)

    (clone / "a.txt").write_text("conflicting change\n")
    git(clone, "commit", "-qam", "conflicting work")
    task.base = conflict = git(clone, "rev-parse", "HEAD")
    assert engine.completed_integration(c, clone, events.append) is None
    assert git(clone, "rev-parse", "HEAD") == conflict
    assert not git(clone, "status", "--porcelain")
    git(clone, "reset", "-q", "--hard", A)

    task.base = A
    result = engine.completed_integration(c, clone, events.append)
    assert result.exit == Exit.DONE
    assert result.reason == f"Delivery merged origin/main ({target}); the task's checks passed"
    assert git(clone, "rev-parse", "HEAD") == result.head
    assert git(clone, "rev-list", "--parents", "-n", "1", "HEAD").split() == [result.head, A, target]
    assert not git(clone, "status", "--porcelain")
    finished = loop.apply(c, result, NOW)
    assert all(t.done for t in finished.plan.tasks)
    assert (finished.step.kind, finished.step.task, finished.step.mode) == (StepKind.REVIEW, None, "final")

    git(clone, "reset", "-q", "--hard", A)
    git(clone, "merge", "-q", "--ff-only", "origin/main")
    _existing_integration_paths(c, clone, target, events.append)
    assert git(clone, "rev-parse", "HEAD") == target
    assert any("no commit" in error for error in tools.check_build(built, worktree.observe(clone, "main", target), []))


def _integration_left_to_the_builder(c, clone, task, events):
    (clone / "untracked").write_text("unfinished work")
    assert engine.completed_integration(c, clone, events.append) is None
    assert git(clone, "rev-parse", "HEAD") == A
    assert not events
    (clone / "untracked").unlink()
    passing = task.checks[:]
    task.checks.append("false")
    assert engine.completed_integration(c, clone, events.append) is None
    assert git(clone, "rev-parse", "HEAD") == A
    assert not git(clone, "status", "--porcelain")
    task.checks = [*passing, "touch left-by-a-check"]
    assert engine.completed_integration(c, clone, events.append) is None  # a check may leave nothing behind
    assert git(clone, "rev-parse", "HEAD") == A
    (clone / "left-by-a-check").unlink()
    assert not git(clone, "status", "--porcelain")
    task.checks = passing


def _existing_integration_paths(c, clone, target, log):
    other = loop.apply(c, engine.integrate(c, StepKind.BUILD, "origin/owlbear/c1"), NOW)
    git(clone, "commit", "-q", "--allow-empty", "-m", "remote Change branch work")
    git(clone, "update-ref", "refs/remotes/origin/owlbear/c1", "HEAD")
    git(clone, "reset", "-q", "--hard", target)
    assert engine.completed_integration(other, clone, log) is None
    task = c.plan.tasks[-1]
    task.base = target
    assert engine.completed_integration(c, clone, log).exit == Exit.DONE
    c.step.session = "unsettled-merge-report"
    assert engine.completed_integration(c, clone, log) is None
    c.step.session = None
    task.base = A  # a merge its own session committed keeps the report gate
    assert engine.completed_integration(c, clone, log) is None
