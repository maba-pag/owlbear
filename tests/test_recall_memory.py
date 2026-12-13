"""Scope filtering, exact identity-bearing recall and revision refresh."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from owlbear_memory import MemoryEngine, MemoryEntry, MemoryState, storage

from owlbear_memory_mcp.server import AppContext
from owlbear_memory_mcp.tools import recall_memory

pytestmark = pytest.mark.usefixtures("todays_memory_values")
_TS = "2026-05-04T10:00:00Z"


def _uuid(n: int) -> str:
    return f"550e8400-e29b-41d4-a716-4466554{n:05d}"


def _make_entry(**overrides: object) -> MemoryEntry:
    return MemoryEntry(
        **{
            "id": _uuid(1),
            "title": "Test entry",
            "categories": ["domain-knowledge"],
            "confidence": 0.85,
            "state": "curated",
            "content": "Entry body text.",
            "scope_agents": ["builder"],
            "source_agent": "builder",
            "created_at": _TS,
            "updated_at": _TS,
            "approved_at": None,
            **overrides,
        }
    )


def _make_ctx(engine: MemoryEngine, directory: Path) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=AppContext(engine=engine, memory_dir=directory))
    )


def _seed_entry(directory: Path, entry: MemoryEntry) -> MemoryEntry:
    storage.write_entry(directory / f"{entry.id}.md", entry, memory_dir=directory)
    return entry


def _lines(reply: str) -> list[dict[str, str]]:
    return [json.loads(line) for line in reply.splitlines() if line.startswith("{")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "scope", "caller", "visible"),
    [
        ("curated", ["builder"], "builder", True),
        ("curated", ["reviewer"], "builder", False),
        ("curated", ["builder", "reviewer"], "builder", True),
        ("curated", ["*"], "builder", True),
        ("curated", ["*"], "doc-writer", True),
        ("approved", ["*"], "architect", True),
        ("curated", [], "builder", False),
        ("approved", [], "builder", False),
    ],
)
async def test_recall_scope_matrix(tmp_path: Path, state: str, scope: list[str], caller: str, *, visible: bool) -> None:
    entry = _seed_entry(tmp_path, _make_entry(state=state, scope_agents=scope))
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)
    result = await recall_memory(ctx, agent=caller)
    assert _lines(result) == ([{"id": entry.id[:8], "title": entry.title}] if visible else [])


@pytest.mark.asyncio
async def test_mix_unscoped_and_scoped_only_scoped_returned(tmp_path: Path) -> None:
    _seed_entry(tmp_path, _make_entry(id=_uuid(1), title="Unscoped entry", scope_agents=[]))
    scoped = _seed_entry(tmp_path, _make_entry(id=_uuid(2), title="Scoped entry"))
    result = await recall_memory(_make_ctx(MemoryEngine(tmp_path), tmp_path), agent="builder")
    assert _lines(result) == [{"id": scoped.id[:8], "title": "Scoped entry"}]
    assert "Entry body text." not in result


@pytest.mark.asyncio
async def test_wildcard_agent_receives_guidance(tmp_path: Path) -> None:
    result = await recall_memory(_make_ctx(MemoryEngine(tmp_path), tmp_path), agent="*")
    assert result == (
        "This recall_memory caller is not recognized from stored memory data. Known agents: none discovered. "
        "It receives only memories scoped to all agents (*); recognition is relevance scoping, "
        "not write authorization."
    )


@pytest.mark.asyncio
async def test_revision_refreshes_after_edit_from_second_engine(tmp_path: Path) -> None:
    entry = _seed_entry(tmp_path, _make_entry(id=_uuid(99), title="Cross-engine revision", content="Original body."))
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)
    initial = await recall_memory(ctx, agent="builder", ids=[entry.id])
    assert f"Entry ID: `{entry.id}`\nRevision: `{entry.revision}`" in initial
    edited = MemoryEngine(tmp_path).edit(entry.id, {"content": "Updated body."}, expected_updated_at=entry.updated_at)
    assert edited.revision != entry.revision
    result = await recall_memory(ctx, agent="builder", ids=[entry.id])
    assert f"Entry ID: `{entry.id}`\nRevision: `{edited.revision}`" in result
    assert f"Revision: `{entry.revision}`" not in result
    assert "Updated body." in result


@pytest.mark.asyncio
async def test_two_entries_keep_ids_paired_and_use_double_newline_separator(tmp_path: Path) -> None:
    e1 = _seed_entry(
        tmp_path,
        _make_entry(
            id=_uuid(1),
            title="Alpha Entry",
            content="Alpha content.",
            confidence=0.92,
            scope_agents=["recall-scope-tester"],
            source_agent="builder",
            created_at="2026-01-15T08:30:00Z",
            updated_at="2026-02-20T14:15:00Z",
        ),
    )
    e2 = _seed_entry(
        tmp_path,
        _make_entry(id=_uuid(2), title="Beta Entry", content="Beta content.", scope_agents=["recall-scope-tester"]),
    )
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)
    listed = await recall_memory(ctx, agent="recall-scope-tester")
    assert _lines(listed) == [{"id": entry.id, "title": entry.title} for entry in (e1, e2)]
    result = await recall_memory(ctx, agent="recall-scope-tester", ids=[e2.id, e1.id])
    assert result == (
        f"## Alpha Entry\nEntry ID: `{e1.id}`\nRevision: `{e1.revision}`\nAlpha content.\n\n"
        f"## Beta Entry\nEntry ID: `{e2.id}`\nRevision: `{e2.revision}`\nBeta content."
    )


@pytest.mark.asyncio
async def test_contested_entry_without_task_still_includes_state_marker(tmp_path: Path) -> None:
    entry = _seed_entry(tmp_path, _make_entry(title="Unreferenced challenge", state=MemoryState.CONTESTED))
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)
    listed = await recall_memory(ctx, agent="builder")
    assert _lines(listed) == [{"id": entry.id[:8], "title": entry.title, "state": "contested"}]
    result = await recall_memory(ctx, agent="builder", ids=[entry.id])
    assert result == (
        f"## Unreferenced challenge\nEntry ID: `{entry.id}`\nRevision: `{entry.revision}`\n"
        "State: contested\nEntry body text."
    )


@pytest.mark.asyncio
async def test_mixed_recall_marks_only_contested_entries(tmp_path: Path) -> None:
    approved = _seed_entry(
        tmp_path,
        _make_entry(
            id=_uuid(1), title="Approved guidance", content="Approved body.", state="approved", confidence=0.95
        ),
    )
    contested = _seed_entry(
        tmp_path,
        _make_entry(
            id=_uuid(2), title="Contested guidance", content="Contested body.", state="approved", confidence=0.85
        ),
    )
    curated = _seed_entry(
        tmp_path, _make_entry(id=_uuid(3), title="Curated guidance", content="Curated body.", confidence=0.8)
    )
    engine = MemoryEngine(tmp_path)
    contested = engine.record_factually_wrong(
        contested.id, "task-mixed-243", expected_revision=contested.revision
    ).entry
    ctx = _make_ctx(engine, tmp_path)
    listed = await recall_memory(ctx, agent="builder")
    assert _lines(listed) == [
        {"id": approved.id, "title": approved.title},
        {"id": contested.id, "title": contested.title, "state": "contested"},
        {"id": curated.id, "title": curated.title},
    ]
    result = await recall_memory(ctx, agent="builder", ids=[approved.id, contested.id, curated.id])
    assert result == "\n\n".join(
        (
            f"## Approved guidance\nEntry ID: `{approved.id}`\nRevision: `{approved.revision}`\nApproved body.",
            (
                f"## Contested guidance\nEntry ID: `{contested.id}`\nRevision: `{contested.revision}`\n"
                "State: contested\nChallenge task: `task-mixed-243`\nContested body."
            ),
            f"## Curated guidance\nEntry ID: `{curated.id}`\nRevision: `{curated.revision}`\nCurated body.",
        )
    )


@pytest.mark.asyncio
async def test_limit_caps_number_of_entries_returned(tmp_path: Path) -> None:
    for i in range(1, 6):
        _seed_entry(tmp_path, _make_entry(id=_uuid(i), title=f"Entry {i}"))
    result = await recall_memory(_make_ctx(MemoryEngine(tmp_path), tmp_path), agent="builder", limit=2)
    assert len(_lines(result)) == 2


@pytest.mark.asyncio
async def test_ids_read_only_unambiguous_scoped_lessons_in_list_order(tmp_path: Path) -> None:
    first = _seed_entry(tmp_path, _make_entry(title="First", confidence=0.99))
    _seed_entry(tmp_path, _make_entry(id=_uuid(2), title="Ambiguous other"))
    common = _seed_entry(tmp_path, _make_entry(id="abcdef01" + _uuid(3)[8:], title="Common", scope_agents=["*"]))
    other = _seed_entry(tmp_path, _make_entry(id="abcdef02" + _uuid(4)[8:], title="Other", scope_agents=["reviewer"]))
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)

    reply = await recall_memory(
        ctx,
        agent="builder",
        ids=[common.id[:8], first.id, first.id[:8], other.id, "short"],
        categories=["pitfall"],
        limit=0,
    )
    assert [line for line in reply.splitlines() if line.startswith("Entry ID:")] == [
        f"Entry ID: `{first.id}`",
        f"Entry ID: `{common.id}`",
    ]
    assert f"{first.id[:8]!r}: matches more than one lesson on your list." in reply
    assert f"{other.id!r}: matches no lesson on your list." in reply
    assert "'short': use an ID or prefix of at least 8 characters." in reply
    unknown = await recall_memory(ctx, agent="unknown", ids=[first.id, common.id[:8]])
    assert "not recognized" in unknown
    assert f"{first.id!r}: matches no lesson on your list." in unknown
    assert f"Entry ID: `{common.id}`" in unknown


@pytest.mark.asyncio
async def test_list_has_short_ids_and_contested_state_and_filters_before_limiting(tmp_path: Path) -> None:
    high = _seed_entry(tmp_path, _make_entry(title="High", confidence=0.99))
    challenged = _seed_entry(
        tmp_path,
        _make_entry(
            id="abcdef01" + _uuid(2)[8:], title="Challenged", state=MemoryState.CONTESTED, categories=["pitfall"]
        ),
    )
    low = _seed_entry(
        tmp_path, _make_entry(id="abcdef02" + _uuid(3)[8:], title="Low", confidence=0.75, categories=["pitfall"])
    )
    ctx = _make_ctx(MemoryEngine(tmp_path), tmp_path)
    reply = await recall_memory(ctx, agent="builder")
    expected = [
        {"id": high.id[:8], "title": high.title},
        {"id": challenged.id[:8], "title": challenged.title, "state": "contested"},
        {"id": low.id[:8], "title": low.title},
    ]
    assert "at most 5: call `recall_memory` with agent `builder` and their ids." in reply
    assert _lines(reply) == expected
    assert _lines(await recall_memory(ctx, agent="builder", categories=["pitfall"], limit=1)) == [expected[1]]
