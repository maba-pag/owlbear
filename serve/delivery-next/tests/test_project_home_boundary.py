"""Keep the bytes of a failed store metadata write without overwriting the target."""

import errno
import os

import pytest

from owlbear_delivery_next.state_store import fd_tree
from owlbear_delivery_next.state_store.database import StoreError


def test_a_failed_metadata_write_never_deletes_a_foreign_entry_at_its_temporary_name(tmp_path, monkeypatch):
    folder = tmp_path / "folder"
    folder.mkdir()
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    real_rename, swapped = os.rename, []

    def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if not swapped and str(src).startswith(".tmp-"):
            swapped.append(src)
            real_rename(src, "moved-aside", src_dir_fd=src_dir_fd, dst_dir_fd=src_dir_fd)  # ours moves aside
            (folder / src).write_text("foreign\n")  # a foreign entry takes the temporary name
            raise OSError(errno.EIO, "injected rename failure")
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", rename)
    try:
        with pytest.raises(StoreError, match=r"kept"):
            fd_tree.write_at(dfd, "meta.json", "{}\n")
    finally:
        os.close(dfd)
    assert [p.read_text() for p in folder.iterdir() if p.name.startswith(".retired-")] == ["foreign\n"]


def test_a_failed_metadata_write_keeps_its_own_temporary_entry_under_a_retired_name(tmp_path, monkeypatch):
    folder = tmp_path / "folder"
    folder.mkdir()
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    real_rename, failed = os.rename, []

    def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if not failed and str(src).startswith(".tmp-"):
            failed.append(src)
            raise OSError(errno.EIO, "injected rename failure")
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", rename)
    try:
        with pytest.raises(StoreError, match=r"kept"):
            fd_tree.write_at(dfd, "meta.json", "{}\n")
    finally:
        os.close(dfd)
    kept = list(folder.iterdir())
    assert [p.name.startswith(fd_tree.QUARANTINE) for p in kept] == [True]
    assert [p.read_text() for p in kept] == ["{}\n"]
