"""The shared checkout at ``~/.owlbear/data`` and its clone request."""

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.commands import cli
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import codebase, data_place, data_repo, git_run, local_home
from owlbear_delivery_next.local_system.storage_io import open_lock
from owlbear_delivery_next.machine_host import app, project, serve
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store import registry


def git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always"]
    return subprocess.run(  # noqa: S603 - git callers build fixture Git add/clone/commit/config argv and repository operands; no shell.
        [resolve_git_executable(), *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def bare(tmp_path: Path, name: str) -> str:
    """A remote with one commit; its file:// address."""
    path, seed = tmp_path / f"{name}.git", tmp_path / f"{name}-seed"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(path))
    git(tmp_path, "clone", "-q", str(path), str(seed))
    (seed / "config.json").write_text("{}\n")
    git(seed, "add", "config.json")
    git(seed, "commit", "-qm", "start")
    git(seed, "push", "-q", "origin", "HEAD")
    return path.as_uri()


@pytest.fixture
def url(tmp_path: Path) -> str:
    return bare(tmp_path, "owlbear-data")


def home() -> Path:
    return local_home.root()


def record() -> dict[str, str] | None:
    path = data_place.pointer()
    return json.loads(path.read_text()) if path.exists() else None


def clones() -> list[str]:
    return sorted(p.name for p in home().glob(".data-clone-*"))


def test_host_start_uses_the_checkout_at_the_fixed_place_without_a_record(url: str) -> None:
    home().mkdir(parents=True, exist_ok=True)
    git(home(), "clone", "-q", url, "data")
    place = data_place.default().resolve()
    assert data_repo.locate() == data_repo.DataRepo(place)
    assert record() is None  # reading never writes
    assert data_place.provision(clone=False) == (data_repo.DataRepo(place), "")
    assert record() is None
    assert data_place.describe().line == f"shared data: {place}"


def test_a_default_place_that_is_no_checkout_is_refused_and_left_alone() -> None:
    (data_place.default() / "notes").mkdir(parents=True)
    with pytest.raises(data_repo.DataRepoError, match="not a git repository's top folder"):
        data_repo.locate()
    with pytest.raises(data_repo.DataRepoError, match="move it away"):
        data_place.provision(clone=False)
    assert (record(), sorted(p.name for p in data_place.default().iterdir())) == (None, ["notes"])
    assert cli.main(["data"]) == 1


def test_data_url_clones_into_the_default_place_through_a_hidden_sibling(url: str, capsys) -> None:
    assert cli.main(["data", url]) == 0
    place = data_place.default().resolve()
    assert f"Cloned {url} into {data_place.default()}" in capsys.readouterr().out
    assert record() is None
    assert ((place / "config.json").read_text(), clones()) == ("{}\n", [])
    assert data_repo.locate() == data_repo.DataRepo(place)


def test_a_failed_clone_is_reported_from_its_pending_request(tmp_path: Path, capsys) -> None:
    gone = (tmp_path / "gone.git").as_uri()
    assert cli.main(["data", gone]) == 1
    assert "Not set: DataRepoError: cloning" in capsys.readouterr().out
    kept = record()
    assert kept is not None
    assert (set(kept), kept["remote"], clones(), data_place.default().exists()) == (
        {"remote", "failed"},
        gone,
        [],
        False,
    )
    with pytest.raises(data_repo.DataRepoError, match=f"{gone} is not cloned yet: "):
        data_repo.locate()
    assert data_place.describe().problem == (
        f"DataRepoError: the shared repository {gone} is not cloned yet: {kept['failed']}"
    )
    assert data_place.provision(clone=False) == (None, f"the shared repository {gone} is not cloned yet")


@pytest.mark.parametrize("same", [True, False])
def test_a_finished_clone_at_the_fixed_place_wins_over_the_pending_request(
    tmp_path: Path, url: str, monkeypatch, *, same: bool
) -> None:
    other = bare(tmp_path, "other")
    home().mkdir(parents=True, exist_ok=True)
    git(home(), "clone", "-q", url if same else other, "data")
    data_place.pointer().write_text(json.dumps({"remote": url}))  # a clone that ended after its rename
    monkeypatch.setattr(data_place, "_clone", lambda *_a, **_k: pytest.fail("no clone"))
    head = git(data_place.default(), "rev-parse", "HEAD")
    checkout = data_repo.DataRepo(data_place.default().resolve())
    assert data_repo.locate() == checkout
    assert record() == {"remote": url}
    assert data_place.provision() == (checkout, "")
    assert record() is None
    assert git(data_place.default(), "rev-parse", "HEAD") == head


@pytest.mark.parametrize("same", [True, False])
def test_data_url_confirms_the_fixed_checkout_and_refuses_another_repository(
    tmp_path: Path, url: str, *, same: bool
) -> None:
    mine = data_place.default()
    mine.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "clone", "-q", url, str(mine))
    data_place.pointer().write_text(json.dumps({"repository": str(mine.resolve()), "remote": url}))
    head = git(mine, "rev-parse", "HEAD")
    before = record()
    asked = url if same else bare(tmp_path, "other")
    code, said = cli.show_data(asked)
    assert code == (0 if same else 1)
    assert ("Already uses" if same else "nothing was changed") in said
    assert record() == before
    assert data_repo.locate() == data_repo.DataRepo(mine.resolve())
    assert git(mine, "remote", "get-url", "origin") == url
    assert git(mine, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("site", ["parse", "write"])
def test_a_clone_request_that_cannot_be_read_or_written_says_the_whole_error(
    monkeypatch, whole_error: str, site: str
) -> None:
    def refused(*_args: object, **_kwargs: object) -> None:
        raise OSError(whole_error)

    monkeypatch.setattr(data_place, "atomic_write", refused)
    path = data_place.pointer()
    path.parent.mkdir(parents=True, exist_ok=True)
    if site == "parse":
        path.write_text("{")
    act = {
        "parse": lambda: data_place._parse(path),  # noqa: SLF001 - the pointer's own read
        "write": lambda: data_place._write({}),  # noqa: SLF001 - the pointer's own write
    }[site]
    with pytest.raises(data_repo.DataRepoError) as raised:
        act()
    said = {
        "parse": f"{path} names no repository: JSONDecodeError: {raised.value.__cause__}",
        "write": f"the pointer {path} could not be written: OSError: {whole_error}",
    }[site]
    assert str(raised.value) == said


@pytest.mark.parametrize("where", ["mkdtemp", "rename", "lock"])
def test_a_disk_failure_while_cloning_is_said_kept_and_retried(url: str, monkeypatch, where: str) -> None:
    home().mkdir(parents=True, exist_ok=True)
    data_place.pointer().write_text(json.dumps({"remote": url}))
    failed, said, seen, done = [], [], [], []

    def once(real):
        def call(*args, **kwargs):
            if not failed:
                failed.append(where)
                raise PermissionError(13, "denied")
            return real(*args, **kwargs)

        return call

    if where == "mkdtemp":
        monkeypatch.setattr(tempfile, "mkdtemp", once(tempfile.mkdtemp))
    elif where == "rename":
        monkeypatch.setattr(Path, "rename", once(Path.rename))
    else:
        monkeypatch.setattr(data_place, "open_lock", once(open_lock))

    class Stopping:
        def is_set(self) -> bool:
            return False

        def wait(self, _seconds: float) -> bool:  # the retry pause: what the failure left
            seen.append((record(), clones(), data_place.default().exists()))
            return False

    machine = SimpleNamespace(
        stopping=Stopping(),
        say=said.append,
        catch_up_settings=lambda: done.append("catch up"),
        retry=lambda: done.append("retry"),
        unshared="",
    )
    serve._cloning(machine)  # noqa: SLF001
    why = {
        "mkdtemp": f"no folder to clone into in {home()}: PermissionError: [Errno 13] denied",
        "rename": f"the clone could not be renamed to {data_place.default()}: PermissionError: [Errno 13] denied",
    }.get(where)
    unset = "the shared repository could not be set up: PermissionError: [Errno 13] denied"
    shown = f"cloning {url} failed: {why}" if why else unset
    assert said == [
        f"shared data: DataRepoError: {shown}; tried again every {serve.PROVISION_RETRY // 60} minutes",
        f"shared data: cloned {url} into {data_place.default()}",
    ]
    kept = {"remote": url, "failed": why} if why else {"remote": url}
    assert (seen, done, machine.unshared) == ([(kept, [], False)], ["catch up", "retry"], "")  # cleared once cloned


def test_provision_removes_a_clone_leftover_without_cloning() -> None:
    leftover = home() / ".data-clone-gone"
    leftover.mkdir(parents=True)
    data_place.provision(clone=False)
    assert not leftover.exists()


def test_the_inventory_names_all_that_only_this_checkout_holds(tmp_path: Path, url: str) -> None:
    root = tmp_path / "data"
    git(tmp_path, "clone", "-q", url, str(root))
    shared = data_repo.DataRepo(root)
    assert data_place.inventory(shared) == []
    git(root, "switch", "-qc", "side")
    git(root, "commit", "-q", "--allow-empty", "-m", "unpushed")
    git(root, "switch", "-q", "main")
    (root / "config.json").write_text('{"a": 1}\n')
    git(root, "stash", "-q")
    (root / "memory" / "global").mkdir(parents=True)
    (root / "memory" / "global" / "note.md").write_text("kept\n")
    (root / "config.json").write_text('{"b": 2}\n')
    git(root, "worktree", "add", "-q", str(tmp_path / "linked"), "side")
    assert data_place.inventory(shared) == [
        "2 file(s) not committed, 1 of them never added",
        "1 commit(s) on local branches that no remote has",
        "1 stash(es)",
        f"linked worktree: {(tmp_path / 'linked').resolve()}",
    ]


def test_a_held_pointer_lock_is_refused_at_once_and_nothing_changes(url: str) -> None:
    home().mkdir(parents=True, exist_ok=True)
    data_place.pointer().write_text(json.dumps({"remote": url}))
    fd = os.open(home(), os.O_RDONLY | os.O_DIRECTORY)
    lock = open_lock(fd, blocking=False, name=local_home.DATA_LOCK)
    os.close(fd)
    try:
        with pytest.raises(data_place.BusyError, match="try again"):
            data_place.provision(url)
        assert cli.main(["data", url]) == 1
    finally:
        os.close(lock)
    assert (record(), data_place.default().exists()) == ({"remote": url}, False)


def test_the_host_retries_the_pending_clone_then_loads_the_projects(tmp_path: Path, url: str) -> None:
    gone = (tmp_path / "late.git").as_uri()
    home().mkdir(parents=True, exist_ok=True)
    data_place.pointer().write_text(json.dumps({"remote": gone}))
    said, done = [], []

    class Stopping:
        def is_set(self) -> bool:
            return False

        def wait(self, _seconds: float) -> bool:  # the retry pause: the remote appears meanwhile
            subprocess.run(  # noqa: S603 - Fixture Git clone argv with tmp_path/url operands; no shell.
                [resolve_git_executable(), "clone", "-q", "--bare", url, str(tmp_path / "late.git")], check=True
            )
            return False

    machine = SimpleNamespace(
        stopping=Stopping(),
        say=said.append,
        catch_up_settings=lambda: done.append("catch up"),
        retry=lambda: done.append("retry"),
        unshared="",
    )
    assert serve._provisioned(machine) is True  # noqa: SLF001
    assert said == [f"shared data: the shared repository {gone} is not cloned yet"]
    serve._cloning(machine)  # noqa: SLF001
    assert said[1].startswith(f"shared data: DataRepoError: cloning {gone} failed")
    assert said[2:] == [f"shared data: cloned {gone} into {data_place.default()}"]
    assert done == ["catch up", "retry"]
    assert record() is None


OUT = "OUT begins\nwhat git printed on stdout, in the middle\nOUT ends"


def git_whole(args: tuple[str, ...], stderr: str) -> str:
    """A failed Git command as `CalledProcessError` words it, with both streams."""
    head = f"CalledProcessError: Command '{['git', *args]}' returned non-zero exit status 128."
    return f"{head}\nstderr:\n{stderr}\nstdout:\n{OUT}"


def git_fails(monkeypatch, stderr: str, fails) -> list[tuple[str, ...]]:
    """Makes the checkout's Git commands a picker chooses fail with distinct stdout and stderr; the args they ran."""
    real, ran = data_place._git, []  # noqa: SLF001 - the checkout's own Git calls are the boundary

    def git(cwd, *args, until=None):
        if fails(args):
            ran.append(args)
            return subprocess.CompletedProcess(["git", *args], 128, OUT + "\n", stderr + "\n")
        return real(cwd, *args, until=until)

    monkeypatch.setattr(data_place, "_git", git)
    return ran


def clone_fails_once(monkeypatch, stderr: str) -> list[tuple[str, ...]]:
    real, ran = git_run.run, []

    def run(cwd, *args, **kw):
        if args[:1] == ("clone",) and not ran:
            ran.append(args)
            said = (None, None) if kw.get("show") else (OUT + "\n", stderr + "\n")  # shown: Git wrote to the terminal
            return subprocess.CompletedProcess(["git", *args], 128, *said)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(git_run, "run", run)
    return ran


def reason(tmp_path: Path, monkeypatch, before=None) -> str:
    """The reason the machine's project list (the Projects page's API) gives for a project that cannot load.

    *before* gets the registered project's path before the machine loads it.
    """
    monkeypatch.setattr(project.readiness, "ready", lambda _store, _repo, **_kwargs: [])
    path = tmp_path / "shop"
    git(tmp_path, "init", "-q", str(path))
    git(path, "commit", "-q", "--allow-empty", "-m", "i")
    registry.register(path.resolve())
    if before:
        before(path.resolve())
    at = datetime.now(UTC)
    machine = Machine(HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=at, code=codebase.CURRENT))  # noqa: S106
    try:
        machine.load_all()
        http = TestClient(app.create(machine), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"})
        (shown,) = http.get("/api/next/projects").json()["projects"]
    finally:
        machine.stop_all()
    assert shown["state"] == "failed"
    return shown["reason"]


def test_a_failed_clone_says_git_whole_in_the_projects_reason_and_the_host_log(
    tmp_path: Path, url: str, monkeypatch, whole_error, capsys
) -> None:
    """#921: the host's failed clone, a path in it, arrives whole in the project's reason and the host log.

    `owlbear data` lets Git write to the terminal, so there the failure names the command and its exit.
    """
    stderr = f"fatal: {tmp_path / 'owlbear-data.git' / 'objects'} cannot be read\n{whole_error}"
    ran = clone_fails_once(monkeypatch, stderr)
    assert cli.main(["data", url]) == 1
    shown = f"CalledProcessError: Command '{['git', *ran[0]]}' returned non-zero exit status 128."
    assert f"cloning {url} failed: {shown}" in capsys.readouterr().out
    assert record() == {"remote": url, "failed": shown}

    ran = clone_fails_once(monkeypatch, stderr)
    said = []
    stopping = SimpleNamespace(is_set=lambda: False, wait=lambda _seconds: True)
    machine = SimpleNamespace(stopping=stopping, say=said.append, unshared="")
    serve._cloning(machine)  # noqa: SLF001
    why = git_whole(ran[0], stderr)
    every = serve.PROVISION_RETRY // 60
    unshared = f"DataRepoError: cloning {url} failed: {why}; tried again every {every} minutes"
    assert (said, machine.unshared) == ([f"shared data: {unshared}"], unshared)
    assert reason(tmp_path, monkeypatch) == (
        "its Delivery state cannot be opened: StoreError: DataRepoError: "
        f"the shared repository {url} is not cloned yet: {why}"
    )


def test_an_unreadable_checkout_says_git_whole_in_owlbear_data_s_inventory(
    tmp_path: Path, url: str, monkeypatch, whole_error, capsys
) -> None:
    """#921: a failed inventory command arrives whole in what `owlbear data` prints."""
    root = data_place.default()
    root.parent.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "clone", "-q", url, str(root))
    ran = git_fails(monkeypatch, whole_error, lambda args: args[:2] == ("status", "--porcelain=v1"))

    cli.main(["data"])

    assert len(ran) == 1
    assert f"{root.resolve()} cannot be read: {git_whole(ran[0], whole_error)}" in capsys.readouterr().out
