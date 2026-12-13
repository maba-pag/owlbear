"""Rating and revision behavior, deterministic recall and exceptional states."""

from __future__ import annotations

import json
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from owlbear_memory import MemoryEngine, MemoryEntry, MemoryState, entry_score, storage
from owlbear_memory.engine import compute_score
from owlbear_memory.errors import ConcurrencyError
from owlbear_memory.models import ChallengeRecord

from owlbear_memory_mcp.server import AppContext
from owlbear_memory_mcp.tools import assess_memories, recall_memory

pytestmark = pytest.mark.usefixtures("todays_memory_values")

_BOOST = 0.1

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_TS = "2026-01-01T00:00:00+00:00"
_TS_APPROVED = "2026-01-01T00:00:00+00:00"
_AGENT = "integration-test-agent"
_TASK_A = "task-alpha"
_TASK_B = "task-beta"
_ASSESSMENT_TASK_IDS = count()

# Fixed UUIDs for score / counter / sort tests (200-series)
_ID_SCORE_A = "550e8400-e29b-41d4-a716-446655482001"
_ID_SCORE_B = "550e8400-e29b-41d4-a716-446655482002"

# Fixed UUIDs for AC2 state-transition tests (300-series)
_ID_TRANS_A = "550e8400-e29b-41d4-a716-446655483001"
_ID_TRANS_B = "550e8400-e29b-41d4-a716-446655483002"
_ID_STALE_A = "550e8400-e29b-41d4-a716-446655483003"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_approved_entry(  # noqa: PLR0913, PLR0917
    entry_id: str,
    title: str,
    confidence: float = 0.8,
    outstanding_count: int = 0,
    unremarkable_count: int = 0,
    didnt_use_count: int = 0,
    scope_agents: list[str] | None = None,
    state: MemoryState = MemoryState.APPROVED,
    challenge_task_ids: list[str] | None = None,
) -> MemoryEntry:
    agents = scope_agents if scope_agents is not None else [_AGENT]
    score = compute_score(confidence, outstanding_count, _BOOST)
    approved_at = _TS_APPROVED if state == MemoryState.APPROVED else None
    entry = MemoryEntry(
        id=entry_id,
        title=title,
        content=f"Content for {title}.",
        categories=["domain-knowledge"],
        confidence=confidence,
        state=state,
        scope_agents=agents,
        source_agent="test-agent",
        created_at=_TS,
        updated_at=_TS,
        approved_at=approved_at,
        outstanding_count=outstanding_count,
        unremarkable_count=unremarkable_count,
        didnt_use_count=didnt_use_count,
        score=score,
    )
    if challenge_task_ids:
        entry.challenges = [
            ChallengeRecord(task_id=task_id, revision=entry.revision, recorded_at=_TS) for task_id in challenge_task_ids
        ]
    return entry


def _write_entry(directory: Path, entry: MemoryEntry) -> None:
    path = directory / f"{entry.id}.md"
    storage.write_entry(path, entry, memory_dir=directory)


def _make_ctx(engine: MemoryEngine, directory: Path) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=AppContext(engine=engine, memory_dir=directory))
    )


def _recall_titles(result: str) -> list[str]:
    return [json.loads(line)["title"] for line in result.splitlines() if line.startswith("{")]


def _record_assessment(engine: MemoryEngine, entry_id: str, bucket: str) -> MemoryEntry:
    entry = engine.get_entry(entry_id)
    result = engine.record_assessment(
        entry_id,
        bucket,
        task_id=f"voting-assessment-{next(_ASSESSMENT_TASK_IDS)}",
        expected_revision=entry.revision,
    )
    return result.entry


def _record_factually_wrong(engine: MemoryEngine, entry_id: str, task_id: str) -> MemoryEntry:
    entry = engine.get_entry(entry_id)
    result = engine.record_factually_wrong(entry_id, task_id=task_id, expected_revision=entry.revision)
    return result.entry


# ---------------------------------------------------------------------------
# TestMemoryVotingLifecycle — AC1
# ---------------------------------------------------------------------------


class TestMemoryVotingLifecycle:
    """Ratings persist and change the order of the next lesson list."""

    @pytest.mark.asyncio
    async def test_ratings_persist_reorder_replay_and_follow_content_revision(self, tmp_path: Path) -> None:
        # Rated lesson has the larger ID and lower confidence: neither ID nor legacy score can rank it first.
        rated = _make_approved_entry(_ID_SCORE_B, "Rated lesson", confidence=0.7)
        competitor = _make_approved_entry(_ID_SCORE_A, "Competitor", confidence=0.8)
        for entry in (rated, competitor):
            _write_entry(tmp_path, entry)
        engine = MemoryEngine(tmp_path)
        ctx = _make_ctx(engine, tmp_path)
        assert _recall_titles(await recall_memory(ctx, agent=_AGENT)) == ["Competitor", "Rated lesson"]
        path = tmp_path / f"{rated.id}.md"
        for index, bucket in enumerate(("outstanding", "outstanding", "unremarkable", "didnt_use")):
            result = await assess_memories(
                ctx,
                assessments=[{"entry_id": rated.id, "revision": rated.revision, "bucket": bucket}],
                task_id=f"rating-{index}",
            )
            assert result == {
                "results": [
                    {"entry_id": rated.id, "success": True, "already_applied": False, "recorded_bucket": bucket}
                ]
            }
        persisted = MemoryEngine(tmp_path).get_entry(rated.id)
        assert (persisted.outstanding_count, persisted.unremarkable_count, persisted.didnt_use_count) == (2, 1, 1)
        assert entry_score(persisted, _BOOST) == pytest.approx(0.7 + 2 * 0.1)
        assert persisted.score == rated.score == 0.7
        assert persisted.updated_at != rated.updated_at
        assert persisted.revision == rated.revision
        assert len(persisted.assessment_receipts) == 4
        assert _recall_titles(await recall_memory(ctx, agent=_AGENT)) == ["Rated lesson", "Competitor"]

        before = path.read_bytes()
        item = {"entry_id": rated.id, "revision": rated.revision, "bucket": "unremarkable"}
        for replay_ctx in (ctx, _make_ctx(MemoryEngine(tmp_path), tmp_path)):
            replay = await assess_memories(replay_ctx, assessments=[item], task_id="rating-0")
            assert replay == {
                "results": [
                    {"entry_id": rated.id, "success": True, "already_applied": True, "recorded_bucket": "outstanding"}
                ]
            }
            assert path.read_bytes() == before

        edited = engine.edit(rated.id, {"content": "Revised lesson."}, expected_revision=rated.revision)
        assert edited.revision != rated.revision
        assert edited.assessment_receipts == []
        assert MemoryEngine(tmp_path).get_entry(rated.id).assessment_receipts == []
        before = path.read_bytes()
        with pytest.raises(ConcurrencyError):
            engine.record_assessment(rated.id, "outstanding", task_id="rating-0", expected_revision=rated.revision)
        assert path.read_bytes() == before

    @pytest.mark.asyncio
    async def test_explicit_limit_keeps_the_highest_ranked_ids_across_recall_states(self, tmp_path: Path) -> None:
        """Pin selection and ordering for entries spanning all recall states and scores."""
        specifications = [
            ("550e8400-e29b-41d4-a716-446655486001", "Explore approved", MemoryState.APPROVED, 0.70, 0, 0),
            ("550e8400-e29b-41d4-a716-446655486002", "Explore contested", MemoryState.CONTESTED, 0.70, 0, 0),
            ("550e8400-e29b-41d4-a716-446655486003", "Challenge curated", MemoryState.CURATED, 0.80, 0, 1),
            ("550e8400-e29b-41d4-a716-446655486004", "Challenge contested", MemoryState.CONTESTED, 0.75, 1, 1),
            ("550e8400-e29b-41d4-a716-446655486005", "Regular approved high", MemoryState.APPROVED, 0.95, 3, 0),
            ("550e8400-e29b-41d4-a716-446655486006", "Regular curated high", MemoryState.CURATED, 0.90, 3, 0),
            ("550e8400-e29b-41d4-a716-446655486007", "Regular contested mid", MemoryState.CONTESTED, 0.84, 4, 0),
            ("550e8400-e29b-41d4-a716-446655486008", "Regular approved top", MemoryState.APPROVED, 0.80, 5, 0),
        ]
        for entry_id, title, state, confidence, outstanding, didnt_use in specifications:
            entry = _make_approved_entry(
                entry_id,
                title,
                confidence=confidence,
                outstanding_count=outstanding,
                didnt_use_count=didnt_use,
                state=state,
                challenge_task_ids=["task-order"] if state == MemoryState.CONTESTED else None,
            )
            _write_entry(tmp_path, entry)

        engine = MemoryEngine(memory_dir=tmp_path)
        result = await recall_memory(_make_ctx(engine, tmp_path), agent=_AGENT, limit=6)
        actual_ids = [json.loads(line)["id"] for line in result.splitlines() if line.startswith("{")]

        assert actual_ids == [
            "550e8400-e29b-41d4-a716-446655486008",
            "550e8400-e29b-41d4-a716-446655486005",
            "550e8400-e29b-41d4-a716-446655486007",
            "550e8400-e29b-41d4-a716-446655486006",
            "550e8400-e29b-41d4-a716-446655486004",
            "550e8400-e29b-41d4-a716-446655486003",
        ]


# ---------------------------------------------------------------------------
# TestMemoryVotingStateTransitions — AC2
# ---------------------------------------------------------------------------


class TestMemoryVotingStateTransitions:
    """Disputed and previously stale lessons are excluded; contested lessons stay eligible."""

    def test_fifty_one_unused_ratings_leave_the_lesson_approved(self, tmp_path: Path) -> None:
        """Unused ratings still accumulate without changing approval."""
        entry = _make_approved_entry(_ID_STALE_A, "Still approved")
        _write_entry(tmp_path, entry)
        engine = MemoryEngine(memory_dir=tmp_path)

        for _ in range(51):
            _record_assessment(engine, _ID_STALE_A, "didnt_use")

        persisted = MemoryEngine(tmp_path).get_entry(entry.id)
        assert (persisted.state, persisted.didnt_use_count) == (MemoryState.APPROVED, 51)

    @pytest.mark.asyncio
    async def test_full_state_transition_pipeline_recall_inclusion_exclusion(self, tmp_path: Path) -> None:
        """Recall includes a contested lesson and excludes disputed and legacy stale lessons."""
        entry_a = _make_approved_entry(_ID_TRANS_A, "Entry A Contested")
        entry_b = _make_approved_entry(_ID_TRANS_B, "Entry B Disputed")
        entry_c = _make_approved_entry(_ID_STALE_A, "Entry C Stale", state=MemoryState.STALE, didnt_use_count=51)
        for e in (entry_a, entry_b, entry_c):
            _write_entry(tmp_path, e)

        engine = MemoryEngine(memory_dir=tmp_path)

        # Entry A → contested
        _record_factually_wrong(engine, _ID_TRANS_A, _TASK_A)
        # Entry B → contested → disputed
        _record_factually_wrong(engine, _ID_TRANS_B, _TASK_A)
        _record_factually_wrong(engine, _ID_TRANS_B, _TASK_B)

        states = {entry.id: entry.state for entry in MemoryEngine(tmp_path).get_entries()}
        assert states == {
            _ID_TRANS_A: MemoryState.CONTESTED,
            _ID_TRANS_B: MemoryState.DISPUTED,
            _ID_STALE_A: MemoryState.STALE,
        }
        ctx = _make_ctx(engine, tmp_path)
        result = await recall_memory(ctx, agent=_AGENT)
        assert [json.loads(line) for line in result.splitlines() if line.startswith("{")] == [
            {"id": entry_a.id[:8], "title": entry_a.title, "state": "contested"}
        ]
