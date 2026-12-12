"""An external Git rebase probe reports failure rather than idle state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from owlbear_delivery_next.local_system import data_repo
from owlbear_delivery_next.local_system.data_repo import DataRepo, DataRepoError


@pytest.mark.parametrize(("code", "out", "error"), [(128, "", "fatal: not a git repository"), (0, "\n", "")])
def test_external_rebase_probe_failure_is_never_idle_git(tmp_path: Path, monkeypatch, code, out, error) -> None:
    def probe(_cwd: Path, *args: str, **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, code, out, error)

    monkeypatch.setattr(data_repo, "_git", probe)
    with pytest.raises(DataRepoError, match="cannot tell whether a rebase is in progress"):
        DataRepo(tmp_path).rebasing()
