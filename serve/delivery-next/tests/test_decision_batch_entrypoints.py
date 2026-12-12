"""Decision saves and the file installation they use."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from owlbear_decisions import Decision, Origin, Scope, State, new_id, storage
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system import data_repo, storage_io
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.state_store import (
    decision_store,
)

from . import test_decision_batch, test_decision_routes
from .test_decision_batch import _seed

shared = test_decision_routes.shared
picking = test_decision_batch.picking
PROJECT = "shop-site"
AT = datetime(2026, 10, 21, 9, tzinfo=UTC)


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Notes live in SQLite", "statement": "Notes live in one SQLite table.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.AUTONOMOUS, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT,
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def test_a_save_of_nothing_needs_no_remote_work(picking, monkeypatch):
    _seed(picking)
    shared = picking.shared
    head = shared.git("rev-parse", "HEAD").stdout
    seen: list[tuple[str, ...]] = []
    real_git = DataRepo.git

    def recording_git(self, *args, **kwargs):
        seen.append(args)
        return real_git(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(DataRepo, "git", recording_git)
        receipts = decision_store.save_all(shared, [], message="decisions: nothing")

    assert receipts == []
    assert not [args for args in seen if args and args[0] in {"fetch", "push", "pull", "rebase", "commit"}]
    assert shared.git("rev-parse", "HEAD").stdout == head


def _after_temporary_fsync_in(m: pytest.MonkeyPatch, folder: Path, action) -> None:
    """Run *action* once, right after the fsync of the first temporary file (`*.tmp`) any writer made in *folder*."""
    real_fsync, done = os.fsync, [False]

    def fsync_then_act(descriptor):
        real_fsync(descriptor)
        if done[0] or not folder.is_dir():
            return
        found = os.fstat(descriptor)
        temporaries = [p for p in folder.iterdir() if p.name.endswith(".tmp")]
        if any(os.path.samestat(found, p.stat(follow_symlinks=False)) for p in temporaries):
            done[0] = True
            action()

    m.setattr(os, "fsync", fsync_then_act)


def _after_temporary_fsync(m: pytest.MonkeyPatch, module, folder: Path, action) -> None:
    """Run *action* once, right after the fsync of a temporary file *module*'s writer makes in *folder*.

    Only that writer's own temporary in the destination folder counts.
    """
    real_own, real_fsync = module.own_temporary, os.fsync
    inside, done = [False], [False]

    @contextlib.contextmanager
    def own(folder_fd, data):
        inside[0] = os.path.samestat(os.fstat(folder_fd), folder.stat())
        try:
            with real_own(folder_fd, data) as temporary:  # its write and fsync run on entering
                inside[0] = False
                yield temporary
        finally:
            inside[0] = False

    def fsync_then_act(descriptor):
        real_fsync(descriptor)
        if inside[0] and not done[0]:
            done[0] = True
            action()

    m.setattr(module, "own_temporary", own)
    m.setattr(os, "fsync", fsync_then_act)


def _tree(folder: Path, read) -> dict[str, bytes]:
    return {p.name: read(p) for p in sorted(folder.iterdir())}


def _git_state(shared: DataRepo) -> tuple[str, str]:
    return shared.git("rev-parse", "HEAD").stdout, shared.git("ls-files", "-s").stdout


def _own_files(folder: Path, read) -> dict[str, bytes]:
    """A folder's files, without a writer's leftover temporary (`.name.tmp`), which is never the owner's."""
    return {name: data for name, data in _tree(folder, read).items() if not name.endswith(".tmp")}


def _swap_while_saving(m: pytest.MonkeyPatch, moment: str, target: Path, swap) -> None:
    if moment == "revision-read":
        real = decision_store.read

        def revision_read(path):
            decision = real(path)
            if path == target:
                swap()
            return decision

        m.setattr(decision_store, "read", revision_read)
    elif moment == "temporary-fsync":
        _after_temporary_fsync_in(m, target.parent, swap)


@pytest.mark.parametrize("moment", ["revision-read", "temporary-fsync", "none"])
def test_a_folder_swapped_while_a_save_plans_or_writes_never_writes_the_foreign_file(
    picking, monkeypatch, tmp_path, moment
):
    """A save updates a decision and its publication is refused. The owner swaps the `decisions` folder for a link to
    a foreign copy holding the same before bytes, while the save checks the revision or while the new bytes'
    temporary file is fsynced. The foreign file is never written, the owner's files stay where the owner moved them,
    Git is as the owner left it. `none` is a refused commit with the original file restored by Git stash.
    """
    _seed(picking)
    shared = picking.shared
    old = make(title="Notes stay in one table")
    assert decision_store.save(shared, old, expected_revision=None, message="decisions: old").published
    update = old.model_copy(update={"title": "Notes stay in one SQLite table"})
    target = shared.root / f"{PROJECT}/decisions/{old.id}.md"
    before = target.read_bytes()
    folder, moved, foreign = target.parent, tmp_path / "moved", tmp_path / "foreign"
    real_read, fired = Path.read_bytes, {}

    def swap() -> None:
        if fired:
            return
        folder.rename(moved)
        shutil.copytree(moved, foreign, ignore=shutil.ignore_patterns("*.tmp"))  # the same before bytes
        folder.symlink_to(foreign, target_is_directory=True)
        fired.update(tree=_own_files(moved, real_read), git=_git_state(shared))

    with monkeypatch.context() as m:
        _swap_while_saving(m, moment, target, swap)
        m.setattr(DataRepo, "commit", lambda *_a, **_k: "saved, but not committed: git refused the commit")
        refusal = ""
        try:
            receipt = decision_store.save(shared, update, expected_revision=old.revision, message="decisions: one")
            assert not receipt.saved
            refusal = receipt.notice
        except decision_store.DecisionsUnavailable as exc:
            refusal = str(exc)

    if moment == "none":
        assert not fired
        assert "git refused the commit" in refusal
        assert target.read_bytes() == before  # the refused save is put back
        return
    assert fired
    assert "not saved" in refusal or "cannot put aside" in refusal, refusal
    assert _tree(foreign, Path.read_bytes) == fired["tree"]  # the foreign file holds its before bytes, nothing more
    assert _tree(moved, Path.read_bytes) == fired["tree"]  # the owner's files, and none of this write's temporary left
    assert fired["tree"][target.name] == before
    assert _git_state(shared) == fired["git"]


class WriterDescriptors:
    """Track only the caller thread's writer acquisitions; forward fault hooks to the real OS module."""

    def __init__(self) -> None:
        self.caller = threading.current_thread()
        self.opened, self.active, self.closed, self.strays = [], set(), [], []

    def __getattr__(self, name):
        return getattr(os, name)

    def open(self, *args, **kwargs):
        descriptor = os.open(*args, **kwargs)
        if threading.current_thread() is self.caller:
            self.opened.append(descriptor)
            self.active.add(descriptor)
        return descriptor

    def close(self, descriptor) -> None:
        caller = threading.current_thread() is self.caller
        if caller and descriptor not in self.active:
            self.strays.append(descriptor)
        os.close(descriptor)
        if caller and descriptor in self.active:
            self.active.remove(descriptor)
            self.closed.append(descriptor)

    def all_closed(self) -> bool:
        return bool(self.opened) and not self.active and not self.strays and len(self.opened) == len(self.closed)


@pytest.fixture
def closed_writer_descriptors(monkeypatch):
    """Every descriptor acquired by these writers on this thread is closed, on success or failure."""
    descriptors = WriterDescriptors()
    monkeypatch.setattr(storage, "os", descriptors)
    yield descriptors
    assert descriptors.all_closed()


def _write_at(tmp_path: Path, root: Path | None = None, layer: Path | None = None) -> Path:
    decision = make(title="Use UTC", statement="All timestamps use UTC.")
    layer = layer or tmp_path / "layer"
    path = storage.decision_path(decision, layer)
    assert storage.write(decision, layer, None, root=root) == decision.revision
    return path


def _at_install(monkeypatch, action) -> None:
    real = storage.install

    def install(*args, **kwargs):
        action()
        return real(*args, **kwargs)

    monkeypatch.setattr(storage, "install", install)


@pytest.mark.usefixtures("closed_writer_descriptors")
def test_an_unfenced_write_lands_with_no_temporary_left(tmp_path):
    path = _write_at(tmp_path)

    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600  # as the temporary file has always been made
    assert [p.name for p in path.parent.iterdir()] == [path.name]


@pytest.mark.parametrize("sync_fails", [False, True], ids=["synced", "sync-failed"])
@pytest.mark.usefixtures("closed_writer_descriptors")
def test_an_installed_file_moved_back_to_its_temporary_name_is_never_cleaned_up(tmp_path, monkeypatch, sync_fails):
    """After the real rename, the owner moves that same open inode back during directory fsync, which may fail."""
    folder = tmp_path / "layer" / "decisions"
    held, moved, checks = {}, [], []
    real_fsync, real_holds = os.fsync, storage.Temporary.holds_name

    def remember_temporary() -> None:
        (temporary,) = _temporaries(folder)
        held.update(path=temporary, identity=temporary.stat(), data=temporary.read_bytes())

    def checking_name(self) -> bool:
        checks.append(bool(moved))
        held["descriptor"] = self.descriptor
        assert os.path.samestat(os.fstat(self.descriptor), held["identity"])
        return real_holds(self)

    def owner_moves_during_directory_fsync(descriptor) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            assert os.path.samestat(os.fstat(descriptor), folder.stat())
            assert os.path.samestat(os.fstat(held["descriptor"]), held["identity"])
            (installed,) = folder.iterdir()
            assert installed.suffix == ".md"
            assert os.path.samestat(installed.stat(), held["identity"])
            installed.replace(held["path"])
            assert os.path.samestat(held["path"].stat(), held["identity"])
            moved.append(installed)
            if sync_fails:
                raise OSError(errno.EIO, "directory fsync failed")
        real_fsync(descriptor)

    monkeypatch.setattr(storage.Temporary, "holds_name", checking_name)
    monkeypatch.setattr(os, "fsync", owner_moves_during_directory_fsync)
    _at_install(monkeypatch, remember_temporary)
    if sync_fails:
        with pytest.raises(OSError, match="directory fsync failed") as refused:
            _write_at(tmp_path)
        assert refused.value.errno == errno.EIO
    else:
        _write_at(tmp_path)

    assert len(moved) == 1
    assert held["path"].is_file()
    assert os.path.samestat(held["path"].stat(), held["identity"])
    assert held["path"].read_bytes() == held["data"]
    assert checks == [False]  # ownership is checked before install, never again after the name was consumed
    assert list(folder.iterdir()) == [held["path"]]


@pytest.mark.parametrize("case", ["own", "replaced-name", "unknown"])
@pytest.mark.usefixtures("closed_writer_descriptors")
def test_a_refused_write_removes_only_its_own_temporary(tmp_path, monkeypatch, case):
    """`own`: the refused write's temporary is removed. `replaced-name`: someone else's file now holds that name and is
    left as it is. `unknown`: whether the temporary is still its own cannot be read, so the error is raised.
    """
    folder = tmp_path / "layer" / "decisions"
    owner = b"someone else's file\n"
    seen: list[str] = []
    real_stat = os.stat

    def unreadable(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and str(path).endswith(".tmp"):
            raise PermissionError(13, "the folder cannot be read", str(path))
        return real_stat(path, *args, **kwargs)

    def refusing_install() -> None:
        (temporary,) = [p for p in folder.iterdir() if p.name.endswith(".tmp")]
        seen.append(temporary.name)
        if case == "replaced-name":
            other = folder / "other"
            other.write_bytes(owner)
            other.replace(temporary)  # the same name, now another file
        if case == "unknown":
            scope[0].setattr(os, "stat", unreadable)
        msg = "the install refused"
        raise RuntimeError(msg)

    error = PermissionError if case == "unknown" else RuntimeError
    scope: list[pytest.MonkeyPatch] = []
    with monkeypatch.context() as m:
        scope.append(m)
        _at_install(m, refusing_install)
        with pytest.raises(error):
            _write_at(tmp_path)

    left = {p.name: p.read_bytes() for p in folder.iterdir()}
    if case == "own":
        assert left == {}  # neither the destination nor the temporary
    elif case == "replaced-name":
        assert left == {seen[0]: owner}
    else:
        assert list(left) == seen  # not removed while it is unknown whose it is


def _temporaries(folder: Path) -> list[Path]:
    return [p for p in folder.iterdir() if p.name.endswith(".tmp")]


def _substitute(folder: Path, data: bytes) -> str:
    """Put another file, holding *data*, at the name of the one temporary file in *folder*; that name."""
    (temporary,) = _temporaries(folder)
    other = folder / "other"
    other.write_bytes(data)
    other.replace(temporary)
    return temporary.name


@pytest.mark.usefixtures("closed_writer_descriptors")
def test_a_replaced_temporary_is_never_installed(tmp_path, monkeypatch):
    folder = tmp_path / "layer" / "decisions"
    substitute = b"someone else's file\n"
    names: list[str] = []

    def substitute_before_install() -> None:
        names.append(_substitute(folder, substitute))

    _at_install(monkeypatch, substitute_before_install)
    with pytest.raises(storage.TemporaryReplacedError):
        _write_at(tmp_path)

    assert {p.name: p.read_bytes() for p in folder.iterdir()} == {names[0]: substitute}  # nothing moved or removed


def test_a_save_whose_temporary_name_is_substituted_installs_nothing(picking, monkeypatch):
    """During the save's own write, after its temporary is durable, another file takes the name."""
    _seed(picking)
    shared = picking.shared
    old = make(title="Notes stay in one table")
    assert decision_store.save(shared, old, expected_revision=None, message="decisions: old").published
    update = old.model_copy(update={"title": "Notes stay in one SQLite table"})
    target = shared.root / f"{PROJECT}/decisions/{old.id}.md"
    before, substitute = target.read_bytes(), b"someone else's file\n"
    git, names = _git_state(shared), []

    with monkeypatch.context() as m:
        _after_temporary_fsync(m, storage, target.parent, lambda: names.append(_substitute(target.parent, substitute)))
        receipt = decision_store.save(shared, update, expected_revision=old.revision, message="decisions: one")
        assert not receipt.saved
        assert "was replaced" in receipt.notice

    assert target.read_bytes() == before  # the decision is not overwritten by the substitute
    assert (target.parent / names[0]).read_bytes() == substitute  # and the substitute is not removed
    assert _git_state(shared) == git
    assert decision_store.load(shared, PROJECT).snapshot.get(old.id).decision.revision == old.revision


@pytest.mark.usefixtures("closed_writer_descriptors")
def test_a_recreated_temporary_name_is_left_while_the_write_still_holds_its_file_open(tmp_path, monkeypatch):
    """The owner removes the temporary and makes another file at its name; the write's descriptor is still open, so
    that file cannot have the same device and inode, and the cleanup leaves it."""
    folder = tmp_path / "layer" / "decisions"
    recreated = b"the owner's new file\n"
    held: list[tuple[int, tuple[int, int]]] = []
    real_holds = storage.Temporary.holds_name

    def holds_with_a_live_descriptor(self) -> bool:
        found = os.fstat(self.descriptor)  # raises if the descriptor were already closed
        held.append(((found.st_dev, found.st_ino) == self.identity, self.identity))
        return real_holds(self)

    def recreate_before_install() -> None:
        (temporary,) = _temporaries(folder)
        temporary.unlink()
        temporary.write_bytes(recreated)
        msg = "the install refused"
        raise RuntimeError(msg)

    with monkeypatch.context() as m:
        m.setattr(storage.Temporary, "holds_name", holds_with_a_live_descriptor)
        _at_install(m, recreate_before_install)
        with pytest.raises(RuntimeError, match="install refused"):
            _write_at(tmp_path)

    ((live, identity),) = held
    assert live
    ((name, data),) = [(p, p.read_bytes()) for p in folder.iterdir()]
    assert data == recreated
    found = name.stat()
    assert (found.st_dev, found.st_ino) != identity


@pytest.mark.parametrize("fault", ["first-fstat", "write"])
def test_a_fault_while_the_temporary_is_made_leaks_no_descriptor(
    tmp_path, monkeypatch, fault, closed_writer_descriptors
):
    """`first-fstat`: the file's identity cannot be read, so its name is left rather than guessed at. `write`: the
    identity is known, so the file is removed. Either way every descriptor is closed and the error is raised."""
    folder = tmp_path / "layer" / "decisions"
    descriptors = closed_writer_descriptors
    made: list[int] = []
    real_open, real_fstat, real_write = descriptors.open, os.fstat, os.write

    def recording_open(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if (
            threading.current_thread() is descriptors.caller
            and kwargs.get("dir_fd") is not None
            and str(path).endswith(".tmp")
        ):
            made.append(descriptor)
        return descriptor

    def failing_fstat(descriptor, *args, **kwargs):
        if threading.current_thread() is descriptors.caller and fault == "first-fstat" and descriptor in made:
            raise OSError(5, "Input/output error")
        return real_fstat(descriptor, *args, **kwargs)

    def failing_write(descriptor, data):
        if threading.current_thread() is descriptors.caller and fault == "write" and descriptor in made:
            raise OSError(5, "Input/output error")
        return real_write(descriptor, data)

    with monkeypatch.context() as m:
        m.setattr(descriptors, "open", recording_open)
        m.setattr(descriptors, "fstat", failing_fstat)
        m.setattr(descriptors, "write", failing_write)
        with pytest.raises(OSError, match="Input/output error"):
            _write_at(tmp_path)

    assert descriptors.all_closed()
    assert made
    left = [p.name for p in folder.iterdir()]
    if fault == "write":
        assert left == []  # its identity was known, so its own file is removed
    else:
        assert len(left) == 1  # whose file the name holds is unknown, so it is left, and the error is raised
        assert left[0].endswith(".tmp")


@pytest.mark.parametrize("fault", ["file-fsync", "rename"])
@pytest.mark.usefixtures("closed_writer_descriptors")
def test_a_failure_before_install_removes_the_owned_temporary(tmp_path, monkeypatch, fault):
    real_fsync, real_replace = os.fsync, os.replace
    failed = []

    def failing_fsync(descriptor):
        if fault == "file-fsync" and stat.S_ISREG(os.fstat(descriptor).st_mode):
            failed.append(fault)
            raise OSError(errno.EIO, "file fsync failed")
        real_fsync(descriptor)

    def failing_replace(*args, **kwargs):
        if fault == "rename":
            failed.append(fault)
            raise PermissionError(errno.EACCES, "rename failed")
        return real_replace(*args, **kwargs)

    monkeypatch.setattr(os, "fsync", failing_fsync)
    monkeypatch.setattr(os, "replace", failing_replace)
    error = PermissionError if fault == "rename" else OSError
    with pytest.raises(error, match="failed") as refused:
        _write_at(tmp_path)

    assert refused.value.errno == (errno.EACCES if fault == "rename" else errno.EIO)
    assert failed == [fault]
    assert list((tmp_path / "layer" / "decisions").iterdir()) == []


@pytest.mark.usefixtures("closed_writer_descriptors")
def test_a_folder_moved_or_linked_away_before_install_changes_nothing_in_either_folder(tmp_path, monkeypatch):
    """Before the temporary is installed, the owner moves the folder aside and links its path to a foreign
    folder. The folder held open no longer is the one the path names, so nothing is renamed, removed or fsynced in
    either: the owner's moved folder keeps what it held, the foreign one is untouched, and no descriptor stays open."""
    folder = tmp_path / "layer" / "decisions"
    moved, foreign = tmp_path / "moved", tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "marker.txt").write_text("foreign\n")
    synced: list[os.stat_result] = []
    real_fsync = os.fsync
    held: dict[str, bytes] = {}

    def recording_fsync(descriptor: int) -> None:
        found = os.fstat(descriptor)
        if stat.S_ISDIR(found.st_mode):
            synced.append(found)
        real_fsync(descriptor)

    def owner_swaps() -> None:
        held.update({p.name: p.read_bytes() for p in folder.iterdir() if not p.name.endswith(".tmp")})
        folder.rename(moved)
        folder.symlink_to(foreign, target_is_directory=True)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", recording_fsync)
        _at_install(m, owner_swaps)
        with pytest.raises(storage.FolderMovedError):
            _write_at(tmp_path)

    assert {p.name: p.read_bytes() for p in moved.iterdir()} == held  # nothing renamed or removed, no temporary left
    assert {p.name: p.read_text() for p in foreign.iterdir()} == {"marker.txt": "foreign\n"}
    assert not any(os.path.samestat(found, foreign.stat()) for found in synced)


def _files_below(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_a_higher_folder_linked_back_to_itself_before_install_refuses_within_the_root(tmp_path, monkeypatch):
    """The trusted root holds `layer/decisions`; before install the owner moves `layer` aside and links its name back
    to it. `decisions` is still the folder held open, but `layer` is a link now: nothing is renamed or removed.
    """
    root = tmp_path / "checkout"
    layer, moved = root / "layer", tmp_path / "moved-layer"
    held: dict[str, bytes] = {}

    def owner_links_back() -> None:
        held.update({k: v for k, v in _files_below(layer).items() if not k.endswith(".tmp")})
        layer.rename(moved)
        layer.symlink_to(moved, target_is_directory=True)

    _at_install(monkeypatch, owner_links_back)
    with pytest.raises(storage.FolderMovedError):
        _write_at(tmp_path, root, layer)

    assert _files_below(moved) == held  # nothing renamed, removed or left behind in the owner's moved folder


def test_a_default_writer_or_a_link_above_the_root_keeps_its_symlink_semantics(tmp_path):
    """Without a root, a writer follows its folder's path through a linked folder as it always has; with one, a link
    above the root, such as an operating system's folder alias, is never checked.
    """
    real, alias = tmp_path / "real", tmp_path / "alias"
    (real / "checkout").mkdir(parents=True)
    alias.symlink_to(real, target_is_directory=True)
    root = alias / "checkout"
    (tmp_path / "linked-real").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "linked-real", target_is_directory=True)

    path = _write_at(tmp_path, root, root / "layer")
    plain = _write_at(tmp_path / "linked", layer=tmp_path / "linked" / "layer")

    assert path.exists()
    assert plain.exists()
    assert all(not p.name.endswith(".tmp") for p in tmp_path.rglob("*"))


THIRD = b"the owner's own third image\n"


def _remote_main(remote: Path) -> str:
    said = subprocess.run(  # noqa: S603 - a fixed git command on the test's own bare repository
        [resolve_git_executable(), "--git-dir", str(remote), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    )
    return said.stdout.strip()


def _update_and_successor(picking) -> tuple[list[tuple[Decision, str | None]], Path, bytes]:
    """A save updating a published decision (first) and adding a successor; the updated file and its before image."""
    shared = picking.shared
    old = make(title="Notes stay in one table")
    assert decision_store.save(shared, old, expected_revision=None, message="decisions: old").published
    update = old.model_copy(update={"title": "Notes stay in one SQLite table"})
    successor = make(title="Use UTC", statement="All timestamps use UTC.")
    path = shared.root / PROJECT / "decisions" / f"{old.id}.md"
    return [(update, old.revision), (successor, None)], path, path.read_bytes()


def _owner_commits_as_git_pushes(m: pytest.MonkeyPatch, first: Path, at: int, pushes: list, before=None) -> None:
    """At the *at*-th push, after every check and HEAD's last read, the owner commits a third image on top of HEAD;
    only then does Git run the push. Each push's arguments are recorded; *before* runs ahead of the first push."""
    real_git = DataRepo.git

    def git(self, *args, **kwargs):
        if args[:1] == ("push",):
            pushes.append(args)
            if len(pushes) == 1 and before is not None:
                before()
            if len(pushes) == at:
                first.write_bytes(THIRD)
                real_git(self, "commit", "-qam", "the owner's own commit")
        return real_git(self, *args, **kwargs)

    m.setattr(DataRepo, "git", git)


def _owner_commit_kept_unpublished(shared: DataRepo, remote: Path, first: Path, pushes: list) -> str:
    """The pushed commit is HEAD's parent, named by its id in the refspec; the owner's commit stays local only."""
    local = shared.git("rev-parse", "HEAD").stdout.strip()
    sent = _remote_main(remote)
    assert shared.git("log", "-1", "--format=%s").stdout.strip() == "the owner's own commit"
    assert sent == shared.git("rev-parse", "HEAD~1").stdout.strip()
    assert pushes[-1][-1] == f"{sent}:refs/heads/main"  # the refspec names the commit checked, not HEAD
    assert shared.git("merge-base", "--is-ancestor", local, sent).returncode  # the owner's commit was not sent
    assert first.read_bytes() == THIRD
    assert shared.git("status", "--porcelain").stdout == ""  # the owner's commit, index and worktree as they were
    return sent


def test_an_explicit_push_sends_the_named_commit_and_not_an_owner_commit_made_as_git_pushes(
    picking, shared_repo, monkeypatch
):
    _seed(picking)
    shared, remote = picking.shared, shared_repo[1]
    first = shared.root / "notes.txt"
    first.write_text("an unpublished commit\n")
    shared.git("add", "-A")
    shared.git("commit", "-qm", "unpublished")
    head = shared.git("rev-parse", "HEAD").stdout.strip()
    pushes: list = []

    with monkeypatch.context() as m:
        _owner_commits_as_git_pushes(m, first, 1, pushes)
        sent = shared.git("push", "-q", "origin", f"{head}:refs/heads/main")
        assert sent.returncode == 0, sent.stderr

    assert _owner_commit_kept_unpublished(shared, remote, first, pushes) == head


def _git_in(where: Path, *args: str) -> str:
    said = subprocess.run(  # noqa: S603 - _git_in callers build fixture Git add/branch/checkout/clone argv and repository operands; no shell.
        [resolve_git_executable(), *args], cwd=where, check=True, capture_output=True, text=True
    )
    return said.stdout.strip()


def test_a_failed_commit_stashes_every_file_without_moving_head(picking, shared_repo):
    _seed(picking)
    shared, remote = picking.shared, shared_repo[1]
    items, _, _ = _update_and_successor(picking)
    published, head = _remote_main(remote), shared.git("rev-parse", "HEAD").stdout.strip()
    hook = shared.root / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\necho refused by a hook >&2\nexit 1\n")
    hook.chmod(0o755)

    receipts = decision_store.save_all(shared, items, message="decisions: two")

    assert not any(r.saved for r in receipts)
    assert all("refused by a hook" in r.notice and "Git stash" in r.notice for r in receipts)
    assert _remote_main(remote) == published
    assert shared.git("rev-parse", "HEAD").stdout.strip() == head
    assert all(d.id in shared.git("stash", "list").stdout for d, _ in items)
    seen = decision_store.load(shared, PROJECT).snapshot
    assert all(not seen.active(d.id) for d, expected in items if expected is None)
    assert all(seen.get(d.id).decision.revision == expected for d, expected in items if expected is not None)


def test_commit_hook_output_does_not_prevent_publication(picking, shared_repo):
    """Hooks that print a summary line of their own, naming another commit, do not change which commit Git names:
    the save's commit is published as before."""
    _seed(picking)
    shared, remote = picking.shared, shared_repo[1]
    items, _, _ = _update_and_successor(picking)
    head = shared.git("rev-parse", "HEAD").stdout.strip()
    hooks = Path(shared.git("rev-parse", "--absolute-git-dir").stdout.strip()) / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "commit-msg", "post-commit"):
        (hooks / name).write_text(f'#!/bin/sh\necho "[main {head}] {name} prints a summary of its own"\n')
        (hooks / name).chmod(0o755)

    receipts = decision_store.save_all(shared, items, message="decisions: two")

    assert all(r.published for r in receipts)
    assert _remote_main(remote) == shared.git("rev-parse", "HEAD").stdout.strip() != head


# Another process takes the batch lock, says so, and lets it go only when told to, then says that too.


# own wiring apart (refused while held, goes on once freed); the deadline edges are push's.


def test_git_is_given_only_what_is_left_of_its_deadline(tmp_path, monkeypatch):
    """A Git command with a deadline gets only the time left, however short, and none once it passed; one without a
    deadline gets the usual cap."""
    seen, real_run = [], subprocess.run

    def recording_run(*args, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", recording_run)
        deadline = time.monotonic() + 0.2
        data_repo._git(tmp_path, "--version", until=deadline)  # noqa: SLF001
        data_repo._git(tmp_path, "--version")  # noqa: SLF001
        expired = data_repo._git(tmp_path, "--version", until=time.monotonic() - 0.001)  # noqa: SLF001

    assert len(seen) == 2  # the expired command never started
    assert 0 < seen[0] <= 0.2  # less than half a second left: that, and no floor
    assert seen[1] == data_repo.GIT_SECONDS
    assert (expired.returncode, expired.stdout) == (128, "")
    assert "deadline passed" in expired.stderr


def _another_clone_moves_the_remote_on(remote: Path, other: Path) -> str:
    _git_in(other.parent, "clone", "-q", str(remote), str(other))
    (other / "elsewhere.txt").write_text("another clone\n")
    _git_in(other, "add", "-A")
    _git_in(other, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "another clone's commit")
    _git_in(other, "push", "-q")
    return _git_in(other, "rev-parse", "HEAD")


def test_a_rejected_push_still_catches_up_with_a_remote_that_moved_on(picking, shared_repo, monkeypatch, tmp_path):
    _seed(picking)
    shared, remote = picking.shared, shared_repo[1]
    items, _, _ = _update_and_successor(picking)
    moved = []
    publish = DataRepo.publish

    def overtaken(repo, *args, **kwargs):
        moved.append(_another_clone_moves_the_remote_on(remote, tmp_path / "other"))
        return publish(repo, *args, **kwargs)

    monkeypatch.setattr(DataRepo, "publish", overtaken)
    receipts = decision_store.save_all(shared, items, message="decisions: two")

    assert all(r.published for r in receipts)
    assert moved == [shared.git("rev-parse", "HEAD^1").stdout.strip()]
    assert shared.git("rev-parse", "HEAD").stdout.strip() == _remote_main(remote)


# would wait on a pipe is killed at the child's timeout, its locks go with it, and nothing is ever written into the
CHILD = r"""
import json, os, sys
from pathlib import Path
from owlbear_delivery_next.local_system import storage_io
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.state_store import decision_store
spec = json.loads(sys.argv[1])
shared, target, fired, armed = DataRepo(Path(spec["root"])), Path(spec["target"]), [], []

def to_pipe():
    if not fired:
        fired.append(True)
        target.unlink(missing_ok=True)
        os.mkfifo(target)

def after(owner, name, then):
    real = getattr(owner, name)
    def wrapped(*args, **kwargs):
        said = real(*args, **kwargs)
        then()
        return said
    setattr(owner, name, wrapped)

when, action = spec["when"], spec["action"]
if when == "make-dirs":  # after the revision check, before the writer reads the file again
    real_batch = decision_store.write_batch
    def armed_batch(*args, **kwargs):
        armed.append(True)
        return real_batch(*args, **kwargs)
    decision_store.write_batch = armed_batch
    after(storage_io, "_sync_held", lambda: to_pipe() if armed else None)
elif when == "after-replace":  # the temporary is renamed into place; then its folder is moved and a pipe takes its name
    real_replace = Path.replace
    def replace_then_swap(self, dest):
        said = real_replace(self, dest)
        if not fired:
            fired.append(True)
            folder = Path(dest).parent
            folder.rename(folder.with_name(folder.name + "-moved"))
            os.mkfifo(folder)
        return said
    Path.replace = replace_then_swap
try:
    if action == "save":
        old = decision_store.load(shared, spec["project"]).snapshot.get(spec["id"]).decision
        update = old.model_copy(update={"title": "Notes stay in one SQLite table"})
        said = [r.saved for r in decision_store.save_all(shared, [(update, old.revision)], message="decisions: one")]
    elif action == "atomic-write":
        said = storage_io.atomic_write(target, "the new content\n").st_ino
    else:
        storage_io.fsync_dir(target)
        said = "synced"
    print(json.dumps({"fired": bool(fired), "outcome": "returned", "said": said}))
except Exception as exc:
    print(json.dumps({"fired": bool(fired), "outcome": type(exc).__name__, "said": str(exc)}))
"""
CHILD_SECONDS = 15  # under the suite's own per-test timeout, so a child still waiting is reported here as hung


def _bounded(spec: dict) -> dict:
    """What *spec*'s child reported; "hung" when it was still waiting at its timeout and was killed."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    try:
        done = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
            [sys.executable, "-c", CHILD, json.dumps(spec)],
            capture_output=True, text=True, timeout=CHILD_SECONDS, env=env, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return {"outcome": "hung", "fired": True, "said": ""}
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_a_folder_fsync_refuses_a_pipe_or_a_link_at_the_folders_name(tmp_path):
    """A pipe swapped in for a moved folder is refused without waiting, a link is never synced through, and a plain
    folder is synced as before."""
    pipe, link, folder = tmp_path / "pipe", tmp_path / "link", tmp_path / "folder"
    folder.mkdir()
    os.mkfifo(pipe)
    link.symlink_to(folder, target_is_directory=True)

    said = _bounded({"root": str(tmp_path), "target": str(pipe), "action": "fsync-dir", "when": "none"})

    assert said["outcome"] != "hung", said
    assert said["outcome"] in {"NotADirectoryError", "OSError"}, said
    with pytest.raises(OSError, match=r"Errno"):
        storage_io.fsync_dir(link)
    storage_io.fsync_dir(folder)


def test_a_regular_file_is_read_and_a_missing_one_is_none(tmp_path):
    """The checked reader reads a regular file whole and names a missing one None; a link or a pipe raises at once."""
    regular, missing, pipe, link = tmp_path / "regular", tmp_path / "missing", tmp_path / "pipe", tmp_path / "link"
    regular.write_bytes(b"bytes\n" * 20000)
    os.mkfifo(pipe)
    link.symlink_to(regular)

    assert storage_io.read_regular(regular) == b"bytes\n" * 20000
    assert storage_io.read_regular(missing) is None
    assert storage_io.read_regular(tmp_path / "no-folder" / "missing") is None
    with pytest.raises(storage_io.NotRegularError):
        storage_io.read_regular(pipe)
    with pytest.raises(OSError, match=r"Errno"):
        storage_io.read_regular(link)


def test_an_atomic_writes_folder_swapped_for_a_pipe_after_its_rename_is_refused_without_waiting(tmp_path):
    """The writer renames its temporary into place; then the folder is moved aside and a pipe takes its name before
    the folder is synced. The sync refuses without waiting, the pipe is left as it is, and the moved folder holds the
    written file alone, with no temporary left behind."""
    folder = tmp_path / "decisions"
    folder.mkdir()
    (folder / "record.json").write_text("the old content\n")
    spec = {"root": str(tmp_path), "target": str(folder / "record.json"), "action": "atomic-write"}

    said = _bounded({**spec, "when": "after-replace"})

    assert said["outcome"] != "hung", said
    assert said["fired"]
    assert said["outcome"] in {"NotADirectoryError", "OSError"}, said
    assert stat.S_ISFIFO(os.lstat(folder).st_mode)  # the pipe stays, never followed, recreated or written into
    moved = tmp_path / "decisions-moved"
    assert {p.name: p.read_text() for p in moved.iterdir()} == {"record.json": "the new content\n"}


def test_an_atomic_write_returns_the_identity_of_the_file_it_wrote(tmp_path):
    """With nothing swapped, the write lands, its folder is synced and its answer is the written file's own inode."""
    target = tmp_path / "record.json"
    target.write_text("the old content\n")
    old = target.stat().st_ino

    written = storage_io.atomic_write(target, "the new content\n")

    assert target.read_text() == "the new content\n"
    assert (written.st_ino, written.st_dev) == (target.stat().st_ino, target.stat().st_dev)
    assert written.st_ino != old  # a new file, renamed over the old one
    assert [p.name for p in tmp_path.iterdir()] == ["record.json"]  # no temporary left


def test_an_atomic_write_does_not_clean_a_foreign_temporary_after_its_rename(tmp_path, monkeypatch):
    folder, moved, foreign = tmp_path / "folder", tmp_path / "moved", tmp_path / "foreign"
    folder.mkdir()
    foreign.mkdir()
    target, planted, real_replace = folder / "record.json", [], Path.replace

    def replace_then_link(source, destination):
        result = real_replace(source, destination)
        if Path(destination) == target:
            folder.rename(moved)
            other = foreign / source.name
            other.write_text("foreign contents")
            planted.append(other)
            folder.symlink_to(foreign, target_is_directory=True)
        return result

    monkeypatch.setattr(Path, "replace", replace_then_link)
    with pytest.raises(OSError, match=r"Errno"):
        storage_io.atomic_write(target, "new contents")
    assert len(planted) == 1
    assert planted[0].read_text() == "foreign contents"
    assert folder.is_symlink()
    assert (moved / "record.json").read_text() == "new contents"
    assert [p.name for p in moved.iterdir()] == ["record.json"]


def test_an_atomic_write_still_removes_its_temporary_when_the_rename_is_refused(tmp_path, monkeypatch):
    target, real_replace = tmp_path / "record.json", Path.replace
    target.write_text("old contents")

    def refuse(source, destination):
        if Path(destination) == target:
            msg = "simulated rename refusal"
            raise OSError(msg)
        return real_replace(source, destination)

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(OSError, match="rename refusal"):
        storage_io.atomic_write(target, "new contents")
    assert target.read_text() == "old contents"
    assert [p.name for p in tmp_path.iterdir()] == ["record.json"]


def test_a_decision_file_swapped_for_a_pipe_as_its_folder_is_synced_is_refused_and_never_waited_on(
    picking, shared_repo
):
    """A save checks the revision; while `make_dirs` syncs the decision's folder, the owner swaps the file
    for a pipe. The writer refuses it without waiting, leaving the pipe, the commit, and the remote alone."""
    _seed(picking)
    shared, remote = picking.shared, shared_repo[1]
    items, first, _ = _update_and_successor(picking)
    spec = {"root": str(shared.root), "target": str(first), "action": "save", "when": "make-dirs", "project": PROJECT}
    spec["id"] = items[0][0].id
    git, published = _git_state(shared), _remote_main(remote)

    said = _bounded(spec)

    assert said["outcome"] != "hung", said
    assert said["fired"]
    assert (said["outcome"], said["said"]) == ("returned", [False])
    assert stat.S_ISFIFO(os.lstat(first).st_mode)  # the pipe is left as it is, never read, written or replaced
    assert _git_state(shared) == git
    assert _remote_main(remote) == published


def _entries_below(folder: Path) -> dict[str, bytes | None]:
    """Every entry under *folder*, folders included (None), each file with its bytes; links are listed, not followed."""
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() and not p.is_symlink() else None
        for p in sorted(folder.rglob("*"))
    }


@pytest.mark.parametrize("linked_to", ["foreign", "moved"])
def test_a_project_folder_linked_away_as_the_root_is_synced_never_gets_a_folder_made_through_it(
    picking, monkeypatch, tmp_path, linked_to
):
    """A save makes its project's missing `decisions` folder. While the checkout's root is synced first, the owner
    moves the project folder aside and links its name to a foreign folder or back to the moved folder. Neither folder
    is changed: the save refuses before it makes any folder."""
    shared = picking.shared
    project, foreign, moved = shared.root / PROJECT, tmp_path / "foreign", tmp_path / "moved"
    assert project.is_dir()
    assert not (project / "decisions").exists()
    foreign.mkdir()
    (foreign / "keep.txt").write_text("the foreign folder's own file\n")
    theirs, ours, root = _entries_below(foreign), _entries_below(project), shared.root.stat()
    real_fsync, real_batch, armed, fired = os.fsync, decision_store.write_batch, [], []

    def batch(*args, **kwargs):
        armed.append(True)
        return real_batch(*args, **kwargs)

    def fsync(fd: int) -> None:
        real_fsync(fd)
        if armed and not fired and os.path.samestat(os.fstat(fd), root):  # the real sync of the root itself
            fired.append(True)
            project.rename(moved)
            project.symlink_to(foreign if linked_to == "foreign" else moved, target_is_directory=True)

    with monkeypatch.context() as m:
        m.setattr(decision_store, "write_batch", batch)
        m.setattr(os, "fsync", fsync)
        with contextlib.suppress(decision_store.DecisionsUnavailable):
            decision_store.save(shared, make(title="Use UTC"), expected_revision=None, message="decisions: one")

    assert fired, "the root was never synced while the save made its folders"
    assert _entries_below(foreign) == theirs  # first: nothing was made or written in the foreign folder
    assert _entries_below(moved) == ours  # nor in the owner's project folder, moved aside
    assert project.is_symlink()
