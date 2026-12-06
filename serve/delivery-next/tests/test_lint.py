"""The builder's lint at submit (TD-87): real linters on temporary repositories."""

import asyncio
import contextlib
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from owlbear_quality import run as runner

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.profile_record import Profile, ProfileEntry
from owlbear_delivery_next.change_flow import worktree
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import lint, processes
from owlbear_delivery_next.runtimes import sdk_adapter
from owlbear_delivery_next.runtimes.results import ACCEPTED, ENDED, Gate
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import profile

RUFF = '[tool.ruff]\nline-length = 100\n\n[tool.ruff.lint]\nselect = ["F"]\n'


def commit(work: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    for args in (("add", "-A"), ("commit", "-qm", "work")):
        subprocess.run(  # noqa: S603 - Inline fixture Git add/commit loop owns argv and temporary repository paths; no shell.
            [resolve_git_executable(), *args], cwd=work, check=True, capture_output=True
        )


def head(work: Path) -> str:
    return worktree.head(work)


def gate(work: Path, since: str, log: list[dict], commands: tuple[tuple[str, ...], ...] = ()) -> Gate:
    cfg = sdk_adapter.Session(
        StepKind.BUILD,
        work,
        "s1",
        "m",
        resume=False,
        policy=Policy(work),
        observe=lambda: worktree.observe(work, "main", since),
        checks=("true",),
        lint_commands=commands,
    )
    return Gate(cfg, Run("s1"), lambda **e: log.append(e), lambda: None)


def submit(g: Gate) -> tuple[str, bool]:
    return g.call(tools.SUBMIT, {"summary": "Work.", "checks": [{"command": "true", "exit_code": 0}]})


def tool(folder: Path, name: str, script: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def real_ruff(monkeypatch) -> None:
    """The package's own ruff, found on PATH; no uv.lock in the temporary repository, so no uv run."""
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:/usr/bin:/bin")


@pytest.mark.usefixtures("real_ruff")
def test_a_lint_error_in_a_changed_file_refuses_the_submit_until_it_is_fixed(change_repo: Path) -> None:
    commit(change_repo, {"pyproject.toml": RUFF, "old.py": "import os\n"})
    since, log = head(change_repo), []
    commit(change_repo, {"new.py": "import sys\nx=1\n"})
    g = gate(change_repo, since, log)
    text, ok = submit(g)
    assert not ok
    assert "- lint: ruff check found problems in new.py - fix them, commit, then submit again:\n" in text
    assert "F401" in text
    assert "sys" in text
    assert "`os`" not in text  # old.py is not the task's change
    assert "- lint: ruff format found problems in new.py" in text
    commit(change_repo, {"new.py": "x = 1\n"})
    assert submit(g) == (ACCEPTED, True)
    events = [e for e in log if e["event"] == "lint"]
    assert [e["passed"] for e in events] == [False, True]
    assert events[1]["ran"] == [
        {"tool": "ruff check", "files": ["new.py"], "state": "passed"},
        {"tool": "ruff format", "files": ["new.py"], "state": "passed"},
    ]


@pytest.mark.usefixtures("real_ruff")
def test_lint_refusals_never_end_the_step_and_pass_with_lint_unresolved_after_the_limit(
    change_repo: Path, monkeypatch
) -> None:
    ran = {  # what ruff reports for new.py; the test above runs the real ruff
        "ruff check": runner.Outcome("failed", "F401 [*] `sys` imported but unused\n --> new.py:1:8\nFound 1 error."),
        "ruff format": runner.Outcome("passed", "1 file already formatted"),
    }
    monkeypatch.setattr(runner, "run", lambda _root, linter, _timeout: ran[linter.name])
    commit(change_repo, {"pyproject.toml": RUFF})
    since, log = head(change_repo), []
    commit(change_repo, {"new.py": "import sys\n"})
    g = gate(change_repo, since, log)
    assert [submit(g)[1] for _ in range(lint.REFUSALS)] == [False] * lint.REFUSALS
    assert g.run.invalid == 0  # the invalid-submit limit is not spent on lint
    assert submit(g) == (ACCEPTED, True)
    assert [e["event"] for e in log if e["event"].startswith("lint-")] == ["lint-unresolved"]


@pytest.mark.usefixtures("real_ruff")
def test_python_without_a_ruff_configuration_is_not_linted(change_repo: Path) -> None:
    since, log = head(change_repo), []
    commit(change_repo, {"new.py": "import sys\nx=1\n"})
    assert submit(gate(change_repo, since, log))[1]
    assert [e for e in log if e["event"] == "lint"] == [
        {"event": "lint", "ran": [], "skipped": ["ruff: no configuration for new.py"], "passed": True}
    ]


def test_a_deleted_or_unlintable_file_runs_no_linter(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "run", lambda *_: pytest.fail("no linter runs"))
    (tmp_path / "pyproject.toml").write_text(RUFF)
    (tmp_path / "notes.md").write_text("x\n")
    log: list[dict] = []
    assert lint.Lint(lambda **e: log.append(e)).check(tmp_path, ["gone.py", "notes.md"]) == []
    assert log == []


def test_a_broken_linter_is_reported_once_then_skipped(change_repo: Path, tmp_path: Path, monkeypatch) -> None:
    tool(tmp_path / "bin", "ruff", "echo 'ruff: panicked' >&2; exit 2")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    commit(change_repo, {"ruff.toml": "line-length = 100\n"})
    since, log = head(change_repo), []
    commit(change_repo, {"new.py": "x = 1\n"})
    g = gate(change_repo, since, log)
    text, ok = submit(g)
    assert not ok
    assert "- lint: ruff check could not run (exited 2) on new.py" in text
    assert "ruff: panicked" in text
    assert submit(g) == (ACCEPTED, True)
    skipped = [e for e in log if e["event"] == "lint-skipped"]
    assert skipped == [
        {"event": "lint-skipped", "tool": "ruff check", "reason": "exited 2"},
        {"event": "lint-skipped", "tool": "ruff format", "reason": "exited 2"},
    ]


def test_node_linters_check_their_configured_file_types_and_a_fix_passes(change_repo: Path) -> None:
    web = change_repo / "web"
    tool(web / "node_modules" / ".bin", "biome", 'echo "biome $*"; exit 1')
    tool(change_repo / "node_modules" / ".bin", "eslint", 'echo "eslint $*"; exit 0')
    commit(change_repo, {"web/biome.json": "{}", "eslint.config.js": "export default [];\n", ".gitignore": "node_*\n"})
    since, log = head(change_repo), []
    commit(
        change_repo,
        {
            "web/src/a.ts": "let a = 1\n",
            "web/app.css": "a {}\n",
            "web/data.json": "{}\n",
            "web/n.md": "x\n",
            "tool.js": "x\n",
        },
    )
    g = gate(change_repo, since, log)
    text, ok = submit(g)
    assert not ok
    assert (
        "- lint: biome found problems in web/app.css, web/data.json, web/src/a.ts"
        " - fix them, commit, then submit again:\n"
    ) in text
    assert "biome check --colors=off --no-errors-on-unmatched app.css data.json src/a.ts" in text
    ran = next(e for e in log if e["event"] == "lint")["ran"]
    assert ran == [
        {"tool": "biome", "files": ["web/app.css", "web/data.json", "web/src/a.ts"], "state": "failed"},
        {"tool": "eslint", "files": ["tool.js", "web/src/a.ts"], "state": "passed"},
    ]
    tool(web / "node_modules" / ".bin", "biome", 'echo "biome $*"; exit 0')
    assert submit(g) == (ACCEPTED, True)
    assert [e["passed"] for e in log if e["event"] == "lint"] == [False, True]


def outside_binary(root: Path, outside: Path) -> None:
    (root / "web" / "node_modules" / ".bin").mkdir(parents=True)
    (root / "web" / "node_modules" / ".bin" / "biome").symlink_to(tool(outside, "biome", "exit 0"))


def outside_node_modules(root: Path, outside: Path) -> None:
    tool(outside / "nm" / ".bin", "biome", "exit 0")
    (root / "web").mkdir()
    (root / "web" / "node_modules").symlink_to(outside / "nm")


def outside_ancestor(root: Path, outside: Path) -> None:
    tool(outside / "web" / "node_modules" / ".bin", "biome", "exit 0")
    (outside / "web" / "biome.json").write_text("{}")
    (root / "web").symlink_to(outside / "web")


@pytest.mark.parametrize("escape", [outside_binary, outside_node_modules, outside_ancestor])
def test_a_node_linter_resolving_outside_the_repository_is_skipped(tmp_path: Path, escape) -> None:
    root, outside = tmp_path / "repo", tmp_path / "outside"
    root.mkdir()
    escape(root, outside)
    (root / "web" / "biome.json").write_text("{}")
    linters, skipped = runner.plan(root, ["web/a.ts"])
    assert linters == []
    assert skipped == ["biome for web: its executable or folder resolves outside the repository"]


def test_a_node_linter_linked_inside_the_repository_runs_from_its_real_path(tmp_path: Path) -> None:
    real = tool(tmp_path / "web" / "node_modules" / "@biomejs" / "biome" / "bin", "biome", "exit 0")
    (tmp_path / "web" / "node_modules" / ".bin").mkdir()
    (tmp_path / "web" / "node_modules" / ".bin" / "biome").symlink_to("../@biomejs/biome/bin/biome")
    (tmp_path / "web" / "biome.json").write_text("{}")
    linters, skipped = runner.plan(tmp_path, ["web/a.ts"])
    assert (skipped, [x.command[0] for x in linters]) == ([], [str(real.resolve())])


def test_linters_share_one_budget_and_later_ones_are_skipped(tmp_path: Path, monkeypatch) -> None:
    tool(tmp_path / "bin", "ruff", "exit 0")
    tool(tmp_path / "node_modules" / ".bin", "biome", "exit 0")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (tmp_path / "pyproject.toml").write_text(RUFF)
    (tmp_path / "biome.json").write_text("{}")
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "a.ts").write_text("x\n")
    clock, timeouts = [0.0], []

    def fake(_root: Path, _linter: runner.Linter, timeout: float) -> runner.Outcome:
        timeouts.append(timeout)
        clock[0] += 100
        return runner.Outcome("passed")

    monkeypatch.setattr(lint, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runner, "run", fake)
    log: list[dict] = []
    assert lint.Lint(lambda **e: log.append(e)).check(tmp_path, ["a.py", "a.ts"]) == []
    assert timeouts == [120, 80]
    assert log[0]["skipped"] == ["biome: not run, the 180 s lint budget for this submit is spent"]


def test_a_timed_out_linter_is_reported_even_when_a_detached_child_holds_its_output(
    tmp_path: Path, monkeypatch
) -> None:
    pidfile = tmp_path / "child.pid"
    child = f"import os, time; os.setsid(); open('{pidfile}', 'w').write(str(os.getpid())); time.sleep(30)"
    script = tool(
        tmp_path,
        "slow",
        f'"{sys.executable}" -c "{child}" &\nwhile [ ! -s "{pidfile}" ]; do sleep 0.05; done\nsleep 30',
    )
    monkeypatch.setattr(runner, "DRAIN", 0.5)
    started = time.monotonic()
    try:
        out = runner.run(tmp_path, runner.Linter("slow", (str(script),), PurePosixPath(), ()), 1)
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
    assert (out.state, out.reason) == ("broken", "timed out")
    assert "still holds it open" in out.output  # the drain was cut short, not ended by EOF
    assert time.monotonic() - started < 10


def test_a_linter_keeps_the_runners_session_and_its_leftover_is_found(tmp_path: Path) -> None:
    script = tool(
        tmp_path, "leave", f"echo $$ > {tmp_path}/leader; sleep 300 >/dev/null 2>&1 & echo $! > {tmp_path}/left"
    )
    code = (
        "import os; from pathlib import Path, PurePosixPath; from owlbear_quality import run as runner; "
        f"print(os.getpid(), runner.run(Path({str(tmp_path)!r}), runner.Linter('leave', ({str(script)!r},), "
        "PurePosixPath(), ())).state)"
    )
    started = time.time()
    runner = subprocess.run(  # noqa: S603 - this interpreter, leading its own session like a runner
        [sys.executable, "-c", code], check=True, capture_output=True, text=True, timeout=60, start_new_session=True
    )
    left = int((tmp_path / "left").read_text())
    try:
        pid, state = runner.stdout.split()
        assert state == "passed"
        assert (os.getpgid(left), os.getsid(left)) == (int((tmp_path / "leader").read_text()), int(pid))
        assert left in processes.members({int(pid): started})
    finally:
        with contextlib.suppress(OSError):
            os.kill(left, signal.SIGKILL)


def test_a_linter_skipped_after_breaking_twice_is_not_run_again(tmp_path: Path, monkeypatch) -> None:
    calls = tmp_path / "calls"
    tool(tmp_path / "bin", "ruff", f'echo "$1" >> "{calls}"; exit 2')
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "ruff.toml").write_text("line-length = 100\n")
    (repo / "a.py").write_text("x = 1\n")
    log: list[dict] = []
    session = lint.Lint(lambda **e: log.append(e))
    assert len(session.check(repo, ["a.py"])) == 2
    assert session.check(repo, ["a.py"]) == []
    assert session.check(repo, ["a.py"]) == []
    assert calls.read_text().split() == ["check", "format"] * 2
    assert log[-1] == {
        "event": "lint",
        "ran": [],
        "skipped": [
            "ruff check: skipped for this session, it broke twice (exited 2)",
            "ruff format: skipped for this session, it broke twice (exited 2)",
        ],
        "passed": True,
    }


def test_an_ending_during_lint_is_not_held_up_and_the_result_is_not_accepted(change_repo: Path) -> None:
    commit(change_repo, {"pyproject.toml": RUFF})
    since, log = head(change_repo), []
    commit(change_repo, {"new.py": "x = 1\n"})
    g = gate(change_repo, since, log)
    linting, release, answer = threading.Event(), threading.Event(), []
    g.lint.check = lambda *_: linting.set() or (release.wait(10) and [])
    builder = threading.Thread(target=lambda: answer.append(submit(g)))
    builder.start()
    try:
        assert linting.wait(5)
        deadline = threading.Thread(target=g.finish, args=("deadline", None, "step deadline"))
        deadline.start()
        deadline.join(2)
        assert not deadline.is_alive()
    finally:
        release.set()
        builder.join(5)
    assert answer == [(ENDED, False)]
    assert (g.run.ending, g.run.payload, g.run.head) == ("deadline", None, None)


def test_the_sdk_submit_runs_off_the_event_loop(tmp_path: Path) -> None:
    cfg = sdk_adapter.Session(
        StepKind.BUILD, tmp_path, "s1", "m", resume=False, policy=Policy(tmp_path), observe=tools.Worktree, checks=()
    )
    st = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None))  # noqa: SLF001
    ran: list[int] = []
    st.gate.call = lambda *_: ran.append(threading.get_ident()) or ("Rejected.", False)
    handler = next(t.handler for t in st.tools() if t.name == tools.SUBMIT.name)
    result = asyncio.run(handler(SimpleNamespace(arguments={})))
    assert (result.text_result_for_llm, result.result_type) == ("Rejected.", "failure")
    assert ran[0] != threading.get_ident()


def test_ruff_runs_through_uv_when_the_repository_locks_it(tmp_path: Path, monkeypatch) -> None:
    uv = tool(tmp_path / "bin", "uv", "exit 0")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (tmp_path / "pyproject.toml").write_text(RUFF)
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "ruff"\nversion = "0.16.5"\n')
    linters, skipped = runner.plan(tmp_path, ["a.py"])
    assert skipped == []
    assert [x.command[:6] for x in linters] == [(str(uv), "run", "--locked", "--offline", "--quiet", "ruff")] * 2


@pytest.mark.usefixtures("real_ruff")
def test_names_git_quotes_reach_the_gates_and_lint_as_real_paths(change_repo: Path) -> None:
    """Non-ASCII names, names with spaces and renames in either status column are read NUL-separated (#672)."""
    commit(change_repo, {"pyproject.toml": RUFF, "base.py": "import sys\n", "my file.py": "x = 1\n"})
    since, log = head(change_repo), []

    def git(*args: str) -> None:
        subprocess.run(  # noqa: S603 - git callers build fixture Git add/commit argv and repository operands; no shell.
            [resolve_git_executable(), *args], cwd=change_repo, check=True, capture_output=True
        )

    def observe() -> tools.Worktree:
        return worktree.observe(change_repo, "main", since)

    (change_repo / "base.py").rename(change_repo / "Über sicht.py")
    git("add", "-N", "Über sicht.py")  # a rename in the worktree column: " R new\0old"
    assert sorted(observe().dirty) == ["base.py", "Über sicht.py"]
    (change_repo / "my file.py").write_text("x = 2\n")
    git("add", "-A")  # staged: "R  new\0old" and "M  my file.py"
    assert sorted(observe().dirty) == ["base.py", "my file.py", "Über sicht.py"]
    git("commit", "-qm", "work")
    assert (observe().dirty, sorted(observe().changed)) == ((), ["my file.py", "Über sicht.py"])  # added since base
    text, ok = submit(gate(change_repo, since, log))
    assert not ok
    assert "F401" in text
    ran = next(e for e in log if e["event"] == "lint")["ran"][0]
    assert (ran["tool"], sorted(ran["files"]), ran["state"]) == (
        "ruff check",
        ["my file.py", "Über sicht.py"],
        "failed",
    )


def test_confirmed_lint_commands_run_at_root_with_changed_files_appended(change_repo: Path) -> None:
    script = tool(change_repo / "bin", "check", 'printf "%s\\n" "$PWD" "$@"; exit 1')
    value = f'{script} --check\n{sys.executable} -c "print(123)"'
    unconfirmed = Profile(entries={profile.LINT: ProfileEntry(state="known", value=value, evidence="detected")})
    assert profile.lint_commands(unconfirmed) == ()
    prof = profile.confirm(unconfirmed, profile.LINT, value, datetime.now(UTC))
    commands = profile.lint_commands(prof)
    assert commands == ((str(script), "--check"), (sys.executable, "-c", "print(123)"))
    commit(change_repo, {"notes.md": "before\n"})
    since = head(change_repo)
    commit(change_repo, {"notes.md": "after\n", "-odd name.md": "text\n"})
    log = []
    text, ok = submit(gate(change_repo, since, log, commands))
    assert not ok
    assert f"{change_repo}\n--check\n./-odd name.md\nnotes.md" in text
    assert [r["state"] for r in next(e for e in log if e["event"] == "lint")["ran"]] == ["failed", "passed"]
