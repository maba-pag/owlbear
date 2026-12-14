"""The memory package's pre-flight selection: recall's eligibility, a deterministic ranking and a hard budget."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from owlbear_memory import MemoryEntry, MemoryState, selection, storage

if TYPE_CHECKING:
    from pathlib import Path

BOOST = 0.1


def entry(n: int, **fields: object) -> MemoryEntry:
    data: dict[str, object] = {
        "id": f"550e8400-e29b-41d4-a716-4466554{n:05d}",
        "title": f"Lesson {n}",
        "content": f"Body {n}.",
        "categories": ["pitfall"],
        "confidence": 0.8,
        "state": MemoryState.APPROVED,
        "score": 0.8,
        "scope_agents": ["builder"],
        "source_agent": "planner",
        "created_at": "2026-10-01T10:00:00Z",
        "updated_at": "2026-10-01T10:00:00Z",
    }
    return MemoryEntry.model_validate(data | fields)


def ids(found: list[selection.Candidate] | tuple[selection.Candidate, ...]) -> list[int]:
    return [int(c.entry.id[-5:]) for c in found]


def test_eligibility_is_recalls_states_and_relevance_scope_never_authorship() -> None:
    states = {s: entry(1, state=s) for s in MemoryState}
    assert {s for s, e in states.items() if selection.eligible(e, "builder")} == {"approved", "curated", "contested"}
    assert not selection.eligible(entry(1, scope_agents=["reviewer"], source_agent="builder"), "builder")
    assert selection.eligible(entry(1, scope_agents=["*"]), "builder")
    assert not selection.eligible(entry(1, scope_agents=[]), "builder")
    assert selection.eligible(entry(1, scope_agents=["*"]), None)
    assert not selection.eligible(entry(1, scope_agents=["builder"]), None)  # an unrecognised caller
    assert not selection.eligible(entry(1, scope_agents=["builder"]), "*")


def test_global_memory_adds_only_the_ids_the_project_does_not_hold() -> None:
    project, shared = [entry(1, title="mine")], [entry(1, title="theirs"), entry(2)]
    found = selection.readable(project, shared)
    assert [(e.title, where) for e, where in found] == [("mine", "project"), ("Lesson 2", "global")]


def test_the_ranking_is_specificity_then_score_then_creation_date_then_id() -> None:
    late = "2026-10-05T10:00:00+02:00"
    found = [
        (entry(1, scope_agents=["*"], confidence=1.0), "project"),  # every agent's: after all of the role's own
        (entry(2, confidence=0.7), "global"),  # the role's own in Global memory: after the project's
        (entry(3, confidence=0.8, updated_at="2026-10-06T10:00:00Z"), "project"),
        (entry(4, confidence=0.9), "project"),  # higher score first
        (entry(5, confidence=0.8, created_at=late, updated_at=late), "project"),  # the newest lesson first
        (entry(6, scope_agents=["*", "builder"]), "project"),  # names the role: specific
        (entry(7, scope_agents=["*"]), "global"),
    ]
    expected = [4, 5, 3, 6, 2, 1, 7]
    assert ids(selection.ranked(found, "builder", outstanding_boost=BOOST)) == expected
    assert ids(selection.ranked(list(reversed(found)), "builder", outstanding_boost=BOOST)) == expected


def test_the_ranking_uses_weighted_votes_and_ignores_the_stored_score() -> None:
    found = [
        (entry(1, didnt_use_count=5, score=9.0), "project"),
        (entry(2, score=5.0), "project"),
        (entry(3, outstanding_count=2, score=0.0), "project"),
        (entry(4, unremarkable_count=5, score=0.0), "project"),
    ]
    assert ids(selection.ranked(found, "builder", outstanding_boost=BOOST)) == [3, 4, 2, 1]
    assert ids(selection.ranked(found, "builder", outstanding_boost=0.0)) == [1, 2, 3, 4]


def test_whole_lines_skip_what_does_not_fit_and_leave_nothing_unaccounted_for() -> None:
    sizes = {1: 50, 2: 900, 3: 30, 4: 30, 5: 30, 6: 30, 7: 30}
    found = [(entry(n, confidence=1.0 - n / 100), "project") for n in sizes]
    ranked = selection.ranked(found, "builder", outstanding_boost=BOOST)
    picked = selection.select(ranked, cost=lambda c: sizes[int(c.entry.id[-5:])], room=200)
    assert ids(picked.chosen) == [1, 3, 4, 5, 6, 7]
    assert ids(picked.omitted) == [2]
    assert sorted(ids([*picked.chosen, *picked.omitted])) == sorted(ids(ranked))
    assert selection.select([], cost=len, room=200) == selection.Selection((), ())


def test_a_memory_folder_is_read_as_recall_reads_it_and_a_missing_one_holds_nothing(tmp_path: Path) -> None:
    absent = selection.stored(tmp_path / "absent")
    assert (absent.entries, absent.complete) == ([], True)
    assert not (tmp_path / "absent").exists()  # reading never creates the folder
    e = entry(1)
    storage.write_entry(tmp_path / f"{e.id}.md", e, memory_dir=tmp_path)
    read = selection.stored(tmp_path)
    assert ([x.id for x in read.entries], read.complete) == ([e.id], True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files whatever their mode")
def test_entry_files_the_reader_skips_make_the_read_incomplete(tmp_path: Path) -> None:
    e = entry(1)
    storage.write_entry(tmp_path / f"{e.id}.md", e, memory_dir=tmp_path)
    (tmp_path / "broken.md").write_text("not a memory")
    hidden = entry(2)
    storage.write_entry(tmp_path / f"{hidden.id}.md", hidden, memory_dir=tmp_path)
    (tmp_path / f"{hidden.id}.md").chmod(0)
    try:
        read = selection.stored(tmp_path)
    finally:
        (tmp_path / f"{hidden.id}.md").chmod(0o600)
    assert ([x.id for x in read.entries], read.unreadable, read.complete) == ([e.id], 2, False)


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists folders whatever their mode")
def test_a_folder_that_exists_but_cannot_be_listed_or_is_a_file_is_an_error_never_empty(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            selection.stored(locked)
    finally:
        locked.chmod(0o700)
    (tmp_path / "file").write_text("")
    with pytest.raises(NotADirectoryError):
        selection.stored(tmp_path / "file")
