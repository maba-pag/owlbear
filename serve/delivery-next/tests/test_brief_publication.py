"""Cross-process identity allocation for shaping."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

from owlbear_delivery_next.change_flow import brief_tools, worktree
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.state_store import briefs, identities, machine_settings
from owlbear_delivery_next.state_store.store import Store

if TYPE_CHECKING:
    from pathlib import Path

    from owlbear_delivery_next.settings.config import GlobalLayer, MachineValues

_CHILD = """
import json
import sys
import traceback
from pathlib import Path
from owlbear_delivery_next.change_flow import brief_tools
from owlbear_delivery_next.state_store import briefs
from owlbear_delivery_next.state_store.store import Store
from owlbear_delivery_next.settings import config
from owlbear_delivery_next.state_store import machine_settings
repo, title = Path(sys.argv[1]), sys.argv[2]
config.BASE = config.GlobalLayer.model_validate_json(sys.argv[3])  # the parent's test layers: a start needs them
machine_settings.BASE = config.MachineValues.model_validate_json(sys.argv[4])
try:
    store = Store.open(repo)
    print("ready", flush=True)
    sys.stdin.readline()
    draft = brief_tools.BriefDraft(
        title=title, outcome="The page finds people by name.", criteria=["Searching Ada lists Ada"],
        scope=["web"], ui=False, visual=[], steps=[],
    )
    code, body = briefs.save_brief(store, draft.model_dump())
    print(json.dumps([code, body]), flush=True)
except Exception:
    traceback.print_exc()
    sys.exit(1)
"""


def git(cwd: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@t"]
    return subprocess.run(  # noqa: S603 - fixed Git executable and synthetic arguments
        [worktree.GIT, *who, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    (work / "web").mkdir(parents=True)
    (work / "web" / "app.ts").write_text("const x = 1;\n")
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "add", "-A")
    git(work, "commit", "-qm", "base")
    return work


def brief(title: str) -> dict[str, Any]:
    return brief_tools.BriefDraft(
        title=title, outcome="The page finds people by name.", criteria=["Searching Ada lists Ada"], scope=["web"],
        ui=False, visual=[], steps=[],
    ).model_dump()  # fmt: skip


def carried() -> tuple[GlobalLayer, MachineValues]:
    assert config.BASE is not None
    assert machine_settings.BASE is not None
    return config.BASE, machine_settings.BASE


def _spawn(repo: Path, title: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - this interpreter runs the fixed synthetic child script
        [sys.executable, "-c", _CHILD, str(repo), title, *(b.model_dump_json() for b in carried())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _together(*children: subprocess.Popen[str]) -> list[Any]:
    try:
        for child in children:
            assert child.stdout is not None
            ready = child.stdout.readline()
            assert ready.strip() == "ready", child.communicate()[1]
        for child in children:
            assert child.stdin is not None
            child.stdin.write("go\n")
            child.stdin.flush()
        answers = []
        for child in children:
            out, err = child.communicate(timeout=20)
            assert child.returncode == 0, err
            answers.append(json.loads(out))
        return answers
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_same_title_creates_in_two_processes_keep_both_under_distinct_handles(repo):
    store = Store.open(repo)
    store.issued()
    answers = _together(_spawn(repo, "Same title"), _spawn(repo, "Same title"))
    assert sorted(code for code, _ in answers) == [200, 200]
    assert sorted(body["slug"] for _, body in answers) == ["same-title", "same-title-2"]
    assert sorted(body["change"] for _, body in answers) == ["c1", "c2"]
    assert all(store.read(body["slug"]).handle == body["change"] for _, body in answers)
    assert store.issued() == 2


def test_a_create_that_fails_before_it_publishes_keeps_no_number(repo):
    store = Store.open(repo)

    def refuse(_number: int, _taken: list[str]) -> Any:
        msg = "drafting failed"
        raise ValueError(msg)

    with pytest.raises(ValueError, match="drafting failed"):
        identities.publish_new(store, refuse)
    assert (store.issued(), store.slugs()) == (0, [])
    assert briefs.save_brief(store, brief("First"))[1]["change"] == "c1"
