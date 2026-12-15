"""Tool use across Changes (C-28): measured runs only, never a made-up run."""

from __future__ import annotations

import pytest

from owlbear_delivery_next.state_store import spend_ledger, spend_shares, tool_metrics

USED = {"credits": 1.0, "models": {"m1": {"credits": 1.0, "input": 10, "output": 1}}}


def start(run: str, at: str, **more: object) -> dict:
    return {"id": f"start:{run}", "type": "start", "run": run, "at": at, "session": f"s-{run}", "agent": "builder",
            "model": "m1", "before": {}, "project": "p", "name": "P", "clone": "c", "change": run, "step": "build",
            "job": ""} | more  # fmt: skip


def end(run: str, at: str, tools: dict | None = None, wrong: dict | None = None, **more: object) -> dict:
    line = {"id": f"end:{run}", "type": "end", "run": run, "at": at, "session": f"s-{run}", "usage": USED,
            "ending": "result", "limit": None, "stopped": "", "subagents": 0, "project": "p", "name": "P", "clone": "c",
            "change": run, "step": "build", "job": ""} | more  # fmt: skip
    return line | ({"tools": tools, "wrong": wrong} if tools is not None and wrong is not None else {})


def ran(run: str, at: str, tools: dict, wrong: dict | None = None, **more: object) -> list[dict]:
    place = {k: v for k, v in more.items() if k in {"agent", "model", "project", "clone", "change"}}
    return [start(run, at, **place), end(run, at, tools, wrong or {}, **more)]


def test_only_measured_runs_count_and_sparse_or_repeated_lines_add_none() -> None:
    log_end = {"id": "log:r1", "type": "end", "run": "r1", "at": "2026-10-01T10:05:00+00:00", "session": "s-r1",
               "usage": {"credits": 2.0, "models": {}}, "source": "import:runtime-log"}  # fmt: skip
    event = {"id": "event:e", "type": "event", "at": "2026-10-01T10:30:00+00:00", "session": "s-r1",
             "usage": {"credits": 2.0, "models": {}}, "agent": "builder", "project": "p", "change": "ch",
             "source": "import:activity"}  # fmt: skip
    lines = [
        *ran("r1", "2026-10-01T10:00:00+00:00", {"bash": {"calls": 3}}), log_end, event,
        *ran("empty", "2026-10-01T12:00:00+00:00", {}),  # measured, though nothing was called
        start("open", "2026-10-01T13:00:00+00:00"),  # a run that never ended
        start("old", "2026-09-01T10:00:00+00:00"), end("old", "2026-09-01T10:00:00+00:00"),  # before this release
    ]  # fmt: skip
    found = tool_metrics.by_change(spend_shares.runs(lines))
    assert set(found) == {("c", "r1"), ("c", "empty")}
    assert found[("c", "r1")].tools["bash"].calls == 3
    assert found[("c", "empty")] == tool_metrics.ToolUse()


def test_a_changes_tool_use_includes_stopped_runs_across_project_keys() -> None:
    checkpoint = {"id": "log:k", "type": "end", "run": "k", "at": "2026-10-01T14:00:00+00:00", "session": "s-k",
                  "usage": {"credits": 1.0, "models": {}}, "source": "import:runtime-log"}  # fmt: skip
    later = {"id": "log:k2", "at": "2026-10-01T15:00:00+00:00", "usage": {"credits": 2.0, "models": {}}}
    lines = [
        *ran("r1", "2026-10-01T10:00:00+00:00", {"submit_result": {"calls": 8, "rejected": 7, "checks": 7}},
             project="c", clone="c", change="ch"),
        *ran("r2", "2026-10-01T11:00:00+00:00", {"bash": {"calls": 2}}, {"denied": 1}, ending="interrupted",
             clone="c", change="ch"),
        start("open", "2026-10-01T13:00:00+00:00", clone="c", change="ch"),  # never measured
        start("k", "2026-10-01T13:30:00+00:00", clone="c", change="ch"),
        checkpoint | {"tools": {"bash": {"calls": 1}}, "wrong": {}}, checkpoint | later,  # a continuation, counted once
    ]  # fmt: skip
    entries = spend_shares.runs(lines)
    assert any(e.get("continued") for e in entries)
    mine = tool_metrics.by_change(entries)[("c", "ch")]
    assert {t: (n.calls, n.rejected, n.checks) for t, n in mine.tools.items()} == {
        "submit_result": (8, 7, 7),
        "bash": (3, 0, 0),
    }
    assert mine.wrong == {"denied": 1}
    lines += [
        *ran("r3", "2026-10-02T10:00:00+00:00", {"bash": {"calls": 4}}, clone="c", change="ch"),
        *ran("r4", "2026-10-02T11:00:00+00:00", {"bash": {"calls": 5}}, clone="other", change="ch"),
    ]  # fmt: skip
    changes = tool_metrics.by_change(spend_shares.runs(lines))
    assert (changes[("c", "ch")].tools["bash"].calls, changes[("other", "ch")].tools["bash"].calls) == (7, 5)


def test_a_changes_tool_use_follows_a_run_that_ended_after_it_was_read(monkeypatch) -> None:
    place = spend_ledger.Where(project="p", clone="c", change="ch", step="build")

    def measured(run: str, tools: dict, wrong: dict, ending: str) -> None:
        spend_ledger.started(run, f"s-{run}", agent="builder", job="", model="m1", before={}, place=place)
        spend_ledger.ended(run, f"s-{run}", usage=USED, ending=ending, place=place, tools=tools, wrong=wrong)
        assert spend_ledger.WRITER.settled(10)

    measured("r1", {"bash": {"calls": 1}}, {}, "result")
    assert tool_metrics.of_change("c", "ch").tools["bash"].calls == 1
    measured("r2", {"bash": {"calls": 2}}, {"no_result": 1}, "interrupted")
    tool_metrics.runs()  # Refresh the run cache before the Change reads it.
    now = tool_metrics.of_change("c", "ch")
    assert (now.tools["bash"].calls, now.wrong) == (3, {"no_result": 1})
    monkeypatch.setattr(spend_ledger, "lines", lambda: pytest.fail("an unchanged ledger is never read again"))
    assert tool_metrics.of_change("c", "ch") == now
