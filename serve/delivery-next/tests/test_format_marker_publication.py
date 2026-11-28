"""A missing publication marker is created exclusively; an owner's collided marker stays authoritative."""

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from owlbear_delivery_next.state_store import fd_tree, format_marker
from owlbear_delivery_next.state_store.database import MARKER, STORE_FORMAT, FormatTooNewError, StoreError


def _owner_after_absence(monkeypatch, target: Path, text: bytes) -> list[int]:
    real_read = fd_tree.read_at
    identity: list[int] = []

    def read(dfd, name):
        found = real_read(dfd, name)
        if (
            name == MARKER
            and found is None
            and not identity
            and target.exists()
            and fd_tree.ident(os.fstat(dfd)) == fd_tree.ident(target.stat())
        ):
            (target / MARKER).write_bytes(text)
            identity.extend(fd_tree.ident((target / MARKER).stat()))
        return found

    monkeypatch.setattr(fd_tree, "read_at", read)
    return identity


@pytest.mark.parametrize("value", [8, 1000])
def test_a_future_marker_created_after_absence_is_never_overwritten(tmp_path, monkeypatch, marker_io, value):
    target = tmp_path / "target"
    target.mkdir()
    text = f"{value}\n".encode()
    owner = _owner_after_absence(monkeypatch, target, text)
    tfd = os.open(target, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(FormatTooNewError, match=f"store format {value} is newer than 7"):
            format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)

    assert owner
    assert (target / MARKER).read_bytes() == text
    assert fd_tree.ident((target / MARKER).stat()) == owner
    assert sorted(p.name for p in target.iterdir()) == [MARKER]
    _closed(marker_io)


def _observe_syncs(monkeypatch, target: Path) -> list[tuple[str, list[int]]]:
    real_sync = os.fsync
    events: list[tuple[str, list[int]]] = []

    def sync(fd):
        held = fd_tree.ident(os.fstat(fd))
        if target.exists() and held == fd_tree.ident(target.stat()):
            events.append(("directory", held))
        marker = target / MARKER
        if marker.is_file() and held == fd_tree.ident(marker.stat()):
            events.append(("marker", held))
        return real_sync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    return events


def _assert_durable(events: list, target: Path) -> None:
    marker_sync = ("marker", fd_tree.ident((target / MARKER).stat()))
    folder_sync = ("directory", fd_tree.ident(target.stat()))
    assert marker_sync in events
    assert folder_sync in events[events.index(marker_sync) + 1 :]


@pytest.mark.parametrize("collision", [False, True], ids=["existing", "collided"])
@pytest.mark.parametrize("value", [1, STORE_FORMAT])
def test_a_supported_owner_marker_keeps_its_bytes_and_inode_and_is_synced(tmp_path, monkeypatch, collision, value):
    target = tmp_path / "target"
    target.mkdir()
    text = f" \t{value:02d}\r\n".encode()
    if collision:
        owner = _owner_after_absence(monkeypatch, target, text)
    else:
        (target / MARKER).write_bytes(text)
        owner = fd_tree.ident((target / MARKER).stat())
    events = _observe_syncs(monkeypatch, target)
    tfd = os.open(target, fd_tree.DIR_FLAGS)
    try:
        format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)

    assert owner
    assert (target / MARKER).read_bytes() == text
    assert fd_tree.ident((target / MARKER).stat()) == owner
    _assert_durable(events, target)
    assert sorted(p.name for p in target.iterdir()) == [MARKER]


def test_a_genuinely_absent_marker_is_created_at_the_current_format_and_synced(tmp_path, monkeypatch, creation_io):
    events = _observe_syncs(monkeypatch, tmp_path)
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)

    assert (tmp_path / MARKER).read_text() == f"{STORE_FORMAT}\n"
    _assert_durable(events, tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [MARKER]
    _closed(creation_io)
    assert fd_tree.ident((tmp_path / MARKER).stat()) == creation_io[0][1]


@pytest.mark.parametrize("text", [b"", b" \n", b"0\n", b"x9\n", b"\xff\n"])
def test_an_invalid_regular_collision_is_not_absence_and_is_kept(tmp_path, monkeypatch, marker_io, text):
    owner = _owner_after_absence(monkeypatch, tmp_path, text)
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(StoreError):
            format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)

    assert owner
    assert (tmp_path / MARKER).read_bytes() == text
    assert fd_tree.ident((tmp_path / MARKER).stat()) == owner
    _closed(marker_io)


@pytest.fixture
def marker_io(monkeypatch):
    real, opened = fd_tree.open_file, []

    def capture(dfd, name):
        fd = real(dfd, name)
        opened.append((fd, fd_tree.ident(os.fstat(fd))))
        return fd

    monkeypatch.setattr(fd_tree, "open_file", capture)
    return opened


def _closed(opened):
    assert opened
    for fd, _ in opened:
        with pytest.raises(OSError, match="Bad file descriptor") as caught:
            os.fstat(fd)
        assert caught.value.errno == errno.EBADF


class _HandoverError(BaseException):
    pass


@pytest.mark.parametrize("failure", ["oserror", "baseexception"])
def test_a_failed_marker_fdopen_handover_closes_its_owned_descriptor(tmp_path, monkeypatch, marker_io, failure):
    marker = tmp_path / MARKER
    marker.write_bytes(b"7\n")
    owner = fd_tree.ident(marker.stat())
    error = OSError(errno.ENOMEM, "injected fdopen failure") if failure == "oserror" else _HandoverError("interrupted")

    def refuse(fd, *_args, **_kwargs):
        assert fd == marker_io[0][0]
        raise error

    monkeypatch.setattr(os, "fdopen", refuse)
    expected = StoreError if failure == "oserror" else _HandoverError
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(expected) as caught:
            format_marker.ensure_home(tfd)
        assert caught.value.__cause__ is error if failure == "oserror" else caught.value is error
        _closed(marker_io)
    finally:
        os.close(tfd)

    assert marker.read_bytes() == b"7\n"
    assert fd_tree.ident(marker.stat()) == owner


@pytest.fixture
def creation_io(monkeypatch):
    real, opened = os.open, []

    def capture(name, flags, mode=0o777, *, dir_fd=None):
        fd = real(name, flags, mode, dir_fd=dir_fd)
        if name == MARKER and flags & os.O_CREAT:
            assert flags & os.O_EXCL
            opened.append((fd, fd_tree.ident(os.fstat(fd))))
        return fd

    monkeypatch.setattr(os, "open", capture)
    return opened


@pytest.mark.parametrize("failure", ["oserror", "baseexception"])
def test_a_failed_creation_fdopen_handover_closes_its_owned_descriptor(tmp_path, monkeypatch, creation_io, failure):
    error = (
        OSError(errno.ENOMEM, "injected creation fdopen failure") if failure == "oserror" else _HandoverError("stopped")
    )

    def refuse(fd, *_args, **_kwargs):
        assert fd == creation_io[0][0]
        raise error

    monkeypatch.setattr(os, "fdopen", refuse)
    syncs = _observe_syncs(monkeypatch, tmp_path)
    expected = StoreError if failure == "oserror" else _HandoverError
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(expected) as caught:
            fd_tree.create_at(tfd, MARKER, "7\n")
        assert caught.value.__cause__ is error if failure == "oserror" else caught.value is error
        _closed(creation_io)
        assert syncs == []
    finally:
        os.close(tfd)

    assert (tmp_path / MARKER).read_bytes() == b""
    assert fd_tree.ident((tmp_path / MARKER).stat()) == creation_io[0][1]
    assert sorted(p.name for p in tmp_path.iterdir()) == [MARKER]


SPECIAL_ENTRY_PROBE = """
import os
import stat
import sys
from pathlib import Path
from owlbear_delivery_next.state_store import fd_tree, format_marker
from owlbear_delivery_next.state_store.database import MARKER, StoreError

target, kind, when = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
marker = target / MARKER
outside = target / "outside"
outside.write_text("owner outside bytes\\n")
owner = []
real_read = fd_tree.read_at

def create():
    if kind == "symlink":
        marker.symlink_to(outside)
    elif kind == "dangling":
        marker.symlink_to(target / "missing")
    elif kind == "fifo":
        os.mkfifo(marker)
    else:
        marker.mkdir()
    owner.extend(fd_tree.ident(marker.lstat()))

def read(dfd, name):
    text = real_read(dfd, name)
    if name == MARKER and text is None and not owner:
        create()
    return text

if when == "existing":
    create()
fd_tree.read_at = read
tfd = os.open(target, fd_tree.DIR_FLAGS)
try:
    try:
        format_marker.ensure_home(tfd)
    except StoreError:
        pass
    else:
        raise AssertionError("a special entry was admitted")
finally:
    os.close(tfd)
assert owner == fd_tree.ident(marker.lstat())
assert outside.read_text() == "owner outside bytes\\n"
assert sorted(p.name for p in target.iterdir()) == sorted([MARKER, "outside"])
if kind in ("symlink", "dangling"):
    assert marker.is_symlink()
    assert marker.readlink() == (outside if kind == "symlink" else target / "missing")
elif kind == "fifo":
    assert stat.S_ISFIFO(marker.lstat().st_mode)
else:
    assert marker.is_dir()
print("refused and preserved")
"""


@pytest.mark.parametrize("kind", ["symlink", "dangling", "fifo", "directory"])
@pytest.mark.parametrize("when", ["existing", "collision"])
def test_a_special_marker_is_refused_without_following_replacing_or_blocking(tmp_path, kind, when):
    result = subprocess.run(  # noqa: S603 - a bounded child probes potentially blocking filesystem operations
        [sys.executable, "-c", SPECIAL_ENTRY_PROBE, str(tmp_path), kind, when],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "refused and preserved"


@pytest.mark.parametrize("where", ["marker", "directory"])
@pytest.mark.parametrize("when", ["missing", "existing", "collision"])
def test_a_sync_error_never_cleans_up_an_owner_replacement(tmp_path, monkeypatch, where, when):
    if when == "existing":
        (tmp_path / MARKER).write_text("7\n")
    elif when == "collision":
        _owner_after_absence(monkeypatch, tmp_path, b"7\n")
    real_sync = os.fsync
    owner: list[int] = []

    def sync(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "marker"
        if kind == where and not owner:
            replacement = tmp_path / "owner"
            replacement.write_bytes(b"8\n")
            replacement.replace(tmp_path / MARKER)
            owner.extend(fd_tree.ident((tmp_path / MARKER).stat()))
            raise OSError(errno.EIO, "injected marker durability failure")
        return real_sync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(StoreError, match=r"not finished|could not be made durable"):
            format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)

    assert owner
    assert (tmp_path / MARKER).read_bytes() == b"8\n"
    assert fd_tree.ident((tmp_path / MARKER).stat()) == owner
    assert sorted(p.name for p in tmp_path.iterdir()) == [MARKER]


@pytest.mark.parametrize("change", ["replace", "edit", "remove"])
def test_a_marker_changed_during_its_sync_is_not_admitted(tmp_path, monkeypatch, change):
    marker = tmp_path / MARKER
    marker.write_bytes(b"7\n")
    old = fd_tree.ident(marker.stat())
    real_sync = os.fsync
    changed = []

    def sync(fd):
        real_sync(fd)
        if fd_tree.ident(os.fstat(fd)) == old and not changed:
            changed.append(change)
            if change == "replace":
                replacement = tmp_path / "owner"
                replacement.write_bytes(b"7\n")
                replacement.replace(marker)
            elif change == "edit":
                marker.write_bytes(b"6\n")
            else:
                marker.unlink()

    monkeypatch.setattr(os, "fsync", sync)
    tfd = os.open(tmp_path, fd_tree.DIR_FLAGS)
    try:
        with pytest.raises(StoreError, match="changed while it was made durable"):
            format_marker.ensure_home(tfd)
    finally:
        os.close(tfd)
    assert changed == [change]
    if change != "remove":
        assert marker.read_bytes() == (b"6\n" if change == "edit" else b"7\n")
    else:
        assert not marker.exists()
