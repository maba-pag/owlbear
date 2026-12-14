"""Recall resolves current Global overrides over the recommended values at each request."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from owlbear_memory import MemoryEngine, MemoryEntry, MemoryState, storage

from owlbear_memory_mcp import tools

_TS = "2026-10-01T10:00:00+00:00"
_VALUES = {
    "outstanding_boost": 0.1,
    "preflight_cap": 5,
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "shop" / "memory").mkdir(parents=True)
    return data


@pytest.fixture
def git_repository(root: Path) -> None:
    git_executable = shutil.which("git")
    if git_executable is None:
        message = "git executable is unavailable"
        raise FileNotFoundError(message)
    subprocess.run(  # noqa: S603 - Fixture Git init argv with literal operands; no shell.
        [git_executable, "init", "-q"], cwd=root, check=True, capture_output=True
    )


@pytest.fixture
def store(root: Path) -> Path:
    return root / "shop" / "memory"


@pytest.fixture
def ctx(root: Path, memory_context: Callable[..., SimpleNamespace]) -> SimpleNamespace:
    return memory_context(root / "shop" / "memory", global_dir=root / "memory")


def hold(root: Path, **values: object) -> None:
    (root / "config.json").write_text(json.dumps({"format": 21, "memory": values}), encoding="utf-8")


def seed(folder: Path, n: int, title: str, **fields: object) -> MemoryEntry:
    state = fields.get("state", "approved")
    entry = MemoryEntry(
        **{
            "id": f"550e8400-e29b-41d4-a716-4466554{n:05d}",
            "title": title,
            "content": f"{title}: what to know.",
            "categories": ["process"],
            "confidence": 0.8,
            "state": state,
            "score": 0.8,
            "scope_agents": ["builder"],
            "source_agent": "builder",
            "created_at": _TS,
            "updated_at": _TS,
            "approved_at": _TS if state == "approved" else None,
        }
        | fields
    )
    storage.write_entry(folder / f"{entry.id}.md", entry, memory_dir=folder)
    return entry


def titles(recalled: str) -> list[str]:
    return [json.loads(line)["title"] for line in recalled.splitlines() if line.startswith("{")]


def snapshot(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.glob("*.md"))}


@pytest.mark.asyncio
async def test_recall_uses_recommendations_until_global_sets_an_override(
    root: Path,
    store: Path,
    ctx: SimpleNamespace,
) -> None:
    seed(store, 1, "one")

    reply = await tools.recall_memory(ctx, agent="builder", limit=5)
    assert titles(reply) == ["one"]
    assert "at most 5:" in reply
    assert not (root / "config.json").exists()

    hold(root, preflight_cap=2)
    reply = await tools.recall_memory(ctx, agent="builder", limit=5)
    assert titles(reply) == ["one"]
    assert "at most 2:" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["<<<<<<< ours\n{}\n=======\n{}\n>>>>>>> theirs", ""], ids=["conflict", "empty"])
async def test_settings_that_cannot_be_read_are_refused_with_the_file_and_the_reason(
    root: Path,
    store: Path,
    text: str,
    ctx: SimpleNamespace,
) -> None:
    seed(store, 1, "one")
    (root / "config.json").write_text(text)

    with pytest.raises(ToolError, match="can't be read") as refused:
        await tools.recall_memory(ctx, agent="builder", limit=5)
    assert str(root / "config.json") in str(refused.value)
    assert "unset" not in str(refused.value)  # a broken file is not an unset value


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["1e309", "Infinity", "NaN", "-1"])
async def test_a_boost_that_is_not_a_finite_nonnegative_amount_is_refused(
    root: Path,
    store: Path,
    raw: str,
    ctx: SimpleNamespace,
) -> None:
    """The settings page refuses these; a hand-edited file must not turn the scores into NaN or inf."""
    seed(store, 1, "one")
    held = {k: v for k, v in _VALUES.items() if k != "outstanding_boost"}
    (root / "config.json").write_text(
        '{"format": 21, "memory": ' + json.dumps(held)[:-1] + f', "outstanding_boost": {raw}}}}}'
    )

    with pytest.raises(ToolError, match="outstanding_boost"):
        await tools.recall_memory(ctx, agent="builder", limit=5)


def name_shared_repository(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """The host's view of the shared repository, as a chat's memory server gets it."""
    monkeypatch.setenv("OWLBEAR_DATA", str(path.resolve()))


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_repository")
async def test_a_server_keeping_its_own_store_reads_the_machines_shared_repository_settings(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_context: Callable[..., SimpleNamespace],
) -> None:
    """An unclaimed workspace has no folder in the shared repository but reads its Global overrides."""
    local = tmp_path / "local"
    entry = seed(local, 1, "one")
    ctx = memory_context(local)
    name_shared_repository(monkeypatch, root)

    assert "at most 5:" in await tools.recall_memory(ctx, agent="builder", limit=5)
    hold(root, preflight_cap=2)
    reply = await tools.recall_memory(ctx, agent="builder", limit=5)
    assert "at most 2:" in reply
    assert [json.loads(line) for line in reply.splitlines() if line.startswith("{")] == [
        {"id": entry.id[:8], "title": "one"}
    ]

    name_shared_repository(monkeypatch, tmp_path / "no-repository")
    with pytest.raises(ToolError, match="no git repository"):  # a named place that is no repository says so
        await tools.recall_memory(ctx, agent="builder", limit=5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_repository")
async def test_a_wrong_report_needs_no_memory_settings(
    store: Path,
    ctx: SimpleNamespace,
) -> None:
    entry = seed(store, 1, "one")
    wrong = [{"entry_id": entry.id, "revision": entry.revision, "bucket": "factually_wrong"}]
    result = await tools.assess_memories(ctx, assessments=wrong, task_id="task-b")
    assert result["results"][0]["success"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_repository")
async def test_a_changed_setting_applies_to_the_next_request_of_the_same_server(
    root: Path,
    store: Path,
    ctx: SimpleNamespace,
) -> None:
    for n in (1, 2, 3):
        seed(store, n, f"entry {n}")

    hold(root, **_VALUES | {"preflight_cap": 1})
    assert "at most 1:" in await tools.recall_memory(ctx, agent="builder")
    first = MemoryEngine(store).get_entry(seed(store, 6, "to rate", didnt_use_count=5).id)
    await tools.assess_memories(
        ctx,
        assessments=[{"entry_id": first.id, "revision": first.revision, "bucket": "didnt_use"}],
        task_id="task-a",
    )
    assert MemoryEngine(store).get_entry(first.id).state == MemoryState.APPROVED

    hold(root, **_VALUES | {"preflight_cap": 3})
    assert "at most 3:" in await tools.recall_memory(ctx, agent="builder")
    second = MemoryEngine(store).get_entry(seed(store, 7, "to rate again", didnt_use_count=5).id)
    await tools.assess_memories(
        ctx,
        assessments=[{"entry_id": second.id, "revision": second.revision, "bucket": "didnt_use"}],
        task_id="task-a",
    )
    assert MemoryEngine(store).get_entry(second.id).state == MemoryState.APPROVED


def competing(folder: Path) -> None:
    """Two candidates whose order changes between boosts of 0.1 and 0.15."""
    seed(folder, 5, "rated", confidence=0.8, score=9.0, outstanding_count=2, unremarkable_count=3)
    seed(folder, 6, "confident", confidence=1.0, score=0.1, outstanding_count=1, didnt_use_count=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boost", "order"),
    [
        (0.1, ["confident", "rated"]),
        (0.15, ["rated", "confident"]),
        (0.3, ["rated", "confident"]),
    ],
)
async def test_recall_ranks_by_the_current_boost_and_never_by_the_stored_score(
    root: Path,
    store: Path,
    boost: float,
    order: list[str],
    ctx: SimpleNamespace,
) -> None:
    competing(store)
    hold(root, **_VALUES | {"outstanding_boost": boost})
    before = snapshot(store)

    assert titles(await tools.recall_memory(ctx, agent="builder")) == order
    assert snapshot(store) == before  # a recall writes nothing


@pytest.mark.asyncio
async def test_explicit_limit_cuts_the_ranked_list(root: Path, store: Path, ctx: SimpleNamespace) -> None:
    competing(store)
    seed(store, 7, "higher", confidence=1.0, outstanding_count=3)
    seed(store, 8, "highest", confidence=1.0, outstanding_count=4)
    hold(root, **_VALUES)
    assert titles(await tools.recall_memory(ctx, agent="builder", limit=3)) == ["highest", "higher", "confident"]
    assert titles(await tools.recall_memory(ctx, agent="builder", limit=4)) == [
        "highest",
        "higher",
        "confident",
        "rated",
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_repository")
async def test_writers_need_no_recall_settings_and_leave_the_stored_score_alone(
    store: Path,
    ctx: SimpleNamespace,
) -> None:
    rated, curated = seed(store, 1, "rated", score=0.3), seed(store, 2, "curated", state="curated", score=0.3)
    await tools.assess_memories(
        ctx,
        assessments=[{"entry_id": rated.id, "revision": rated.revision, "bucket": "outstanding"}],
        task_id="task-a",
    )
    await tools.curate_memory(ctx, entry_id=curated.id, revision=curated.revision, confidence=0.9)

    engine = MemoryEngine(store)
    assert (engine.get_entry(rated.id).outstanding_count, engine.get_entry(rated.id).score) == (1, 0.3)
    assert (engine.get_entry(curated.id).confidence, engine.get_entry(curated.id).score) == (0.9, 0.3)
    assert "score" not in await tools.read_memory(ctx, entry_id=rated.id)
    assert all("score" not in item for item in await tools.list_memories(ctx))
