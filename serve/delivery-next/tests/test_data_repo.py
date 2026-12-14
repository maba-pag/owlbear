import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from owlbear_memory import MemoryCategory, MemoryEngine

from owlbear_delivery_next.change_contracts import chat_contract
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.commands import cli, setup
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.github.provider import FailureCode, ProviderError
from owlbear_delivery_next.local_system import curation_apply, data_place, data_repo, local_home
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host import host as host_module
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.settings.config import Layer
from owlbear_delivery_next.state_store import (
    profile_share,
)
from owlbear_delivery_next.state_store.database import put_record
from owlbear_delivery_next.state_store.project_home import located
from owlbear_delivery_next.state_store.store import Store, StoreError
from owlbear_delivery_next.workflow_steps import sessions

AUTH = {"authorization": "Bearer t"}
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"  # sha256 of nothing


class Host:
    repo = None  # no clone
    maintenance = None
    wake = SimpleNamespace(set=lambda: None)
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=datetime.now(UTC), code=CURRENT)  # noqa: S106


def git(cwd: Path, *args: str) -> str:
    if (cwd / "HEAD").is_file():  # a bare repository: safe.bareRepository=explicit wants it named
        args = ("--git-dir=.", *args)
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(  # noqa: S603 - git callers build fixture Git add/branch/clone/commit argv and repository operands; no shell.
        [resolve_git_executable(), *who, *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if done.returncode:
        msg = f"git {' '.join(args)} failed: {done.stderr.strip()}"
        raise AssertionError(msg)
    return done.stdout.strip()


@pytest.fixture
def shared(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    remote, root = tmp_path / "remote.git", tmp_path / "owlbear-data"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(root))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        git(root, "config", key, value)
    git(root, "commit", "-q", "--allow-empty", "-m", "start")
    git(root, "push", "-q", "origin", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    (home / "data.json").write_text(json.dumps({"repository": str(root)}))
    monkeypatch.setattr(local_home, "root", lambda: home)
    return root, remote


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "shop"
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    git(path, "commit", "--allow-empty", "-qm", "start")
    git(path, "remote", "add", "origin", "git@github.com:acme/shop-site.git")
    return path


def client(store: Store) -> TestClient:
    return TestClient(api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers=AUTH)


def pushed(remote: Path, rel: str) -> str:
    return git(remote, "log", "--format=%s", "main", "--", rel)


def test_a_project_is_named_after_its_repository(repo: Path) -> None:
    assert data_repo.project_name(repo) == "shop-site"
    git(repo, "remote", "remove", "origin")
    assert data_repo.project_name(repo) == "shop"


def test_a_projects_identity_drops_only_the_user_before_its_host(repo: Path) -> None:
    git(repo, "remote", "set-url", "origin", "https://me:secret@example.org/a@acme/shop.git")
    assert data_repo.identity(repo) == "example.org/a@acme/shop"


def test_without_a_shared_repository_agents_have_no_memory_and_the_clone_gets_none(repo) -> None:
    store = Store.open(repo)
    assert sessions.memory(store) is None
    assert not (repo / ".owlbear").exists()
    assert (store.config_path, store.global_path) == (store.root / "config.json", None)  # settings stay here
    got = client(store).put("/api/next/config/global", json={"rev": EMPTY, "layer": {"widths": [1366]}})
    assert got.status_code == 409


def test_settings_live_in_the_shared_repository_and_each_save_is_committed_and_pushed(shared, repo) -> None:
    root, remote = shared
    store = Store.open(repo)
    assert (store.config_path, store.global_path) == (root / "shop-site" / "config.json", root / "config.json")

    project = client(store).put("/api/next/config/project", json={"rev": EMPTY, "layer": {"widths": [1440]}})
    glob = client(store).put("/api/next/config/global", json={"rev": EMPTY, "layer": {"widths": [1366]}})

    assert (project.status_code, project.json()["notice"]) == (200, "")
    assert (glob.status_code, glob.json()["notice"]) == (200, "")
    assert pushed(remote, "shop-site/config.json")
    assert pushed(remote, "config.json")
    assert git(root, "status", "--porcelain") == ""
    assert Store.open(repo).settings().widths == [1440]
    folder = sessions.memory(store)
    assert folder == root / "shop-site" / "memory"
    assert folder.is_dir()
    (folder / "pending.md").write_text("---\ntitle: x\n---\n")  # curation commits entries, not settings saves
    assert store.shared.pending() == ""
    assert git(repo, "status", "--porcelain") == ""
    git(repo, "remote", "set-url", "origin", "https://github.com/acme/blog.git")
    assert Store.open(repo).settings().widths == [1366]  # another project sees the global layer


def test_a_clones_own_settings_move_into_the_shared_repository_once(shared, repo) -> None:
    root, remote = shared
    local = located(repo) / "config.json"
    local.write_text(json.dumps({"format": 1, "widths": [1600]}))

    store = Store.open(repo)
    assert store.settings().widths == [1600]
    assert Store.open(repo).root == store.root  # a fresh startup selects the same target
    assert json.loads((root / "shop-site" / "config.json").read_text())["widths"] == [1600]
    assert len(git(root, "log", "--format=%H", "--", "shop-site/config.json").splitlines()) == 1
    assert (store.root / "config.json.moved").exists()  # the recovery copy stays
    assert pushed(remote, "shop-site/config.json")


@pytest.mark.usefixtures("shared")
def test_another_repository_of_the_same_name_is_refused(repo) -> None:
    Store.open(repo)
    git(repo, "remote", "set-url", "origin", "https://gitlab.com/other/shop-site.git")
    with pytest.raises(StoreError, match=r"belongs to github\.com/acme/shop-site"):
        Store.open(repo)
    git(repo, "remote", "set-url", "origin", "https://github.com/acme/shop-site.git")  # same repository by https
    assert Store.open(repo).name == "shop-site"


@pytest.mark.parametrize("missing", [False, True], ids=["unreachable-origin", "missing-origin"])
def test_an_unchanged_save_pushes_what_an_earlier_save_could_not(shared, repo, missing) -> None:
    root, remote = shared
    url = git(root, "remote", "get-url", "origin")
    if missing:
        git(root, "remote", "remove", "origin")
    else:
        git(root, "remote", "set-url", "origin", str(root.parent / "gone.git"))
    c = client(Store.open(repo))
    first = c.put("/api/next/config/project", json={"rev": EMPTY, "layer": {"widths": [1440]}})
    assert first.status_code == 200
    assert "push" in first.json()["notice"]
    assert git(root, "log", "--format=%s", "-1", "--", "shop-site/config.json")
    assert "not pushed" in c.get("/api/next/config").json()["notice"]
    git(root, "remote", "add" if missing else "set-url", "origin", url)
    if missing:
        git(root, "fetch", "-q", "origin")
        git(root, "branch", "--set-upstream-to=origin/main")
    again = c.put("/api/next/config/project", json={"rev": first.json()["project_rev"], "layer": {"widths": [1440]}})
    assert again.json()["notice"] == ""
    assert pushed(remote, "shop-site/config.json")


def test_the_profile_lives_in_the_shared_folder_and_a_clones_own_moves_there_once(shared, repo) -> None:
    root, remote = shared
    old = Store.open(repo).root / "profile.json"
    old.write_text(Profile(version=3).model_dump_json())
    store = Store.open(repo)
    assert (store.read_profile().version, old.exists(), old.with_name("profile.json.moved").exists()) == (
        3,
        False,
        True,
    )
    assert pushed(remote, "shop-site/profile.json") == "settings: shop-site: project profile moved from its clone"
    assert store.write_profile(Profile(version=4)) == ""
    assert json.loads((root / "shop-site" / "profile.json").read_text())["version"] == 4
    assert pushed(remote, "shop-site/profile.json").splitlines()[0] == "settings: shop-site: project profile"


@pytest.mark.usefixtures("shared")
def test_a_shared_profile_is_detected_once_in_each_clone_and_again_after_a_failure(repo, monkeypatch) -> None:
    store, seen = Store.open(repo), []
    store.write_profile(Profile(version=2))

    def detect(_repo, _gh, prev):
        seen.append(prev.version)
        if len(seen) == 1:
            raise ProviderError(FailureCode.UNAVAILABLE, "repo view", "offline", retry_safe=True)
        if len(seen) == 2:
            store.write_profile(Profile(version=5))  # another clone saves meanwhile: its profile stays
        return prev.model_copy(update={"version": prev.version + 1})

    monkeypatch.setattr(profile_share.profile, "detect", detect)
    monkeypatch.setattr(profile_share.profile, "provider", lambda *_a: None)
    with pytest.raises(StoreError, match="ProviderError: repo view: offline"):
        profile_share.checked(store, repo)
    assert store.read_profile().version == 2
    assert not (store.root / profile_share.DETECTED).exists()
    assert profile_share.checked(store, repo).version == 5
    assert [profile_share.checked(store, repo).version for _ in range(2)] == [6, 6]
    assert (seen, Store.open(repo).read_profile().version) == ([2, 2, 5], 6)


def git_admin(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--absolute-git-dir"))


def diverged_checkout(root: Path, remote: Path) -> str:
    (root / "f.txt").write_text("base\n")
    git(root, "add", "f.txt")
    git(root, "commit", "-qm", "base")
    git(root, "push", "-q", "origin", "HEAD")
    (root / "f.txt").write_text("local\n")
    git(root, "commit", "-qam", "local edit")
    local_head = git(root, "rev-parse", "HEAD")
    other = remote.parent / "other"
    git(remote.parent, "clone", "-q", str(remote), str(other))
    (other / "f.txt").write_text("remote\n")
    git(other, "commit", "-qam", "remote edit")
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q")
    return local_head


def test_an_owner_rebase_in_progress_is_left_as_it_is(shared) -> None:
    root, _ = shared
    (root / "owner.txt").write_text("the owner's staged file\n")
    git(root, "add", "owner.txt")
    (git_admin(root) / "rebase-merge").mkdir()

    notice = data_repo.DataRepo(root).rebase()

    assert "a rebase is in progress" in notice
    assert (git_admin(root) / "rebase-merge").is_dir()
    assert git(root, "diff", "--cached", "--name-only") == "owner.txt"


def test_a_failed_rebase_is_undone(shared) -> None:
    root, remote = shared
    head = diverged_checkout(root, remote)
    repo = data_repo.DataRepo(root)

    notice = repo.rebase()

    assert "the rebase was undone" in notice
    assert not repo.rebasing()
    assert git(root, "rev-parse", "HEAD") == head
    assert git(root, "status", "--porcelain") == ""
    assert git(root, "stash", "list") == ""


def test_a_publish_whose_rebase_conflicts_keeps_the_local_commit(shared) -> None:
    root, remote = shared
    diverged_checkout(root, remote)
    published = git(remote, "rev-parse", "HEAD")
    (root / "f.txt").write_text("again\n")
    repo = data_repo.DataRepo(root)

    notice = repo.publish(root / "f.txt", "decisions: publish")

    assert "the rebase was undone" in notice
    assert git(root, "log", "-1", "--format=%s") == "decisions: publish"
    assert git(remote, "rev-parse", "HEAD") == published
    assert not repo.rebasing()


def test_a_refused_rebase_with_a_staged_index_touches_nothing(shared) -> None:
    root, remote = shared
    diverged_checkout(root, remote)
    (root / "owner.txt").write_text("the owner's staged file\n")
    git(root, "add", "owner.txt")

    notice = data_repo.DataRepo(root).rebase()

    assert notice
    assert "left as it is" not in notice
    assert not (git_admin(root) / "rebase-merge").exists()
    assert git(root, "diff", "--cached", "--name-only") == "owner.txt"


def test_a_pointer_to_no_repository_stops_delivery(tmp_path: Path, repo, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "data.json").write_text(json.dumps({"repository": str(tmp_path / "missing")}))
    monkeypatch.setattr(local_home, "root", lambda: home)
    with pytest.raises(StoreError, match="not a git repository"):
        Store.open(repo)


def test_the_old_common_pointer_moves_to_data_once_and_a_data_pointer_wins(shared, repo, caplog) -> None:
    root, _ = shared
    home = data_place.pointer().parent
    (home / "data.json").rename(home / "common.json")
    said = (home / "common.json").read_text()

    with caplog.at_level("WARNING", logger=data_repo.__name__):
        assert Store.open(repo).shared == data_repo.DataRepo(root)
        assert Store.open(repo).shared == data_repo.DataRepo(root)
    assert ((home / "data.json").read_text(), (home / "common.json").exists()) == (said, False)
    assert sorted(p.name for p in home.iterdir()) == ["data.json", "data.lock", "projects"]  # no temporary file left
    assert [r.getMessage() for r in caplog.records] == [
        f"moved the shared repository's pointer {home / 'common.json'} to {home / 'data.json'}"
    ]
    (home / "common.json").write_text(json.dumps({"repository": "/elsewhere"}))  # the new pointer wins; old kept
    assert (data_repo.locate(), (home / "common.json").exists()) == (data_repo.DataRepo(root), True)


def test_the_old_common_pointer_is_read_while_another_writer_holds_the_lock(shared) -> None:
    root, _ = shared
    home = data_place.pointer().parent
    (home / "data.json").rename(home / "common.json")
    with data_place.pointer_lock():
        assert data_repo.locate() == data_repo.DataRepo(root)
    assert (home / "common.json").exists()


def test_the_cli_records_the_shared_repository_and_refuses_a_plain_folder(tmp_path: Path, repo) -> None:
    plain, local = tmp_path / "plain", tmp_path / "local-data"
    plain.mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(local))
    assert cli.show_data(None)[0] == 0
    assert "No shared settings repository" in cli.show_data(None)[1]
    refused = f"Not set: DataRepoError: {plain.resolve()} is not a git repository's top folder"
    assert cli.show_data(plain) == (1, refused)
    home = data_place.pointer().parent
    (home / "common.json").write_text(json.dumps({"repository": str(tmp_path / "gone")}))
    assert str(local) in cli.show_data(local)[1]
    assert sorted(p.name for p in home.iterdir()) == ["data.json", "data.lock"]
    assert data_repo.locate() == data_repo.DataRepo(local.resolve())
    assert Store.open(repo).global_path == local / "config.json"
    assert (local / "shop-site" / "repository").read_text() == "github.com/acme/shop-site\n"


def test_the_hosts_runners_read_the_hosts_shared_repository(shared, repo, monkeypatch) -> None:
    root, _ = shared
    seen: list[dict] = []

    class Proc:
        pid = 1

        def wait(self) -> None:
            return None

    def popen(*_a: object, env: dict, **_k: object) -> Proc:
        seen.append(env)
        return Proc()

    store = Store.open(repo)
    (store.root / "changes" / "c1").mkdir(parents=True)
    monkeypatch.setattr(host_module.subprocess, "Popen", popen)
    host_module.Host(store, repo).spawn("c1")
    assert seen[0][data_repo.VIEW] == str(root)
    assert data_repo.VIEW not in os.environ  # the host's own environment is untouched


def test_a_save_waits_for_the_shared_lock_only_so_long(shared, repo, monkeypatch) -> None:
    root, _ = shared
    store = Store.open(repo)
    monkeypatch.setattr(data_repo, "LOCK_SECONDS", 0.2)
    with data_repo.DataRepo(root).locked(), pytest.raises(StoreError, match="another settings save"):
        store.save(store.config_path, Layer, lambda cur: cur, "unchanged")


def claimed_by_another(root: Path, name: str = "shop-site") -> None:
    (root / name).mkdir()
    (root / name / "repository").write_text("github.com/other/shop-site\n")
    git(root, "add", name)
    git(root, "commit", "-qm", "other")


def renamer(store: Store, repo: Path, **kw: object) -> TestClient:
    found = host_module.Host(store, repo, **kw)
    return TestClient(api.create_app(store, "t", found), base_url="http://127.0.0.1", headers=AUTH)


def test_a_taken_folder_name_is_asked_for_at_setup_and_kept_for_the_repository(shared, repo) -> None:
    root, remote = shared
    claimed_by_another(root)
    answers, said = iter(["bad name", "shop-site", "acme-shop"]), []

    assert setup.project_folder(repo, "", lambda _q: next(answers), said.append)
    assert any("belongs to github.com/other/shop-site" in s for s in said)
    assert any("no folder name" in s for s in said)
    assert pushed(remote, "acme-shop/repository")
    store = Store.open(repo)
    assert (store.name, store.config_path) == ("acme-shop", root / "acme-shop" / "config.json")
    assert setup.project_folder(repo, "", lambda _q: pytest.fail("asked again"), said.append)


@pytest.mark.usefixtures("shared")  # its machine pointer names the shared repository
def test_setup_offers_the_memory_server_only_once_a_shared_folder_holds_the_project(repo, monkeypatch) -> None:
    said: list[str] = []

    def write() -> None:
        setup.write_project_files(repo, "python", lambda _q: "", said.append, given=True)

    mcp = repo / ".mcp.json"
    monkeypatch.setenv(data_repo.VIEW, "")
    write()
    assert any("Memory server not registered: no shared repository" in s for s in said)
    assert "owlbear-memory" not in json.loads(mcp.read_text())["mcpServers"]  # it would start with no store
    monkeypatch.delenv(data_repo.VIEW)
    write()
    assert any("Memory server not registered: no folder in the shared repository" in s for s in said)
    assert setup.project_folder(repo, "", lambda _q: pytest.fail("asked"), said.append)
    said.clear()
    write()
    assert not any("Memory server not registered" in s for s in said)
    memory = json.loads(mcp.read_text())["mcpServers"]["owlbear-memory"]
    assert memory["args"] == ["-m", "owlbear_delivery_next", "serve", "memory"]  # no path: it reads its folder


def test_without_an_answer_setup_names_the_folder_flag_and_stops(shared, repo, capsys) -> None:
    root, _ = shared
    claimed_by_another(root)
    assert cli.main(["--repo", str(repo), "setup"]) == 1  # no terminal under pytest: nothing is asked
    assert "--folder NAME" in capsys.readouterr().out
    said: list[str] = []
    assert not setup.project_folder(repo, "", lambda _q: "", said.append)
    assert "--folder NAME" in said[-1]
    assert not setup.project_folder(repo, "shop-site", lambda _q: pytest.fail("asked"), said.append)
    assert setup.project_folder(repo, "acme-shop", lambda _q: pytest.fail("asked"), said.append)
    assert Store.open(repo).name == "acme-shop"


def test_renaming_moves_the_whole_folder_commits_pushes_and_is_used_from_then_on(shared, repo) -> None:
    root, remote = shared
    store = Store.open(repo)
    assert store.save(store.config_path, Layer, lambda cur: cur.model_copy(update={"widths": [1440]}), "setup") == ""
    memory = sessions.memory(store)
    (memory / "kept.md").write_text("kept\n")
    git(root, "add", "shop-site/memory/kept.md")
    git(root, "commit", "-qm", "memory")
    (memory / "pending.md").write_text("not curated\n")

    c = renamer(store, repo)
    got = c.put("/api/next/config/folder", json={"name": "acme-shop"})

    assert (got.status_code, got.json()["folder"], got.json()["notice"]) == (200, "acme-shop", "")
    assert not (root / "shop-site").exists()
    assert (root / "acme-shop" / "memory" / "pending.md").exists()
    assert git(root, "status", "--porcelain") == "?? acme-shop/memory/pending.md"  # uncurated memory stays so
    move = "settings: the folder shop-site is now acme-shop"
    assert pushed(remote, "acme-shop/memory/kept.md").splitlines()[0] == move
    assert git(remote, "ls-tree", "-r", "--name-only", "main").split() == [
        "acme-shop/config.json", "acme-shop/memory/kept.md", "acme-shop/repository"
    ]  # fmt: skip
    assert store.config_path == root / "acme-shop" / "config.json"
    reopened = Store.open(repo)
    assert (reopened.name, reopened.settings().widths) == ("acme-shop", [1440])

    got = c.post(
        "/api/next/decisions/propose",
        headers={chat_contract.USE: "chat", chat_contract.HEADER: str(chat_contract.CHAT)},
        json={"title": "Tags", "statement": "Tags are free text."},
    ).json()

    made = got["receipts"][0]["id"]
    assert got["saved"] is True
    assert (root / "acme-shop" / "decisions" / f"{made}.md").is_file()
    assert not (root / "shop-site").exists()
    assert c.get(f"/api/next/decisions/{made}").json()["project"] == "acme-shop"


def test_after_a_rename_a_global_entry_still_moves_back_to_its_project(shared, repo) -> None:
    """TD-292, Copilot on #585: Global entries made global from the folder name its new name."""
    root, remote = shared
    store = Store.open(repo)
    engine = MemoryEngine(sessions.memory(store))
    entry = engine.save(
        title="Pin the runtime", content="Pin it", categories=[MemoryCategory.PROCESS], confidence=0.8,
        source_agent="builder", scope_agents=[],
    )  # fmt: skip
    entry = engine.edit(entry.id, {"scope_agents": ["builder"]}, expected_revision=entry.revision)
    c = renamer(store, repo)
    made = c.post(f"/api/next/memory/{entry.id}/make-global", json={"updated_at": entry.updated_at}).json()["entry"]

    renamed = c.put("/api/next/config/folder", json={"name": "acme-shop"})
    back = c.post(f"/api/next/memory/{entry.id}/move-back", json={"updated_at": made["updated_at"]})

    assert (renamed.status_code, renamed.json()["notice"], back.status_code) == (200, "", 200)
    assert (root / "acme-shop" / "memory" / f"{entry.id}.md").is_file()
    assert "memory global: shop-site is now acme-shop" in git(remote, "log", "--format=%s", "main")


def test_a_rename_to_a_taken_or_unsafe_name_is_refused(shared, repo) -> None:
    root, _ = shared
    store = Store.open(repo)
    claimed_by_another(root, "other")
    c = renamer(store, repo)
    taken = c.put("/api/next/config/folder", json={"name": "other"})
    unsafe = c.put("/api/next/config/folder", json={"name": "../x"})

    assert (taken.status_code, unsafe.status_code) == (409, 409)
    assert "belongs to github.com/other/shop-site" in taken.json()["detail"]
    assert "no folder name" in unsafe.json()["detail"]
    assert (store.name, Store.open(repo).name) == ("shop-site", "shop-site")


def test_a_rename_is_refused_while_a_curation_runs_apply_is_cut_short(shared, repo) -> None:
    """#875: the cut-short set names its files under the folder's name, so the folder keeps it."""
    root, _ = shared
    store = Store.open(repo)
    curation_apply.write(store.shared, curation_apply.Apply("shop-site", {}))
    head = git(root, "rev-parse", "HEAD")

    refused = renamer(store, repo).put("/api/next/config/folder", json={"name": "acme-shop"})

    assert refused.status_code == 409
    assert refused.json()["detail"].startswith("the folder shop-site stays: the memory curation of shop-site was cut")
    assert ((root / "shop-site").is_dir(), (root / "acme-shop").exists(), git(root, "rev-parse", "HEAD")) == (
        True, False, head
    )  # fmt: skip
    assert Store.open(repo).name == "shop-site"


def test_a_rename_waits_for_running_steps_and_a_host_picks_up_a_rename_made_elsewhere(shared, repo) -> None:
    root, _ = shared
    store = Store.open(repo)
    (store.root / "changes" / "c1").mkdir(parents=True)
    record = host_module.RunnerRecord(pid=4242, created=None, started_at=datetime.now(UTC))
    (store.root / "changes" / "c1" / "runner.json").write_text(record.model_dump_json())
    with store.db.write() as db:  # listed; the host reports it unloadable
        put_record(db, "c1", "{}")

    got = renamer(store, repo, alive=lambda _p, _c: True).put("/api/next/config/folder", json={"name": "acme-shop"})

    assert got.status_code == 409
    assert "steps of c1 are running" in got.json()["detail"]
    assert (root / "shop-site").is_dir()
    with data_repo.DataRepo(root).locked():
        data_repo.DataRepo(root).rename("shop-site", "acme-shop")  # as a pull of another machine's rename leaves it
    host = host_module.Host(store, repo, alive=lambda _p, _c: True)
    host.tick()
    assert store.name == "acme-shop"


@pytest.mark.usefixtures("shared")
def test_a_rename_waits_for_steps_of_every_clone_sharing_the_folder_and_renames_it_for_all(repo, tmp_path):
    store = Store.open(repo)
    other = Store(tmp_path / "other-clone", store.shared, store.name)  # another clone of it on the machine host
    (other.root / "changes" / "c9").mkdir(parents=True)
    record = host_module.RunnerRecord(pid=4242, created=None, started_at=datetime.now(UTC))
    (other.root / "changes" / "c9" / "runner.json").write_text(record.model_dump_json())
    with other.db.write() as db:  # listed
        put_record(db, "c9", "{}")
    live = [True]
    peer = host_module.Host(other, repo, alive=lambda _p, _c: live[0])
    mine = host_module.Host(store, repo)
    mine.peers = lambda: [peer]
    c = TestClient(api.create_app(store, "t", mine), base_url="http://127.0.0.1", headers=AUTH)
    got = c.put("/api/next/config/folder", json={"name": "acme-shop"})
    assert (got.status_code, "steps of c9 are running" in got.json()["detail"]) == (409, True)
    assert (peer.launching.locked(), mine.launching.locked()) == (False, False)
    live[0] = False
    assert c.put("/api/next/config/folder", json={"name": "acme-shop"}).status_code == 200
    assert (store.name, other.name) == ("acme-shop", "acme-shop")


@pytest.mark.parametrize("step", ["git-folder", "tracked", "add", "staged", "commit", "rebase-probe", "rebase"])
def test_each_failed_git_step_says_its_whole_stderr(shared, failing_git, whole_error, step) -> None:
    """What the shared repository says when one Git step fails: Git's whole stderr, after its own context."""
    root = shared[0]
    data = data_repo.DataRepo(root)
    (root / "notes.md").write_text("notes\n")
    picks = {
        "git-folder": lambda args, until: args == ("rev-parse", "--absolute-git-dir") and until is None,
        "tracked": lambda args, _: args[:1] == ("ls-files",),
        "add": lambda args, _: args[:1] == ("add",),
        "staged": lambda args, _: args[:3] == ("diff", "--cached", "--quiet"),
        "commit": lambda args, _: "commit" in args[:3],
        "rebase-probe": lambda args, until: args == ("rev-parse", "--absolute-git-dir") and until is not None,
        "rebase": lambda args, _: "rebase" in args[:3],
    }
    ran: list[tuple[str, ...]] = []
    failing_git(whole_error, lambda args, until: picks[step](args, until) and not ran.append(args))

    def git() -> str:
        return f"{git_failed(ran[-1])}\n{whole_error}"

    if step == "git-folder":
        with pytest.raises(data_repo.DataRepoError) as refused, data.locked():
            pass
        assert str(refused.value) == f"the git folder of {root} cannot be found: {git()}"
    elif step == "rebase-probe":
        with pytest.raises(data_repo.DataRepoError) as refused:
            data.rebasing()
        assert str(refused.value) == f"cannot tell whether a rebase is in progress in {root}: {git()}"
    elif step == "rebase":
        rebase = ("-c", "rebase.autoStash=false", "rebase", "-q", "@{upstream}")
        assert data.rebase() == f"git rebase failed: {git_failed(rebase)}\n{whole_error}"
    elif step == "tracked":
        said = data.commit(root / "gone.md", "notes")
        assert said == f"saved, but not committed: DataRepoError: git cannot tell whether gone.md is tracked: {git()}"
    else:
        assert data.commit(root / "notes.md", "notes") == f"saved, but not committed: {git()}"


OUT = "OUT begins\nwhat Git printed on stdout, in the middle\nOUT ends"


def git_failed(args: tuple[str, ...], code: int = 128) -> str:
    """The first line a failed Git command is said with, as `CalledProcessError` words it."""
    return f"CalledProcessError: Command '{['git', *args]}' returned non-zero exit status {code}."


def logged(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == data_repo.__name__]


@pytest.fixture
def git_says(monkeypatch):
    """Makes the Git commands a picker chooses fail with distinct stdout and stderr; returns the args they ran with."""
    real, ran = data_repo._git, []  # noqa: SLF001 - the repository's own Git calls are the boundary

    def fail(stderr: str, fails) -> list[tuple[str, ...]]:
        def git(cwd, *args, until=None, **options):
            if fails(args, until):
                ran.append(args)
                return subprocess.CompletedProcess(["git", *args], 128, OUT + "\n", stderr + "\n")
            return real(cwd, *args, until=until, **options)

        monkeypatch.setattr(data_repo, "_git", git)
        return ran

    return fail


PICKS = {
    "second-push": lambda args, _: args[:1] == ("push",),
    "status": lambda args, _: args[:1] == ("status",),
    "head": lambda args, _: args == ("rev-parse", "--verify", "--quiet", "HEAD"),
    "count": lambda args, _: args[:1] == ("rev-list",),
}


def git_whole(args: tuple[str, ...], stderr: str) -> str:
    return f"{git_failed(args)}\nstderr:\n{stderr}\nstdout:\n{OUT}"


@pytest.mark.usefixtures("shared")
@pytest.mark.parametrize("step", ["status", "head", "count"])
def test_each_failed_pending_probe_says_git_whole_and_logs_it(repo, git_says, whole_error, caplog, step) -> None:
    """#921: a settings read whose pending probe fails says the command and both streams whole, and logs it."""
    ran = git_says(whole_error, PICKS[step])
    caplog.set_level("WARNING", data_repo.__name__)

    notice = client(Store.open(repo)).get("/api/next/config").json()["notice"]

    root = data_repo.locate().root
    assert notice == f"the shared settings repository {root} cannot be read: {git_whole(ran[-1], whole_error)}"
    assert set(logged(caplog)) == {notice}


def test_a_failed_second_push_says_git_whole_and_logs_it(shared, git_says, whole_error, caplog, tmp_path) -> None:
    root, remote = shared
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (root / "notes.md").write_text("notes\n")
    advances = []

    def advances_before_each_push(args, _until):
        if args[:1] != ("push",):
            return False
        advance_remote(other, f"other-{len(advances)}.md")
        advances.append(remote_head(remote))
        return True

    ran = git_says(whole_error, advances_before_each_push)
    caplog.set_level("WARNING", data_repo.__name__)

    said = data_repo.DataRepo(root).publish(root / "notes.md", "notes")

    assert len(ran) == len(advances) == 2
    assert remote_head(remote) == advances[-1]
    whole = git_whole(ran[-1], whole_error)
    assert said == f"saved and committed in {root}, but the push failed: {whole}"
    assert logged(caplog) == [f"publishing 'notes' in {root}: {said}"]


def test_a_failed_push_and_a_failed_rebase_on_the_remote_both_arrive_whole(
    shared, whole_error, monkeypatch, caplog
) -> None:
    """#921: the first push's failure is kept beside the rebase's."""
    root = shared[0]
    data = data_repo.DataRepo(root)
    (root / "notes.md").write_text("notes\n")
    other = "\n".join(reversed(whole_error.split("\n")))  # its own beginning, middle and end
    real = data_repo._git  # noqa: SLF001
    ran: list[tuple[str, ...]] = []

    def git(cwd, *args, until=None, **options):
        if args[:1] == ("push",) or "pull" in args[:4]:
            ran.append(args)
            said = whole_error if args[:1] == ("push",) else other
            return subprocess.CompletedProcess(["git", *args], 1, OUT + "\n", said + "\n")
        return real(cwd, *args, until=until, **options)

    monkeypatch.setattr(data_repo, "_git", git)
    caplog.set_level("WARNING", data_repo.__name__)

    said = data.publish(root / "notes.md", "notes")

    push, pull = ran
    pushed = f"{git_failed(push, 1)}\nstderr:\n{whole_error}\nstdout:\n{OUT}"
    pulled = f"git pull failed: {git_failed(pull, 1)}\nstderr:\n{other}\nstdout:\n{OUT}"
    why = f"the push failed: {pushed}; rebasing on the remote failed: {pulled}"
    assert said == f"saved and committed in {root}, but not pushed: {why}"
    assert logged(caplog) == [f"publishing 'notes' in {root}: {said}"]


def test_a_failed_folder_rename_commit_says_git_whole_and_logs_it(shared, repo, git_says, whole_error, caplog) -> None:
    """#921: the rename's commit failure arrives whole at `PUT /config/folder` and in the host log."""
    store = Store.open(repo)
    ran = git_says(whole_error, lambda args, _: "commit" in args[:3] and "settings: the folder" in " ".join(args))
    caplog.set_level("WARNING", data_repo.__name__)

    got = renamer(store, repo).put("/api/next/config/folder", json={"name": "acme-shop"})

    notice = f"renamed, but not committed: {git_whole(ran[-1], whole_error)}"
    assert (got.status_code, got.json()["notice"]) == (200, notice)
    assert logged(caplog) == [f"renaming shop-site to acme-shop in {shared[0]}: {notice}"]


def test_a_timed_out_git_says_its_type_and_what_it_printed(shared, monkeypatch, whole_error, caplog) -> None:
    """#921: Git that timed out after printing is a failed command with its type and both streams, never `str(exc)`."""
    root = shared[0]
    real = subprocess.run

    def run(argv, *a, **kw):
        if "commit" in argv[1:4]:
            raise subprocess.TimeoutExpired(argv, 10, output=OUT.encode(), stderr=whole_error.encode())
        return real(argv, *a, **kw)

    monkeypatch.setattr(data_place.git_run.subprocess, "run", run)
    (root / "notes.md").write_text("notes\n")

    caplog.set_level("WARNING", data_repo.__name__)

    said = data_repo.DataRepo(root).publish(root / "notes.md", "notes")

    failed = "saved, but not committed: CalledProcessError: Command '['git', 'commit'"
    timed_out = "returned non-zero exit status 128.\nTimeoutExpired: Command '['git', 'commit'"
    assert said.startswith(failed)
    assert timed_out in said
    assert said.endswith(f"timed out after 10 seconds\nstderr:\n{whole_error}\nstdout:\n{OUT}")
    assert logged(caplog) == [f"publishing 'notes' in {root}: {said}"]


FORCED = "+refs/heads/main:refs/heads/main"


def remote_head(remote: Path) -> str:
    return git(remote, "rev-parse", "refs/heads/main")


def test_a_plain_push_is_refused_when_git_selects_a_different_remote(shared, tmp_path):
    root, remote = shared
    other = tmp_path / "other.git"
    git(tmp_path, "clone", "-q", "--bare", str(remote), str(other))
    git(root, "remote", "add", "authority", str(other))
    git(root, "fetch", "-q", "authority")
    git(root, "config", "branch.main.pushRemote", "authority")
    git(root, "config", "push.default", "current")
    (root / "notes.md").write_text("ordinary change\n")
    tips = (remote_head(remote), remote_head(other))
    notice = data_repo.DataRepo(root).publish(root / "notes.md", "notes")
    destination = (
        "would be pushed to authority (refs/remotes/authority/main), not to its upstream origin refs/heads/main"
    )
    assert destination in notice
    assert (remote_head(remote), remote_head(other)) == tips


def test_a_plain_push_to_a_nondefault_upstream_publishes(shared):
    root, remote = shared
    git(root, "remote", "rename", "origin", "authority")
    notes = root / "notes.md"
    notes.write_text("ordinary change\n")
    assert data_repo.DataRepo(root).publish(notes, "notes") == ""
    assert git(remote, "show", "main:notes.md") == "ordinary change"
    assert remote_head(remote) == git(root, "rev-parse", "HEAD")


def spaced_forks(shared, tmp_path) -> tuple[Path, Path, Path]:
    root, remote = shared
    source, dest = tmp_path / "authority repo.git", tmp_path / "authority  repo.git"
    for bare in (source, dest):
        git(tmp_path, "clone", "-q", "--bare", str(remote), str(bare))
    git(root, "remote", "set-url", "origin", str(source))
    return root, source, dest


def test_a_push_address_that_differs_only_in_inner_spaces_is_another_repository(shared, tmp_path):
    root, source, dest = spaced_forks(shared, tmp_path)
    git(root, "config", "remote.origin.pushurl", str(dest))
    before = remote_head(source), remote_head(dest)
    notes = root / "notes.md"
    notes.write_text("ordinary change\n")
    data = data_repo.DataRepo(root)
    assert "is not exactly the one address its state was read from" in data.publish(notes, "notes")
    assert data.git("push", "-q", "origin", "HEAD:refs/heads/main").returncode == 1
    assert (remote_head(source), remote_head(dest)) == before


def test_a_push_address_with_spaces_that_is_exactly_the_fetched_one_publishes(shared, tmp_path):
    root, source, dest = spaced_forks(shared, tmp_path)
    git(root, "config", "remote.origin.pushurl", str(source))
    before = remote_head(dest)
    notes = root / "notes.md"
    notes.write_text("ordinary change\n")
    assert data_repo.DataRepo(root).publish(notes, "notes") == ""
    assert git(source, "show", "main:notes.md") == "ordinary change"
    assert remote_head(dest) == before


def test_an_ordinary_publication_works_through_an_ancestor_alias(shared, tmp_path):
    root, remote = shared
    alias = tmp_path / "alias"
    alias.symlink_to(root.parent, target_is_directory=True)
    aliased = alias / root.name
    notes = aliased / "notes.md"
    notes.write_text("ordinary change\n")
    assert data_repo.DataRepo(aliased).publish(notes, "notes") == ""
    assert git(remote, "show", "main:notes.md") == "ordinary change"
    assert remote_head(remote) == git(root, "rev-parse", "HEAD")


def advance_remote(other: Path, name: str) -> None:
    (other / name).write_text("another clone's change\n")
    git(other, "add", name)
    git(other, "commit", "-qm", name)
    git(other, "push", "-q", "origin", "HEAD")


def test_a_configured_forced_push_never_overwrites_a_remote_that_moved_after_the_check(shared, tmp_path, monkeypatch):
    root, remote = shared
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    git(root, "config", "remote.origin.push", FORCED)
    git(root, "commit", "--allow-empty", "-qm", "ordinary change")
    before = owner_state(root)[-1]
    real, sent = data_repo._git, []  # noqa: SLF001 - advance just before the checked refspec runs

    def spy(cwd, *args, **kwargs):
        if cwd == root and args[:1] == ("push",):
            sent.append(args)
            advance_remote(other, "other.md")
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(data_repo, "_git", spy)
    assert data_repo.DataRepo(root).git("push", "-q").returncode == 1
    assert sent == [("push", "-q", "origin", "HEAD:refs/heads/main")]
    assert remote_head(remote) == git(other, "rev-parse", "HEAD")
    assert owner_state(root)[-1] == before


@pytest.mark.parametrize("forced", [False, True])
def test_an_ordinary_save_retries_nonforced_and_keeps_a_healthy_remote_advance(shared, tmp_path, monkeypatch, forced):
    root, remote = shared
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    if forced:
        git(root, "config", "remote.origin.push", FORCED)
    before = owner_state(root)[-1]
    real, sent, deadlines = data_repo._git, [], []  # noqa: SLF001 - observe the ordinary save's Git commands

    def spy(cwd, *args, until=None, **kwargs):
        if cwd == root:
            if args[:1] != ("rev-parse",) or args[1:] != ("--absolute-git-dir",):
                deadlines.append(until)
            if args[:1] == ("push",):
                if not sent:
                    advance_remote(other, "other.md")
                sent.append(args)
        return real(cwd, *args, until=until, **kwargs)

    store = Store(tmp_path / "store", data_repo.DataRepo(root), "shop")
    monkeypatch.setattr(data_repo, "_git", spy)
    assert store.save(store.config_path, Layer, lambda _cur: Layer(widths=[1440]), "ordinary edit") == ""
    assert sent == [("push", "-q", "origin", "HEAD:refs/heads/main")] * 2
    assert len(set(deadlines)) == 1
    assert None not in deadlines
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", "-q", str(remote), str(fresh))
    assert (fresh / "other.md").read_text() == "another clone's change\n"
    assert Store(tmp_path / "fresh-store", data_repo.DataRepo(fresh), "shop").read_config().widths == [1440]
    assert owner_state(root)[-1] == before


@pytest.mark.parametrize("transport", ["owned", "plain", "spaced"])
def test_a_healthy_owned_decision_push_lands_on_its_target_within_one_deadline(
    shared, tmp_path, monkeypatch, transport
):
    root, remote = shared
    data = data_repo.DataRepo(root)
    remote_name = "origin" if transport == "plain" else "authority"
    if remote_name != "origin":
        git(root, "remote", "rename", "origin", remote_name)
    if transport == "spaced":
        spaced = tmp_path / "authority  repo.git"
        git(tmp_path, "clone", "-q", "--bare", str(remote), str(spaced))
        git(root, "remote", "set-url", remote_name, str(spaced))
        git(root, "fetch", "-q", remote_name)
        remote = spaced
    git(root, "config", f"remote.{remote_name}.push", FORCED)
    notes = root / "unrelated" / "decision-notes.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("an owned batch's commit\n")
    git(root, "add", "--", "unrelated/decision-notes.md")
    git(root, "commit", "-qm", "decisions: owned batch")
    made = git(root, "rev-parse", "HEAD")
    real, untils = data_repo._git, []  # noqa: SLF001

    def spy(cwd, *args, until=None, **options):
        if cwd == root:
            untils.append(until)
        return real(cwd, *args, until=until, **options)

    until = time.monotonic() + 30
    monkeypatch.setattr(data_repo, "_git", spy)

    assert data.git("push", "-q", remote_name, f"{made}:refs/heads/main", until=until).returncode == 0

    assert remote_head(remote) == made  # a fast-forward of exactly the owned commit, never forced
    assert set(untils) == {until}


def test_an_explicit_push_is_never_forced_or_sent_to_another_address(shared, tmp_path):
    root, remote = shared
    data, before = data_repo.DataRepo(root), remote_head(remote)
    forced = data.git("push", "-q", "origin", "+HEAD:refs/heads/main")
    assert forced.returncode == 1
    assert "names no single remote and branch to check" in forced.stderr
    git(root, "config", "remote.origin.pushurl", str(tmp_path / "another.git"))
    aliased = data.git("push", "-q", "origin", "HEAD:refs/heads/main")
    assert aliased.returncode == 1
    assert "is not exactly the one address" in aliased.stderr
    assert remote_head(remote) == before


def remote_refs(remote: Path) -> str:
    return git(remote, "for-each-ref", "--format=%(refname) %(objectname)")


def owner_state(root: Path) -> tuple[str, ...]:
    admin = Path(git(root, "rev-parse", "--absolute-git-dir"))
    return (
        git(root, "symbolic-ref", "HEAD"),
        git(root, "rev-parse", "HEAD"),
        git(root, "status", "--porcelain", "--untracked-files=all"),
        git(root, "ls-files", "--stage"),
        (admin / "config").read_text(),
    )


@pytest.mark.parametrize("refspec", ["refs/heads/*:refs/heads/main", "HEAD:refs/heads/*"])
def test_an_explicit_pattern_push_never_sends_more_than_one_captured_branch(shared, monkeypatch, refspec):
    root, remote = shared
    data = data_repo.DataRepo(root)
    for name in ("side", "other"):  # local branches a pattern would create on the remote along with main
        git(root, "branch", name)
    (root / "owner-wip.txt").write_text("the owner's untracked work\n")
    before, owner = remote_refs(remote), owner_state(root)
    checked = []
    real = data_repo._pushing  # noqa: SLF001 - check the application passed the exact refspec

    def seen(repo, push, until):
        checked.append(tuple(push))
        return real(repo, push, until)

    monkeypatch.setattr(data_repo, "_pushing", seen)

    said = data.git("push", "-q", "origin", refspec)  # the application's own wrapper, not raw Git

    assert checked == [("push", "-q", "origin", refspec)]
    assert remote_refs(remote) == before  # no remote ref was created or moved
    assert said.returncode == 1
    assert "names no single remote and branch to check" in said.stderr
    assert owner_state(root) == owner


def test_a_rebase_state_that_cannot_be_read_says_the_whole_error(tmp_path, monkeypatch, whole_error):
    def unknown(*_args: object) -> None:
        raise data_repo.DataRepoError(whole_error)

    monkeypatch.setattr(data_repo.DataRepo, "rebasing", unknown)
    done = subprocess.CompletedProcess(["git", "rebase"], 1, "", whole_error)
    said = data_repo.DataRepo(tmp_path)._settle(done, "git rebase failed", time.monotonic() + 30)  # noqa: SLF001
    git_error = f"CalledProcessError: Command '['git', 'rebase']' returned non-zero exit status 1.\n{whole_error}"
    assert said == (
        f"git rebase failed: {git_error}; DataRepoError: {whole_error}, so it was left as it is for the owner to check"
    )
