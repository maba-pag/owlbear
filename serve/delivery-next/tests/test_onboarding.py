"""Add project's runs (item 15), executed: each entry against local bare remotes and a fake GitHub."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import Error, expect, sync_playwright

from owlbear_delivery_next.change_contracts.check_proposal import CheckProposal
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.commands import setup, setup_profile
from owlbear_delivery_next.git.access import Access
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github import branch_rules, repo_target
from owlbear_delivery_next.github.provider import MergeMethod
from owlbear_delivery_next.local_system import codebase, onboarding_git
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.machine_host import app, onboarding_job, onboarding_probe, onboarding_stages, project
from owlbear_delivery_next.machine_host import machine as machine_module
from owlbear_delivery_next.machine_host.machine import MachineError
from owlbear_delivery_next.machine_host.onboarding import Onboarding, OnboardingError
from owlbear_delivery_next.project_host.host import Host, HostRecord
from owlbear_delivery_next.runtimes import readiness, sdk_adapter
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings.profile import DECLARED
from owlbear_delivery_next.state_store import registry
from owlbear_delivery_next.state_store.store import Store

ALL = ("merge", "squash", "rebase")
LIMIT = "Upgrade to GitHub Pro or make this repository public to enable this feature."
CHECK_COMMAND = "python3 -m unittest test_start"
CHECK_REASON = "The tests use unittest."


def check_finder(command: str = "", reason: str = "There are no tests."):
    async def run(cfg):
        return Run(
            cfg.session_id,
            "result",
            payload=CheckProposal(check=command, reason=reason),
            termination=Termination(confirmed=True),
            model_check="verified",
        )

    return run


def add_check_test(folder: Path) -> None:
    (folder / "test_start.py").write_text(
        "import unittest\nfrom pathlib import Path\n\nclass Test(unittest.TestCase):\n    def test_start(self):\n"
        "        self.assertTrue(Path('README.md').read_text().strip())\n"
    )
    git(folder, "add", "test_start.py")
    git(folder, "commit", "-qm", "Add the first test")


def git(cwd: Path, *args: str, strip: bool = True) -> str:
    done = subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout.strip() if strip else done.stdout


class Hub:
    """GitHub as the stages see it: repositories are bare remotes the https URLs are rewritten to; calls recorded."""

    def __init__(self, remotes: Path) -> None:
        self.remotes, self.repos, self.rulesets, self.calls = remotes, {}, {}, []
        self.classic: dict[str, Any] = {}
        self.limit: dict[str, str] = {}
        self.answer: dict[str, Any] | None = None  # what a ruleset write answers instead of what was sent
        self.writer = SimpleNamespace(access=lambda *_a, **_k: Access.LOCAL)

    def add(self, repository: str, *, methods: tuple[str, ...] = ALL, commits: bool = False) -> Path:
        bare = self.remotes / f"{repository}.git"
        git(self.remotes, "init", "--bare", "-q", "-b", "main", str(bare))
        self.repos[repository.casefold()] = {"methods": methods, "visibility": "private", "id": f"R_{repository}"}
        if commits:
            seed = self.remotes / "seed"
            git(self.remotes, "clone", "-q", str(bare), str(seed))
            (seed / "README.md").write_text("# seeded\n")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "seed")
            git(seed, "push", "-q", "origin", "HEAD:main")
            shutil.rmtree(seed)
        return bare

    def view(self, _client: object, repository: str) -> repo_target.RepoState | None:
        self.calls.append(("view", repository))
        if (r := self.repos.get(repository.casefold())) is None:
            return None
        bare = self.remotes / f"{repository}.git"
        empty = not git(bare, "for-each-ref", "refs/heads")
        methods = frozenset(MergeMethod(m) for m in r["methods"])
        return repo_target.RepoState(repository, r["id"], empty, "" if empty else "main", methods,
                                     r["visibility"])  # fmt: skip

    def name_free(self, _client: object, owner: str, name: str) -> bool:
        return f"{owner}/{name}".casefold() not in self.repos

    def create(self, _client: object, owner: str, name: str, visibility: str) -> repo_target.RepoState:
        self.calls.append(("create", f"{owner}/{name}", visibility))
        self.add(f"{owner}/{name}")
        self.repos[f"{owner}/{name}".casefold()]["visibility"] = visibility
        return self.view(None, f"{owner}/{name}")  # type: ignore[return-value]

    def read(self, _client: object, repository: str, _branch: str) -> branch_rules.Rules:
        found = [{**rule, "ruleset_id": i, "ruleset_source_type": "Repository"}
                 for i, body in self.rulesets.get(repository, {}).items() for rule in body["rules"]]  # fmt: skip
        return branch_rules.Rules(tuple(found), self.classic.get(repository), self.limit.get(repository, ""))

    def write(self, _client: object, repository: str, *args: Any) -> dict[str, Any]:
        ident, body = (len(self.rulesets.get(repository, {})) + 1, args[0]) if len(args) == 1 else args
        self.calls.append(("ruleset", repository, ident))
        self.rulesets.setdefault(repository, {})[ident] = body
        return {**(self.answer or body), "id": ident}


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hub:
    remotes = tmp_path / "remotes"
    remotes.mkdir()
    Path(os.environ["HOME"], ".gitconfig").write_text(
        f'[url "{remotes}/"]\n\tinsteadOf = https://github.com/\n[user]\n\tname = Ada\n\temail = ada@example.com\n'
    )
    for name in [n for n in os.environ if n.startswith("GIT_CONFIG_")]:
        monkeypatch.delenv(name)
    h = Hub(remotes)
    monkeypatch.setattr(repo_target, "view", h.view)
    monkeypatch.setattr(repo_target, "name_free", h.name_free)
    monkeypatch.setattr(repo_target, "create", h.create)
    monkeypatch.setattr(repo_target, "ci_status", lambda *_a: "success")
    monkeypatch.setattr(repo_target, "private_rules_limit", lambda *_a: "")  # a plan that allows rules
    monkeypatch.setattr(branch_rules, "read", h.read)
    monkeypatch.setattr(branch_rules, "create", h.write)
    monkeypatch.setattr(branch_rules, "replace", h.write)
    monkeypatch.setattr(branch_rules, "read_ruleset", lambda _c, repo, ident: h.rulesets[repo][ident])
    monkeypatch.setattr(onboarding_probe, "account", lambda *_a, **_k: "repository-owner")
    monkeypatch.setattr(onboarding_probe, "client", lambda *_a, **_k: h)
    monkeypatch.setattr(onboarding_git, "push_urls_name", lambda *_a, **_k: [])
    monkeypatch.setattr(readiness, "check", lambda *_a: [])
    monkeypatch.setattr(readiness, "reach", lambda _host: None)
    monkeypatch.setattr(sdk_adapter, "run", check_finder())
    monkeypatch.setattr(setup_profile.profile, "detect", lambda *_a: Profile(version=1))
    return h


class Machine:
    """What the stages use of the machine: registration and each project's row."""

    def __init__(self) -> None:
        self.projects: dict[str, Any] = {}
        self.updating, self.stopping, self.said = "", threading.Event(), []

    def say(self, text: str) -> None:
        self.said.append(text)

    def register(self, path: Path) -> Any:
        project = SimpleNamespace(entry=SimpleNamespace(id=f"p{len(self.projects) + 1}", path=str(path)), readied=0)
        project._ready = lambda: setattr(project, "readied", project.readied + 1)  # noqa: SLF001
        project.info = lambda: {
            "state": "loaded",
            "ready": [],
            "blocked": "",
            "setup": "" if setup.registered(path) else "setup",
        }
        self.projects[project.entry.id] = project
        return project

    def get(self, pid: str) -> Any:
        return self.projects[pid]


@pytest.fixture
def jobs() -> Onboarding:
    return Onboarding(Machine())  # type: ignore[arg-type]


def plan_for(found: dict[str, Any], **choices: Any) -> dict[str, Any]:
    """The dialog's plan: the probe's facts and the Choices' defaults, overridden by *choices*."""
    rules = found.get("rules") or {}
    plan = {
        "folder": found["folder"], "name": found["name"], "repository": found["repository"],
        "github": found["on_github"], "entry": found["entry"], "stages": found["stages"], "visibility": "private",
        "ci": True, "protect": True, "advice": [], "needs": [], "method": "merge", "labels": [],
        "consents": {"task": True, "server": True, "memory": True, "harness": True}, "files_warned": True,
        "had_files": found["state"]["files"], "had_workflows": found["state"]["workflows"],
        "rules_items": rules.get("items"),
    }  # fmt: skip
    return plan | choices


def run(jobs: Onboarding, plan: dict[str, Any], *, profile: bool = True) -> dict[str, Any]:
    """Start the run and answer the profile when it asks; the run's last state."""
    info = settle(jobs, jobs.start(plan)["id"])
    if profile and info["waiting"] and info["waiting"]["kind"] == "profile":
        info = settle(jobs, jobs.answer(info["id"], "profile", {})["id"])
    return info


def settle(jobs: Onboarding, ident: str) -> dict[str, Any]:
    job = jobs.get(ident)
    if job.thread:
        job.thread.join(60)
    return job.info()


def stage(info: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in info["stages"] if s["name"] == name)


def facts(info: dict[str, Any]) -> dict[str, Any]:
    return {k: stage(info, "end")["result"][k] for k in ("registered", "profile", "ready")}


def committed_clone(hub: Hub, parent: Path, repository: str, *, methods: tuple[str, ...] = ALL) -> Path:
    """Create one committed remote and its native local clone; callers own rules and failure injections."""
    hub.add(repository, commits=True, methods=methods)
    name = repository.rsplit("/", 1)[-1]
    return Path(onboarding_git.clone(parent, f"https://github.com/{repository}.git", name, Access.LOCAL))


def test_a_local_only_project_makes_no_github_effect_registers_nothing_and_stays_listed(hub, jobs, tmp_path):
    found = jobs.probe({"kind": "new", "name": "notes", "github": False, "folder": str(tmp_path / "notes")})
    info = run(jobs, plan_for(found, repository=""))
    assert found["stages"] == ["folder", "git", "commit", "files", "end"]
    assert info["ended"] == "local"
    assert hub.calls == []
    assert onboarding_git.folder_state(Path(found["folder"])).git == "commits"
    assert not (Path(found["folder"]) / ".github").exists()  # a CI workflow only on GitHub, with its tick
    assert jobs.machine.projects == {}
    assert [(j["id"], j["project"]) for j in jobs.listed()] == [(info["id"], "")]
    served = registry.register(Path(found["folder"]))  # served since, as owlbear setup in a terminal would leave it
    assert jobs.listed() == []
    registry.remove(served.id)
    again = jobs.probe({"kind": "folder", "folder": found["folder"], "github": True})
    assert again["entry"] == "E3b"
    assert "repository" in again["stages"]
    assert "job" not in again  # a finished local-only run is no run to resume
    published = run(jobs, plan_for(again, repository="ada/notes"))
    assert published["ended"] == "done"
    assert info["id"] not in [j["id"] for j in jobs.listed()]


def test_an_ignored_file_staged_before_it_was_ignored_stays_unpublished(hub, jobs, tmp_path):
    folder = tmp_path / "keep"
    folder.mkdir()
    (folder / "app.py").write_text("print(1)\n")
    (folder / "secret.txt").write_text("token\n")
    git(folder, "init", "-q", "-b", "main")
    git(folder, "add", "secret.txt")
    (folder / ".gitignore").write_text("secret.txt\n")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["entry"] == "E3"
    run(jobs, plan_for(found, repository="ada/keep"))
    pushed = git(hub.remotes / "ada/keep.git", "ls-tree", "-r", "--name-only", "main").split("\n")
    assert pushed == [".github/workflows/ci.yml", ".gitignore", "app.py"]
    assert (folder / "secret.txt").exists()


def test_an_empty_repository_with_an_unborn_clone_gets_a_first_commit_and_merge_without_protection(hub, jobs, tmp_path):
    hub.add("ada/ledger")
    hub.limit["ada/ledger"] = LIMIT
    folder = tmp_path / "ledger"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", "https://github.com/ada/ledger.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["entry"] == "E4a"
    assert "repository" not in found["stages"]
    info = run(jobs, plan_for(found))
    assert stage(info, "protection")["result"] == {"applied": False, "why": LIMIT}
    assert git(hub.remotes / "ada/ledger.git", "rev-parse", "main")
    assert Store.open(folder).read_config().prefs.merge_method == MergeMethod.MERGE
    assert facts(info)["profile"] is True


def test_an_existing_clone_left_unprotected_gets_no_rule_and_no_merge_method(hub, jobs, tmp_path, monkeypatch):
    folder = committed_clone(hub, tmp_path, "ada/patch")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["entry"] == "E2"
    assert found["stages"][0] == "protection"
    assert "labels" not in found["stages"]
    head = git(folder, "rev-parse", "HEAD")
    # A plan retained before the label stage was removed must not change GitHub either.
    monkeypatch.setattr(repo_target, "labels", lambda *_a: set())
    monkeypatch.setattr(repo_target, "create_label", lambda *_a: hub.calls.append(("label",)))
    old_stages = ["protection", "labels", *found["stages"][1:]]
    info = run(jobs, plan_for(found, protect=False, method=None, stages=old_stages, labels=["release:minor"]))
    assert [c for c in hub.calls if c[0] in {"ruleset", "create", "label"}] == []
    assert Store.open(folder).read_config().prefs is None
    assert git(folder, "rev-parse", "HEAD") == head
    assert stage(info, "end")["state"] == "done"


@pytest.mark.parametrize("entry", ["E1", "E4b", "E4c", "E3b"])
def test_each_remaining_entry_ends_with_the_local_and_remote_tips_equal(hub, jobs, tmp_path, entry):
    folder = tmp_path / "proj"
    if entry in {"E1", "E4b"}:
        hub.add("ada/proj", commits=True)
    if entry == "E4b":
        folder.mkdir()
        git(folder, "init", "-q", "-b", "main")
        git(folder, "remote", "add", "origin", "https://github.com/ada/proj.git")
    if entry in {"E4c", "E3b"}:
        folder.mkdir()
        (folder / "a.txt").write_text("a\n")
        git(folder, "init", "-q", "-b", "main")
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", "mine")
    if entry == "E4c":
        hub.add("ada/proj")
        git(folder, "remote", "add", "origin", "https://github.com/ada/proj.git")
    start = {"kind": "github", "repository": "ada/proj", "folder": str(folder)} if entry == "E1" else {
        "kind": "folder", "folder": str(folder)}  # fmt: skip
    found = jobs.probe(start)
    assert found["entry"] == entry, found
    run(jobs, plan_for(found, repository="ada/proj"))
    assert git(folder, "rev-parse", "HEAD") == git(hub.remotes / "ada/proj.git", "rev-parse", "main")


def test_nothing_is_created_when_signing_fails_or_the_name_is_taken(hub, jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    locked = readiness.Check("commit signing", ok=False, detail="gpg key K locked", fix="Unlock")
    with monkeypatch.context() as m:
        m.setattr(readiness, "signing", lambda _p: locked)
        assert onboarding_probe.preflight(plan_for(found, repository="ada/demo")) == [
            "commit signing: gpg key K locked. Unlock"
        ]
    hub.add("ada/taken")
    taken = onboarding_probe.preflight(plan_for(found, repository="ada/taken"))
    assert any("ada/taken already exists" in p for p in taken)
    assert not (tmp_path / "demo").exists()
    assert [c for c in hub.calls if c[0] == "create"] == []


@pytest.mark.usefixtures("hub")
def test_a_folder_inside_another_repository_is_refused_naming_it(jobs, tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    found = jobs.probe({"kind": "new", "name": "inner", "folder": str(tmp_path / "inner")})
    assert found["enclosing"] == str(tmp_path)
    assert "inside the repository" in found["refusal"]


@pytest.mark.usefixtures("hub")
def test_a_save_that_returns_a_notice_fails_the_stage_and_resume_saves_again(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    notices = ["the shared repository could not be reached: offline"]
    real = Store.save
    monkeypatch.setattr(Store, "save", lambda self, *a, **k: notices.pop() if notices else real(self, *a, **k))
    info = run(jobs, plan_for(found, repository="ada/demo"))
    failed = {"state": "failed", "detail": "StageError: the shared repository could not be reached: offline"}
    assert stage(info, "merge_method") == {"name": "merge_method", "result": {}, **failed}
    info = settle(jobs, jobs.resume(info["id"])["id"])
    if info["waiting"]:
        info = settle(jobs, jobs.answer(info["id"], "profile", {})["id"])
    assert stage(info, "merge_method")["result"] == {"written": "merge", "clean": True}


def test_a_run_rebuilt_from_its_receipt_resumes_without_repeating_an_effect(hub, jobs, tmp_path):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    info = settle(jobs, jobs.start(plan_for(found, repository="ada/demo"))["id"])
    assert info["waiting"]["kind"] == "profile"
    restarted = Onboarding(jobs.machine)
    assert stage(restarted.get(info["id"]).info(), "push")["state"] == "done"
    info = settle(restarted, restarted.resume(info["id"])["id"])
    info = settle(restarted, restarted.answer(info["id"], "profile", {})["id"])
    assert [c[0] for c in hub.calls].count("create") == 1
    assert facts(info)["registered"] is True


def test_the_check_stage_waits_again_after_restart_and_saves_the_shown_command(hub, jobs, tmp_path, monkeypatch):
    folder = committed_clone(hub, tmp_path, "ada/proj")
    add_check_test(folder)
    monkeypatch.setattr(sdk_adapter, "run", check_finder(CHECK_COMMAND, CHECK_REASON))
    info = run(jobs, plan_for(jobs.probe({"kind": "folder", "folder": str(folder)}), protect=False))
    proof = info["waiting"]
    assert proof["kind"] == "check"
    assert "Ran 1 test" in proof["output"]
    assert proof["commands"][0].startswith(f"check: `{CHECK_COMMAND}` in .: exit 0 after ")
    restarted = Onboarding(jobs.machine)
    with pytest.raises(OnboardingError, match="waits for nothing"):
        restarted.answer(info["id"], "check", value=True)
    command = "python3 -m unittest discover"
    monkeypatch.setattr(sdk_adapter, "run", check_finder(command, CHECK_REASON))
    info = settle(restarted, restarted.resume(info["id"])["id"])
    assert info["waiting"]["commands"][0].startswith(f"check: `{command}` in .: exit 0 after ")
    monkeypatch.setattr(sdk_adapter, "run", lambda _cfg: pytest.fail("must keep the proof already shown"))
    info = settle(restarted, restarted.answer(info["id"], "check", value=True)["id"])
    assert Store.open(folder).read_profile().entries["check:."].value == command
    assert stage(info, "check")["result"]["said"] == "Check command: confirmed."
    assert facts(info)["registered"] is True


def test_a_lost_create_answer_adopts_only_the_matching_empty_repository(hub, jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    real = hub.create

    def lost(*args: Any) -> None:
        real(*args)
        msg = "gh timed out"
        raise TimeoutError(msg)

    monkeypatch.setattr(repo_target, "create", lost)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(info, "repository")["state"] == "failed"
    info = settle(jobs, jobs.resume(info["id"])["id"])
    assert stage(info, "repository")["result"]["adopted"] is True


@pytest.mark.usefixtures("hub")
def test_a_running_stage_counts_as_busy(jobs, tmp_path, monkeypatch):
    held, gone = threading.Event(), threading.Event()
    monkeypatch.setitem(onboarding_stages.STAGES, "git", lambda _job: held.set() or (gone.wait(30) and {}))
    found = jobs.probe({"kind": "new", "name": "demo", "github": False, "folder": str(tmp_path / "demo")})
    ident = jobs.start(plan_for(found, repository=""))["id"]
    held.wait(30)
    assert jobs.working() == ["Add project demo: git"]
    gone.set()
    settle(jobs, ident)  # its later stages write under this test's home, never the next one's
    assert jobs.working() == []


def test_one_ruleset_without_merge_gets_merge_added_and_its_answer_is_checked(hub, jobs, tmp_path):
    folder = committed_clone(hub, tmp_path, "ada/proj", methods=("merge", "squash"))
    body = branch_rules.new_ruleset("main", require_ci=False)
    body["rules"][2]["parameters"]["allowed_merge_methods"] = ["squash"]
    hub.rulesets["ada/proj"] = {7: body}
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert "merge_method" in [i["key"] for i in found["rules"]["items"] if not i["holds"]]
    hub.answer = {**body, "bypass_actors": [{"actor_id": 1, "actor_type": "Integration", "bypass_mode": "always"}]}
    info = run(jobs, plan_for(found, needs=["merge_method"]))
    assert stage(info, "protection")["state"] == "failed"
    assert "bypass_actors" in stage(info, "protection")["detail"]
    hub.answer = None
    info = settle(jobs, jobs.resume(info["id"])["id"])
    sent = hub.rulesets["ada/proj"][7]["rules"][2]["parameters"]["allowed_merge_methods"]
    assert sorted(sent) == ["merge", "squash"]


@pytest.mark.usefixtures("hub")
def test_the_receipt_holds_the_inputs_and_results_but_no_token(jobs, tmp_path):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    info = run(jobs, plan_for(found, repository="ada/demo"))
    text = (onboarding_job.receipts() / f"{info['id']}.json").read_text()
    assert '"repository": "ada/demo"' in text
    assert "token" not in text.lower()


def test_a_refused_registration_fails_its_stage_with_the_refusal_whole(hub, jobs, tmp_path, monkeypatch, whole_error):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    refused = MachineError(409, f"RegistryError: {whole_error}\na note on the refusal")

    def refuse(_path: Path) -> None:
        raise refused

    monkeypatch.setattr(jobs.machine, "register", refuse)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(info, "register")["detail"] == f"MachineError: RegistryError: {whole_error}\na note on the refusal"
    assert hub.repos  # what ran before it stays: no Undo


@contextmanager
def served(monkeypatch: pytest.MonkeyPatch, pds: Any) -> Iterator[tuple[Any, str, machine_module.Machine]]:
    """A browser page on a machine host served in this process, so the fake GitHub's patches reach its jobs."""
    monkeypatch.setattr(project.readiness, "ready", lambda *_a, **_k: [])
    monkeypatch.setattr(Host, "_launch", lambda _self, _slug: False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        record = HostRecord(url=f"{base}/", token="t", pid=1, started_at=datetime.now(UTC), code=codebase.CURRENT)  # noqa: S106
        machine = machine_module.Machine(record)
        machine.load_all()
        server = uvicorn.Server(uvicorn.Config(app.create(machine), log_level="warning", timeout_keep_alive=60))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                assert thread.is_alive(), "the owned page server stopped before startup"
                time.sleep(0.05)
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch()
                except Error as exc:
                    pytest.skip(f"no Playwright Chromium: {exc}")
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                pds.only(page, base)
                yield page, base, machine
                browser.close()
        finally:
            server.should_exit = True
            try:
                machine.stop_all()
            finally:
                thread.join(5)
                assert not thread.is_alive(), "the owned page server did not stop"


def new_project_choices(page: Any, base: str, pds: Any, folder: Path) -> tuple[Any, Any, dict[str, Any]]:
    """Open E5 Choices through its real probe; preflight and all observations stay with the caller."""
    page.goto(f"{base}/projects#token=t")
    opener = page.get_by_role("button", name="Add a project")
    opener.click()
    modal = pds.modal(page)
    modal.get_by_role("textbox", name="Name").fill(folder.name)
    modal.get_by_role("textbox", name="Folder").fill(str(folder))
    with page.expect_response("**/onboarding/probe") as probed:
        modal.get_by_role("button", name="Look").click()
    found = probed.value.json()
    modal.get_by_role("textbox", name="Owner").fill("ada")
    return opener, modal, found


@pytest.fixture
def registered_setup_page(hub, tmp_path, monkeypatch, pds) -> Iterator[tuple[Any, Any, Path]]:
    """A registered clone on Projects with conflicting rules, an unknown profile and failed readiness."""
    folder = committed_clone(hub, tmp_path, "ada/proj", methods=("merge", "squash"))
    body = branch_rules.new_ruleset("main", require_ci=False)
    body["rules"][2]["parameters"].update(allowed_merge_methods=["squash"], required_approving_review_count=1)
    hub.rulesets["ada/proj"] = {7: body}
    registry.register(folder)
    partial = ProfileEntry(state="unknown", value="Lint", evidence="unresolved check names: codeql.yml")
    monkeypatch.setattr(setup_profile.profile, "detect", lambda *_a: Profile(version=1, entries={DECLARED: partial}))
    with served(monkeypatch, pds) as (page, base, machine):
        failing = readiness.Check("first commit", ok=False, detail="none yet", fix="commit")
        monkeypatch.setattr(project.readiness, "ready", lambda *_a, **_k: [failing])
        next(p for p in machine.projects.values() if Path(p.entry.path) == folder)._ready()  # noqa: SLF001
        page.goto(f"{base}/projects#token=t")
        yield page, page.get_by_role("listitem", name="proj", include_hidden=True), folder


@pytest.mark.browser
def test_the_dialog_takes_a_new_project_from_zero_to_new_change(hub, tmp_path, monkeypatch, pds):
    """A failed stage shows whole with Retry; the profile is confirmed in the dialog and saved; the ending's three
    facts hold and New Change opens the shaping chat for this project; closing gives focus back to its opener."""
    real, failed = onboarding_git.push_first, []

    def first_push_fails(path: Path, access: Access) -> None:
        if not failed:
            failed.append(path)
            said = "git push failed: the network went away"
            raise onboarding_git.LocalGitError(said)
        real(path, access)

    monkeypatch.setattr(onboarding_git, "push_first", first_push_fails)
    folder = tmp_path / "demo"
    with served(monkeypatch, pds) as (page, base, machine):
        opened = []
        page.route("**/new-change", lambda r: opened.append(r.request.url) or r.fulfill(
            json={"started": True, "launch": "L1"}))  # fmt: skip
        page.route("**/new-change/L1", lambda r: r.fulfill(json={"state": "open"}))
        opener, modal, found = new_project_choices(page, base, pds, folder)
        assert (found["entry"], found["refusal"]) == ("E5", "")
        expect(modal).to_contain_text("Found nothing yet")
        with page.expect_response("**/onboarding/preflight") as checked:
            modal.get_by_role("button", name="Check and continue").click()
        assert checked.value.json()["problems"] == []
        expect(modal).to_contain_text("save the merge method merge for this project")
        modal.get_by_role("button", name="Create and set up demo").click()
        expect(modal.locator("pre")).to_have_text("LocalGitError: git push failed: the network went away")
        modal.get_by_role("button", name="Retry").click()
        modal.get_by_role("button", name="Confirm profile").click()
        expect(modal.locator(".facts")).to_contain_text("Registered: yes")
        expect(modal.locator(".facts")).to_contain_text("Profile confirmed: yes")
        expect(modal.locator(".facts")).to_contain_text("Ready for Delivery: yes")
        expect(modal).to_contain_text("Check command: none yet (There are no tests.)")
        info = next(iter(machine.onboarding.jobs.values())).info()
        assert [s["state"] for s in info["stages"]] == ["done"] * len(info["stages"]), info
        assert git(hub.remotes / "ada/demo.git", "ls-tree", "-r", "--name-only", "main").split("\n") == [
            ".github/workflows/ci.yml",
            "README.md",
        ]
        assert git(folder, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/main"
        assert ("create", "ada/demo", "private") in hub.calls
        rules = {r["type"]: r.get("parameters") for r in hub.rulesets["ada/demo"][1]["rules"]}
        assert rules["pull_request"]["allowed_merge_methods"] == ["merge"]
        assert rules["required_status_checks"]["required_status_checks"] == [{"context": "CI"}]
        store = Store.open(folder)
        assert store.read_config().prefs.merge_method == MergeMethod.MERGE
        assert store.read_profile().confirmed_at is not None
        assert setup.registered(folder)
        assert facts(info) == {"registered": True, "profile": True, "ready": True}
        pid = next(p for p in machine.projects.values() if Path(p.entry.path) == folder).entry.id
        modal.get_by_role("button", name="New Change").click()
        pds.answer(page, "Open the chat")
        expect(modal).to_contain_text("The shaping chat opened in VS Code.")
        assert opened == [f"{base}/p/{pid}/api/next/new-change"]
        modal.get_by_role("button", name="Close").click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(opener).to_be_focused()


@pytest.mark.browser
def test_existing_repo_onboarding_keeps_github_unchanged_by_default(hub, tmp_path, monkeypatch, pds):
    monkeypatch.setattr("owlbear_delivery_next.machine_host.onboarding._labels", lambda: (["release:minor"], ""))
    folder = committed_clone(hub, tmp_path, "ada/proj")
    add_check_test(folder)
    monkeypatch.setattr(sdk_adapter, "run", check_finder(CHECK_COMMAND, CHECK_REASON))
    with served(monkeypatch, pds) as (page, base, _machine):
        page.goto(f"{base}/projects#token=t")
        page.get_by_role("button", name="Add a project").click()
        modal = pds.modal(page)
        modal.get_by_role("radio", name="A folder on this Mac").check()
        modal.get_by_role("textbox", name="Folder").fill(str(folder))
        modal.get_by_role("button", name="Look").click()
        protection = modal.get_by_role("checkbox", name="Protect the default branch (opt-in: it has history)")
        expect(protection).to_be_visible()
        expect(protection).not_to_be_checked()
        with page.expect_request("**/onboarding/preflight") as request:
            modal.get_by_role("button", name="Check and continue").click()
        plan = request.value.post_data_json
        assert (plan["protect"], plan["labels"]) == (False, [])
        assert modal.get_by_role("checkbox", name="Create Global's labels: release:minor").count() == 0
        expect(modal).to_contain_text("one agent session proposes it first, which uses AI credits")
        before = list(hub.calls)
        modal.get_by_role("button", name="Set up proj", exact=True).click()
        modal.get_by_role("button", name="Confirm profile").click()
        expect(modal).to_contain_text(f"`{CHECK_COMMAND}` in .: exit 0 after ")
        expect(modal).to_contain_text("Proposed by the check finder")
        expect(modal.get_by_role("heading", name="End of its output")).to_be_visible()
        expect(modal.locator("pre", has_text="Ran 1 test")).to_be_visible()
        use = modal.get_by_role("button", name="Use this check command")
        skip = modal.get_by_role("button", name="Do not use it")
        for button in (use, skip):
            assert button.bounding_box()["height"] >= 24
        use.focus()
        page.keyboard.press("Tab")
        expect(skip).to_be_focused()
        skip.click()
        expect(modal).to_contain_text("Check command: none yet (not saved).")
        expect(modal.get_by_role("button", name="New Change")).to_be_visible()
        assert "check:." not in Store.open(folder).read_profile().entries
        assert not [call for call in hub.calls[len(before) :] if call[0] in {"ruleset", "create", "label"}]


@pytest.mark.browser
def test_finish_setup_on_a_registered_clone_changes_its_ruleset_and_says_what_is_missing(
    hub, registered_setup_page, pds, monkeypatch
):
    """A registered row's Finish setup opens the dialog on its folder; the rules list shows the conflict and the
    advice, ticked changes reach the ruleset; with the chat server declined the ending says it isn't ready and offers
    no New Change; Tab stays inside the dialog."""
    page, row, folder = registered_setup_page
    expect(row.get_by_role("button", name="Finish setup")).to_be_visible()
    expect(row.get_by_role("list", name="Failed readiness checks")).to_be_visible()
    monkeypatch.setattr(project.readiness, "ready", lambda *_a, **_k: [])
    held: list[Any] = []

    def hold(route: Any) -> None:  # the probe answers once the dialog is seen open
        held.append(route)

    page.route("**/onboarding/probe", hold)
    row.get_by_role("button", name="Finish setup").click()
    modal = pds.modal(page)
    while not held:
        page.wait_for_timeout(50)
    expect(modal).to_be_visible()
    page.unroute("**/onboarding/probe", hold)
    held[0].continue_()
    expect(modal).to_contain_text("registered here")
    for _ in range(12):  # past the last control focus goes to the browser (body), never to the page behind
        page.keyboard.press("Tab")
        assert modal.evaluate("m => m.contains(document.activeElement) || document.activeElement === document.body")
    modal.get_by_role("checkbox", name="Protect the default branch (opt-in: it has history)").check()
    expect(modal.locator(".rules")).to_contain_text("conflicts: Delivery needs")
    modal.locator(".rules").get_by_role("checkbox", name=re.compile("approv")).check()
    modal.get_by_role("checkbox", name="Register Delivery's chat server in .mcp.json").uncheck()
    modal.get_by_role("button", name="Check and continue").click()
    expect(modal).to_contain_text(
        "change ruleset 7 of the default branch: allow merge commits in its pull-request rule; require no approvals"
    )
    expect(modal).to_contain_text("save the merge method merge for this project")
    expect(modal).to_contain_text("Nothing is published.")  # an existing clone: nothing is created or published
    modal.get_by_role("button", name="Set up proj", exact=True).click()
    expect(modal).to_contain_text("Found so far: Lint. unresolved check names: codeql.yml")
    expect(modal.get_by_role("button", name="Confirm profile")).to_be_visible()
    expect(row).to_have_count(1)
    expect(row.locator("p-tag", has_text="Not fully added")).to_be_visible()  # the page's next poll
    expect(row).to_contain_text("Waits for you to confirm its profile")
    expect(row.get_by_role("button", name="Finish setup", include_hidden=True)).to_have_count(0)
    assert row.get_by_role("list", name="Failed readiness checks", include_hidden=True).count() == 0
    expect(page.get_by_role("heading", name="Not added yet", include_hidden=True)).to_have_count(0)
    modal.get_by_role("button", name="Close").click()
    row.get_by_role("button", name="Confirm profile").click()
    modal.get_by_role("button", name="Confirm profile").click()
    expect(modal.locator(".facts")).to_contain_text("Registered: yes")
    expect(modal.locator(".facts")).to_contain_text("Profile confirmed: yes")
    expect(modal.locator(".facts")).to_contain_text("Ready for Delivery: no")
    expect(modal).to_contain_text("chats can't reach Delivery")
    expect(modal.get_by_role("button", name="New Change")).to_have_count(0)
    modal.get_by_role("button", name="Close").click()
    expect(row.locator("p-tag", has_text="Not fully added")).to_have_count(0)
    pull = hub.rulesets["ada/proj"][7]["rules"][2]["parameters"]
    assert (sorted(pull["allowed_merge_methods"]), pull["required_approving_review_count"]) == (["merge", "squash"], 0)
    assert Store.open(folder).read_config().prefs.merge_method == MergeMethod.MERGE


def test_a_registered_clone_is_found_through_a_linked_path(hub, jobs, tmp_path):
    folder = committed_clone(hub, tmp_path, "ada/proj")
    entry = registry.register(folder)
    (tmp_path / "linked").symlink_to(tmp_path)
    found = jobs.probe({"kind": "folder", "folder": str(tmp_path / "linked" / "proj")})
    assert found["registered"] == entry.id
    assert "register" not in found["stages"]


def test_a_ruleset_write_whose_answer_was_lost_is_read_back_on_resume_and_not_sent_again(hub, jobs, tmp_path,
                                                                                           monkeypatch):  # fmt: skip
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})

    def lost(*args: Any) -> None:
        hub.write(*args)
        said = "gh timed out"
        raise TimeoutError(said)

    monkeypatch.setattr(branch_rules, "create", lost)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(info, "protection")["state"] == "failed"
    info = settle(jobs, jobs.resume(info["id"])["id"])
    assert stage(info, "protection")["result"] == {"ruleset": 1, "created": True, "read_back": True}
    assert [c[0] for c in hub.calls].count("ruleset") == 1


def test_a_github_start_whose_folder_holds_another_repository_is_refused(hub, jobs, tmp_path):
    hub.add("ada/other", commits=True)
    hub.add("ada/wanted", commits=True)
    onboarding_git.clone(tmp_path, "https://github.com/ada/other.git", "wanted", Access.LOCAL)
    found = jobs.probe({"kind": "github", "repository": "ada/wanted", "folder": str(tmp_path / "wanted")})
    assert found["refusal"].startswith(f"{tmp_path.resolve() / 'wanted'} is a clone of ada/other, not of ada/wanted")


def test_a_first_commit_interrupted_on_either_side_of_the_commit_resumes_with_its_ci(hub, jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    real, calls = onboarding_git.first_commit, []

    def interrupted(path: Path, message: str) -> str:
        calls.append(path)
        if len(calls) == 1:  # the starter files are written, the commit isn't
            said = "killed before the commit"
            raise RuntimeError(said)
        real(path, message)
        said = "killed after the commit, before its result was recorded"
        raise RuntimeError(said)

    monkeypatch.setattr(onboarding_git, "first_commit", interrupted)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(info, "commit")["state"] == "failed"
    assert stage(info, "commit")["detail"] == "RuntimeError: killed before the commit"
    edited = "# demo\n\nWhat this project is for.\n"
    (Path(found["folder"]) / "README.md").write_text(edited)
    info = settle(jobs, jobs.resume(info["id"])["id"])
    assert stage(info, "commit")["detail"] == "RuntimeError: killed after the commit, before its result was recorded"
    info = settle(jobs, jobs.resume(info["id"])["id"])
    assert stage(info, "commit")["result"] == {"sha": git(Path(found["folder"]), "rev-parse", "HEAD"), "ci": True}
    checks = [r for r in hub.rulesets["ada/demo"][1]["rules"] if r["type"] == "required_status_checks"]
    assert checks[0]["parameters"]["required_status_checks"] == [{"context": "CI"}]
    assert git(hub.remotes / "ada/demo.git", "show", "main:README.md", strip=False) == edited


def test_a_profile_whose_publication_fails_fails_its_stage_and_retry_saves_it(hub, jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    notices = ["the shared settings could not be published: offline; kept here"]
    real = Store.write_profile

    def write(self: Store, *args: Any, **kwargs: Any) -> str:
        said = real(self, *args, **kwargs)
        return notices.pop() if notices else said

    monkeypatch.setattr(Store, "write_profile", write)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert (
        stage(info, "profile")["detail"] == "StageError: the shared settings could not be published: offline; kept here"
    )
    info = settle(jobs, jobs.resume(info["id"])["id"])
    assert stage(info, "profile")["state"] == "done"
    assert hub.repos


def test_an_author_chosen_for_an_unborn_clone_is_written_before_its_first_commit(hub, jobs, tmp_path):
    hub.add("ada/ledger")
    Path(os.environ["HOME"], ".gitconfig").write_text(
        f'[url "{hub.remotes}/"]\n\tinsteadOf = https://github.com/\n'  # no [user]: Git has no author here
    )
    folder = tmp_path / "ledger"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", "https://github.com/ada/ledger.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["author_missing"] is True
    assert found["stages"][:2] == ["git", "commit"]
    run(jobs, plan_for(found, author={"name": "Ada", "email": "ada@example.com"}))
    assert git(folder, "log", "-1", "--format=%an <%ae>") == "Ada <ada@example.com>"


def test_rules_only_listed_for_github_keep_the_project_from_being_ready_with_their_link(hub, jobs, tmp_path):
    folder = committed_clone(hub, tmp_path, "ada/proj")
    hub.classic["ada/proj"] = {"required_linear_history": {"enabled": True}}
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["rules"]["links"] == {"classic": "https://github.com/ada/proj/settings/branches"}
    info = run(jobs, plan_for(found, method="squash"))
    assert stage(info, "protection")["result"] == {"applied": False, "listed": True}
    assert [c for c in hub.calls if c[0] == "ruleset"] == []
    end = stage(info, "end")["result"]
    assert end["ready"] is False
    link = "https://github.com/ada/proj/settings/branches"
    assert [m for m in end["missing"] if m.startswith("rules: ")] == [
        f"rules: {i['sentence']}; change it on GitHub: {link}"
        for i in found["rules"]["items"] if i["key"] in found["rules"]["needs"] and not i["holds"]
    ]  # fmt: skip


@pytest.mark.usefixtures("hub")
def test_a_project_whose_host_failed_to_load_is_not_ready(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    register = jobs.machine.register

    def failing(path: Path) -> Any:
        project = register(path)
        project.info = lambda: {"state": "failed", "reason": "another host holds its lock"}
        return project

    monkeypatch.setattr(jobs.machine, "register", failing)
    end = stage(run(jobs, plan_for(found, repository="ada/demo")), "end")["result"]
    assert (end["ready"], end["missing"][0]) == (False, "project: failed: another host holds its lock")


@pytest.mark.parametrize("phase", ["transfer", "checkout"])
def test_a_clone_gets_the_chosen_author_and_an_interrupted_clone_is_finished(hub, jobs, tmp_path, monkeypatch, phase):
    hub.add("ada/meter", commits=True)
    Path(os.environ["HOME"], ".gitconfig").write_text(f'[url "{hub.remotes}/"]\n\tinsteadOf = https://github.com/\n')
    real = onboarding_git.clone

    def interrupted(parent: Path, url: str, name: str, _access: Access) -> Path:
        if phase == "checkout":
            git(parent, "clone", "-q", "--no-checkout", url, name)
        else:
            (parent / name).mkdir()
            git(parent / name, "init", "-q", "-b", "main")
            git(parent / name, "remote", "add", "origin", url)
        monkeypatch.setattr(onboarding_git, "clone", real)
        said = f"the clone was killed during its {phase}"
        raise RuntimeError(said)

    monkeypatch.setattr(onboarding_git, "clone", interrupted)
    found = jobs.probe({"kind": "github", "repository": "ada/meter", "folder": str(tmp_path / "meter")})
    assert found["stages"][:2] == ["folder", "git"]
    info = run(jobs, plan_for(found, protect=False, author={"name": "Ada", "email": "ada@example.com"}))
    assert stage(info, "folder")["state"] == "failed"
    assert stage(info, "folder")["detail"] == f"RuntimeError: the clone was killed during its {phase}"
    info = settle(jobs, jobs.resume(info["id"])["id"])
    if info["waiting"]:
        info = settle(jobs, jobs.answer(info["id"], "profile", {})["id"])
    folder = tmp_path / "meter"
    assert git(folder, "rev-parse", "HEAD") == git(hub.remotes / "ada/meter.git", "rev-parse", "main")
    assert git(folder, "config", "user.name") == "Ada"
    assert (folder / "README.md").read_text() == "# seeded\n"
    assert git(folder, "status", "--porcelain") == ""


@pytest.mark.usefixtures("hub")
def test_a_pending_profile_repair_is_published_on_retry(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    published = []
    pending = SimpleNamespace(profile=Profile(version=4))
    monkeypatch.setattr(onboarding_stages.profile_repair, "pending", lambda _store: pending)
    monkeypatch.setattr(setup_profile, "publish_repair", lambda store, r, _say, *, resumed: published.append(
        (r, resumed)) or not store.write_profile(r.profile))  # fmt: skip
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert (stage(info, "profile")["result"], published) == ({"version": 4}, [(pending, True)])


@pytest.mark.usefixtures("hub")
def test_the_profile_step_shows_readinesss_notes_and_the_probe_reports_an_old_task(jobs, tmp_path, monkeypatch):
    note = "The saved profile cannot be read (X); detecting a new one."
    real = setup_profile.saved
    monkeypatch.setattr(setup_profile, "saved", lambda store, say: say(note) or real(store, say))
    folder = tmp_path / "demo"
    (folder / ".vscode").mkdir(parents=True)
    (folder / ".vscode" / "tasks.json").write_text(json.dumps({"tasks": [{"label": setup.TASK}]}))
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert found["old_task"] is True
    info = settle(jobs, jobs.start(plan_for(found, repository="ada/demo"))["id"])
    assert info["waiting"]["notes"] == [note]


def test_github_launches_and_the_push_run_as_the_repositorys_account_with_its_token_kept_out(
    fake_gh, git_launches, tmp_path
):
    """The account TD-402 names for boecht's repository writes it, though gh's active account is maba-pag."""
    view = {"nameWithOwner": "boecht/demo", "isEmpty": True, "defaultBranchRef": {"name": ""},
            "mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": True,
            "visibility": "PRIVATE", "id": "R_1"}  # fmt: skip
    body = branch_rules.new_ruleset("main", require_ci=False)
    fake_gh.set({"github.com": {"maba-pag": "success", "boecht": "success"}}, {"github.com": "maba-pag"},
                [{"has": ["repo", "create"], "out": ""}, {"has": ["repo", "view"], "out": view},
                 {"has": ["rulesets"], "out": {**body, "id": 1}}])  # fmt: skip
    remote, folder = tmp_path / "remote.git", tmp_path / "demo"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", str(remote))
    (folder / "README.md").write_text("# demo\n")
    onboarding_git.write_author(folder, "Ada", "ada@example.com")
    onboarding_git.first_commit(folder, "First commit")
    job = onboarding_job.Job({"id": "j", "plan": {"repository": "boecht/demo", "folder": str(folder)}, "stages": []},
                             [], lambda _t: None, lambda: "")  # fmt: skip
    client = onboarding_stages._client(job)  # noqa: SLF001 - the stages' own client
    assert repo_target.create(client, "boecht", "demo", "private").visibility == "private"
    branch_rules.create(client, "boecht/demo", body)
    onboarding_git.push_first(folder, onboarding_stages._access(job))  # noqa: SLF001
    writes = [c for c in fake_gh.calls() if c["argv"][:1] != ["auth"]]
    assert {c["GH_TOKEN"] for c in writes} == {"tok-boecht"}
    assert [env.get("GH_TOKEN") for argv, env in git_launches.seen if "push" in argv] == ["tok-boecht"]
    assert not any("tok-" in arg for c in fake_gh.calls() for arg in c["argv"])
    assert not any("tok-" in arg for argv, _ in git_launches.seen for arg in argv)


def test_a_url_on_another_host_is_no_github_repository(jobs):
    for other in ("https://gitlab.com/ada/meter", "https://gitlab.com?@github.com/ada/meter"):
        with pytest.raises(OnboardingError, match=r"not a repository on github\.com"):
            jobs.probe({"kind": "github", "repository": other})


def test_a_clone_whose_origin_names_a_user_is_that_repositorys_clone(hub, jobs, tmp_path):
    hub.add("ada/meter", commits=True)
    folder = Path(onboarding_git.clone(tmp_path, "https://github.com/ada/meter.git", "meter", Access.LOCAL))
    git(folder, "remote", "set-url", "origin", "https://ada@github.com/ada/meter.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert (found["refusal"], found["repository"], found["entry"]) == ("", "ada/meter", "E2")


def test_the_preflight_reads_the_identity_the_first_commit_will_use(hub, jobs, tmp_path):
    """Only the HTTPS URL picks boecht's identity here: with an SSH origin the first commit is the default one's,
    which signs with a key that can't be read, so the preflight must stop on it."""
    hub.add("boecht/ledger")
    home = Path(os.environ["HOME"])
    (home / ".gitconfig").write_text(
        "[user]\n\tname = maba\n\temail = m@example.com\n\tsigningkey = /nonexistent/key.pub\n"
        "[commit]\n\tgpgsign = true\n[gpg]\n\tformat = ssh\n"
        '[includeIf "hasconfig:remote.*.url:https://github.com/boecht/**"]\n\tpath = id-boecht\n'
    )
    (home / "id-boecht").write_text("[user]\n\tname = boecht\n\temail = b@example.com\n[commit]\n\tgpgsign = false\n")
    folder = tmp_path / "ledger"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", "git@github.com:boecht/ledger.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    problems = onboarding_probe.preflight(plan_for(found))
    assert [p.split(":")[0] for p in problems] == ["commit signing"]


def test_blank_author_fields_stop_the_preflight(hub, jobs, tmp_path):
    hub.add("ada/ledger")
    Path(os.environ["HOME"], ".gitconfig").write_text(f'[url "{hub.remotes}/"]\n\tinsteadOf = https://github.com/\n')
    folder = tmp_path / "ledger"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", "https://github.com/ada/ledger.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    problems = onboarding_probe.preflight(plan_for(found, author={"name": " ", "email": ""}))
    assert [p.split(":")[0] for p in problems] == ["git identity"]


def test_a_folder_start_without_a_folder_is_refused(jobs):
    for start in ({"kind": "folder"}, {"kind": "folder", "folder": "  "}):
        with pytest.raises(OnboardingError, match="name the folder"):
            jobs.probe(start)


@pytest.mark.usefixtures("hub")
def test_a_blank_author_is_not_written_and_a_half_named_one_stops_the_preflight(jobs, tmp_path):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    half = plan_for(found, repository="ada/demo", author={"name": "Ada", "email": " "})
    assert onboarding_probe.preflight(half) == ["git author: name both the author's name and email, or neither"]
    info = run(jobs, plan_for(found, repository="ada/demo", author={"name": "", "email": ""}))
    assert stage(info, "commit")["state"] == "done"


@pytest.mark.usefixtures("hub")
def test_a_repository_other_than_the_folders_origin_stops_the_preflight(jobs, tmp_path):
    folder = tmp_path / "meter"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", "https://github.com/ada/meter.git")
    found = jobs.probe({"kind": "folder", "folder": str(folder)})
    assert "repository" in found["stages"]
    problems = onboarding_probe.preflight(plan_for(found, repository="ada/other"))
    assert [p.split(":")[0] for p in problems] == ["origin"]


def test_a_new_plan_for_an_unfinished_destination_runs_with_the_new_choices(hub, jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    real = onboarding_git.push_first

    def once(_path: Path, _access: Access) -> None:
        monkeypatch.setattr(onboarding_git, "push_first", real)
        said = "the push failed"
        raise RuntimeError(said)

    monkeypatch.setattr(onboarding_git, "push_first", once)
    first = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(first, "push")["state"] == "failed"
    again = jobs.probe({"kind": "folder", "folder": found["folder"]})
    assert again["job"]["id"] == first["id"]
    info = run(jobs, plan_for(again, protect=False))
    assert (info["ended"], info["plan"]["protect"]) == ("done", False)
    assert not hub.rulesets.get("ada/demo")


@pytest.mark.usefixtures("hub")
def test_the_ending_waits_for_a_new_hosts_readiness(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    register = jobs.machine.register

    def checking(path: Path) -> Any:
        project, ready = register(path), None  # its host's check still runs in the background

        def checked() -> None:
            nonlocal ready
            ready = ["first commit: none yet"]

        project._ready = checked  # noqa: SLF001
        project.info = lambda: {"state": "loaded", "ready": ready, "blocked": "", "setup": ""}
        return project

    monkeypatch.setattr(jobs.machine, "register", checking)
    end = stage(run(jobs, plan_for(found, repository="ada/demo")), "end")["result"]
    assert (end["ready"], end["missing"]) == (False, ["readiness: first commit: none yet"])


@pytest.mark.usefixtures("hub")
def test_a_push_that_landed_before_it_was_tracked_is_tracked_on_resume(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})

    def landed(path: Path, _access: Access) -> None:
        git(path, "push", "origin", "HEAD")  # the remote took it; the process ended before -u saved the tracking
        said = "the push was cut short"
        raise RuntimeError(said)

    monkeypatch.setattr(onboarding_git, "push_first", landed)
    info = run(jobs, plan_for(found, repository="ada/demo"))
    assert stage(info, "push")["state"] == "failed"
    settle(jobs, jobs.resume(info["id"])["id"])
    assert git(Path(found["folder"]), "rev-parse", "--abbrev-ref", "@{u}") == "origin/main"


def test_a_folder_with_its_own_commits_and_no_origin_is_no_clone_of_a_repository(hub, jobs, tmp_path):
    hub.add("ada/meter", commits=True)
    folder = tmp_path / "meter"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "commit", "-q", "--allow-empty", "-m", "mine")
    found = jobs.probe({"kind": "github", "repository": "ada/meter", "folder": str(folder)})
    assert "has commits of its own and no origin" in found["refusal"]


@pytest.mark.browser
@pytest.mark.usefixtures("hub")
def test_choices_changed_during_the_check_are_checked_again(tmp_path, monkeypatch, pds):
    with served(monkeypatch, pds) as (page, base, _machine):
        _opener, modal, _found = new_project_choices(page, base, pds, tmp_path / "demo")
        held: list[Any] = []

        def hold(route: Any) -> None:  # answered once Name changed
            held.append(route)

        page.route("**/onboarding/preflight", hold)
        modal.get_by_role("button", name="Check and continue").click()
        while not held:
            page.wait_for_timeout(50)
        modal.get_by_role("textbox", name="Name").fill("other")
        held[0].continue_()
        expect(modal).to_contain_text("The choices changed during the check: check them again.")
        expect(modal.get_by_role("button", name="Check and continue")).to_be_visible()


def test_a_label_the_repository_has_in_another_case_is_not_created_again(monkeypatch):
    made: list[str] = []
    monkeypatch.setattr(repo_target, "labels", lambda _c, _r: {"bug"})
    monkeypatch.setattr(repo_target, "create_label", lambda _c, _r, name: made.append(name))
    plan = {"repository": "ada/demo", "labels": ["Bug", "release:minor"]}
    job = onboarding_job.Job({"id": "j", "plan": plan, "stages": []}, [], lambda _t: None, lambda: "")
    job.context["client"] = None
    assert (onboarding_stages.labels(job), made) == ({"created": ["release:minor"]}, ["release:minor"])


@pytest.mark.browser
def test_a_failed_status_read_is_tried_again_while_the_dialog_is_open(tmp_path, monkeypatch, pds):
    held, gone, real = threading.Event(), threading.Event(), onboarding_stages.STAGES["git"]
    monkeypatch.setitem(onboarding_stages.STAGES, "git", lambda job: held.set() or (gone.wait(30) and real(job)))
    with served(monkeypatch, pds) as (page, base, machine):
        try:
            found = machine.onboarding.probe(
                {"kind": "new", "name": "demo", "github": False, "folder": str(tmp_path / "demo")}
            )
            machine.onboarding.start(plan_for(found, repository="", author={"name": "Ada", "email": "ada@example.com"}))
            held.wait(30)
            failed: list[Any] = []

            def once(route: Any) -> None:  # the host doesn't answer the first read
                if failed:
                    route.fallback()
                else:
                    failed.append(route)
                    route.abort()

            page.route("**/onboarding/jobs/*", once)
            page.goto(f"{base}/projects#token=t")
            page.get_by_role("listitem", name="demo").get_by_role("button", name="Show progress").click()
            modal = pds.modal(page)
            while not failed:
                page.wait_for_timeout(50)
        finally:
            gone.set()
        expect(modal).to_contain_text("Set up on this Mac only")


@pytest.mark.usefixtures("hub")
def test_a_new_run_for_a_folder_replaces_its_unfinished_one(jobs, tmp_path, monkeypatch):
    found = jobs.probe({"kind": "new", "name": "demo", "github": False, "folder": str(tmp_path / "demo")})
    real = onboarding_git.first_commit

    def once(_path: Path, _message: str) -> str:
        monkeypatch.setattr(onboarding_git, "first_commit", real)
        said = "the commit failed"
        raise RuntimeError(said)

    monkeypatch.setattr(onboarding_git, "first_commit", once)
    local = run(jobs, plan_for(found, repository=""))
    assert stage(local, "commit")["state"] == "failed"
    again = jobs.probe({"kind": "folder", "folder": found["folder"], "github": True})
    published = run(jobs, plan_for(again, repository="ada/demo"))
    assert published["ended"] == "done"
    assert jobs.get(local["id"]).receipt["ended"] == "replaced"
    assert jobs.listed() == []
    with pytest.raises(OnboardingError, match="replaced by a newer one"):  # a dialog still open on the old run
        jobs.resume(local["id"])


@pytest.mark.parametrize(
    ("left", "git", "entry", "said"),
    [
        (["folder", "git", "commit", "repository", "push", "ci"], "none", "E5", (True, True)),
        (["git", "protection"], "commits", "E2", (False, False)),  # only the author is written
        (["git", "push", "protection"], "unborn", "E4b", (False, False)),  # the push stage pulls
        (["git", "commit", "push"], "unborn", "E4a", (True, True)),
        (["repository", "push"], "commits", "E3b", (True, True)),
        (["folder", "protection"], "none", "E1", (True, False)),
    ],
)
def test_the_start_button_names_what_the_stages_create_and_publish(left, git, entry, said):
    assert onboarding_probe.effects(left, git, entry) == said


def test_a_file_two_consents_write_is_said_once(tmp_path, monkeypatch):
    def writing(*_a: Any, **_k: Any) -> None:
        for line in ("written: .mcp.json", "written: .mcp.json", "written: .vscode/settings.json"):
            _a[3](line)

    monkeypatch.setattr(setup, "write_project_files", writing)
    job = onboarding_job.Job({"id": "j", "plan": {"folder": str(tmp_path)}, "stages": []}, [], lambda _t: None,
                             lambda: "")  # fmt: skip
    assert onboarding_stages.files(job) == {"said": ["written: .mcp.json", "written: .vscode/settings.json"]}


@pytest.mark.browser
def test_a_run_that_leaves_the_list_takes_no_focus_to_another(tmp_path, monkeypatch, pds):
    author = {"name": "Ada", "email": "ada@example.com"}
    with served(monkeypatch, pds) as (page, base, machine):
        ids = []
        for name in ("alpha", "beta"):
            found = machine.onboarding.probe({"kind": "new", "name": name, "github": False,
                                              "folder": str(tmp_path / name)})  # fmt: skip
            ids.append(settle(machine.onboarding, machine.onboarding.start(plan_for(found, author=author))["id"])["id"])
        page.goto(f"{base}/projects#token=t")
        alpha = page.get_by_role("listitem", name="alpha").get_by_role("button", name="Publish")
        alpha.focus()
        gone = machine.onboarding.get(ids[0])
        gone.receipt["ended"] = "published"  # published from another tab
        gone.save()
        expect(page.get_by_role("listitem", name="alpha")).to_have_count(0)  # the page's next poll
        beta = page.get_by_role("listitem", name="beta")
        assert not beta.evaluate("li => li.contains(document.activeElement)")


@pytest.mark.browser
def test_a_folder_with_files_is_published_only_after_the_secrets_tick(hub, tmp_path, monkeypatch, pds):
    """E3 through the dialog: the warning shows, Check and continue waits for its tick, and the files are published."""
    folder = tmp_path / "keep"
    folder.mkdir()
    (folder / "app.py").write_text("print(1)\n")
    with served(monkeypatch, pds) as (page, base, _machine):
        page.goto(f"{base}/projects#token=t")
        page.get_by_role("button", name="Add a project").click()
        modal = pds.modal(page)
        modal.get_by_role("radio", name="A folder on this Mac").check()
        modal.get_by_role("textbox", name="Folder").fill(str(folder))
        modal.get_by_role("button", name="Look").click()
        expect(modal).to_contain_text("Every file in the folder is committed")
        modal.get_by_role("textbox", name="Owner").fill("ada")
        modal.get_by_role("button", name="Check and continue").click()
        expect(modal).to_contain_text("Tick that you checked the folder for secrets first.")
        modal.get_by_role("checkbox", name="I checked the folder: no secrets in it").check()
        modal.get_by_role("button", name="Check and continue").click()
        modal.get_by_role("button", name="Create and set up keep").click()
        modal.get_by_role("button", name="Confirm profile").click()
        expect(modal.locator(".facts")).to_contain_text("Registered: yes")
    pushed = git(hub.remotes / "ada/keep.git", "ls-tree", "-r", "--name-only", "main").split("\n")
    assert pushed == [".github/workflows/ci.yml", "app.py"]  # the folder's files as they are: no README added


def test_only_a_new_private_protected_repository_is_checked_against_the_plan(jobs, hub, tmp_path, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(repo_target, "private_rules_limit", lambda _c, owner: asked.append(owner) or "free plan")
    found = jobs.probe({"kind": "new", "name": "demo", "folder": str(tmp_path / "demo")})
    plan = plan_for(found, repository="ada/demo")
    assert onboarding_probe.protect_limit(plan) == "free plan"
    assert onboarding_probe.protect_limit(plan | {"visibility": "public"}) == ""
    assert onboarding_probe.protect_limit(plan | {"protect": False}) == ""
    hub.add("ada/meter", commits=True)
    clone = Path(onboarding_git.clone(tmp_path, "https://github.com/ada/meter.git", "meter", Access.LOCAL))
    assert onboarding_probe.protect_limit(plan_for(jobs.probe({"kind": "folder", "folder": str(clone)}))) == ""
    assert asked == ["ada"]
    info = run(jobs, plan | {"protect": False, "protect_why": "free plan"})
    assert stage(info, "protection")["result"] == {"applied": False, "why": "free plan"}
    assert not hub.rulesets.get("ada/demo")


@pytest.mark.browser
@pytest.mark.usefixtures("hub")
def test_a_new_private_repository_its_plan_cant_protect_is_confirmed_without_a_ruleset(tmp_path, monkeypatch, pds):
    why = "GitHub's free plan of ada allows no branch rules on a private repository: make it public, or upgrade"
    monkeypatch.setattr(repo_target, "private_rules_limit", lambda _c, _owner: why)
    with served(monkeypatch, pds) as (page, base, _machine):
        _opener, modal, _found = new_project_choices(page, base, pds, tmp_path / "demo")
        modal.get_by_role("button", name="Check and continue").click()
        expect(modal).to_contain_text(f"add no branch protection: {why}")
        expect(modal).not_to_contain_text("add a ruleset")
