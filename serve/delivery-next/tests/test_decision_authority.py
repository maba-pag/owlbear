"""Lossless Git blob reads preserve bytes without relaxing ordinary reads."""

from datetime import UTC, datetime

import pytest

from owlbear_decisions import (
    Decision,
    Origin,
    Scope,
    State,
    decision_path,
    new_id,
    write,
)
from owlbear_delivery_next.local_system.data_repo import DataRepo


@pytest.fixture
def authority(shared_repo):
    repo = DataRepo(shared_repo[0])
    repo.claim("owlbear", "github.com/maba-pag/owlbear")
    rule = Decision(
        id=new_id(),
        title="Publish one report",
        statement="This instruction ends when the report is published.",
        scope=Scope.PROJECT,
        project="owlbear",
        origin=Origin.DECIDED,
        actor="owner",
        state=State.IN_FORCE,
        created_at=datetime(2026, 10, 21, tzinfo=UTC),
    )
    write(rule, repo.root / "owlbear")
    path = decision_path(rule, repo.root / "owlbear")
    assert repo.publish(path, "seed authority") == ""
    return repo, rule, path


def test_lossless_git_output_preserves_exact_bytes(authority):
    repo, _rule, _path = authority
    raw = b"first\rsecond\r\nthird\nnul\0\xff"
    (repo.root / "raw.bin").write_bytes(raw)
    blob = repo.git("hash-object", "-w", "raw.bin").stdout.strip()
    with pytest.raises(UnicodeDecodeError):
        repo.git("cat-file", "blob", blob)
    said = repo.git("cat-file", "blob", blob, lossless=True)
    assert said.returncode == 0
    assert said.stdout.encode("utf-8", "surrogateescape") == raw
