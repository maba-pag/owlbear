"""Spend shares: exclusive, additive, never a made-up day."""

from __future__ import annotations

import pytest

from owlbear_delivery_next.state_store import spend_shares


def usage(spent: float | None, model: str = "m1", tokens: int = 10, **agents: dict) -> dict:
    out: dict = {"credits": spent, "models": {model: {"credits": spent, "input": tokens, "output": 1}}}
    if agents:
        out["agents"] = agents
        out["models"] = {}
    return out


def agent(name: str, **models: float) -> dict:
    return {"agent": name, "models": {m: {"credits": c, "input": 1, "output": 1} for m, c in models.items()}}


def start(run: str, at: str, session: str = "s1", before: dict | None = None, **more) -> dict:
    return {"id": f"start:{run}", "type": "start", "run": run, "at": at, "session": session, "agent": "builder",
            "model": "m1", "before": before, "project": "p", "name": "P", "clone": "c1", "change": "ch",
            "step": "build", "job": ""} | more  # fmt: skip


def end(run: str, at: str, used: dict, session: str = "s1", **more) -> dict:
    return {"id": f"end:{run}", "type": "end", "run": run, "at": at, "session": session, "usage": used,
            "ending": "result", "limit": None, "stopped": "", "subagents": 0, "project": "p", "name": "P",
            "clone": "c1", "change": "ch", "step": "build", "job": ""} | more  # fmt: skip


def credits_of(pieces: list[dict], **match) -> float:
    return round(sum(p["credits"] or 0 for p in pieces if all(p[k] == v for k, v in match.items())), 6)


def test_a_resumed_session_crossing_a_month_counts_only_its_growth_in_each_month() -> None:
    lines = [
        start("r1", "2026-09-30T23:00:00+00:00", before={}),
        end("r1", "2026-09-30T23:30:00+00:00", usage(2.0)),
        start("r2", "2026-10-01T10:00:00+00:00", before=usage(2.0)),
        end("r2", "2026-10-01T10:30:00+00:00", usage(5.0)),
    ]
    pieces = spend_shares.derive(lines)
    assert [(p["run"], p["credits"], p["uncertain"]) for p in pieces] == [("r1", 2.0, []), ("r2", 3.0, [])]
    assert [p["lo"] for p in pieces] == ["2026-09-30T23:30:00+00:00", "2026-10-01T10:30:00+00:00"]


def test_lines_appended_out_of_order_and_repeated_never_count_twice() -> None:
    live = [start("r2", "2026-10-02T10:00:00+00:00", before=usage(2.0)), end("r2", "2026-10-02T11:00:00+00:00",
                                                                          usage(5.0))]  # fmt: skip
    imported = {"id": "event:x", "type": "event", "at": "2026-10-01T09:00:00+00:00", "session": "s1",
                "usage": usage(2.0), "agent": "builder", "project": "p", "change": "ch"}  # fmt: skip
    mark = {"id": "mark:x", "type": "mark", "session": "s1", "usage": usage(5.0), "agent": "", "project": "p"}
    pieces = spend_shares.derive([*live, imported, mark, imported])
    assert credits_of(pieces) == 5.0
    assert credits_of(pieces, run="event:x") == 2.0
    assert credits_of(pieces, run="r2") == 3.0


def test_a_missing_baseline_takes_the_growth_with_its_time_uncertain() -> None:
    lines = [end("r1", "2026-10-01T10:00:00+00:00", usage(2.0)), start("r2", "2026-10-02T10:00:00+00:00"),
             end("r2", "2026-10-02T11:00:00+00:00", usage(6.0))]  # fmt: skip
    pieces = spend_shares.derive(lines)
    said = [(p["run"], p["credits"], p["uncertain"]) for p in pieces]
    assert said == [("r1", 2.0, ["agent", "at"]), ("r2", 4.0, ["at"])]  # r1's start, naming its agent, was lost


def test_an_unread_baseline_spreads_a_runs_share_over_the_window_since_the_last_report(whole_error) -> None:
    """An unread baseline leaves a window for the growth and keeps its failed read's whole error."""
    lines = [
        start("r1", "2026-10-01T09:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:00:00+00:00", usage(2.0)),
        start("r2", "2026-10-02T10:00:00+00:00", before=None),
        end("r2", "2026-10-02T11:00:00+00:00", usage(6.0) | {"incomplete": whole_error}),
    ]
    pieces = spend_shares.derive(lines)
    assert [(p["run"], p["credits"], p["lo"], p["hi"]) for p in pieces] == [
        ("r1", 2.0, "2026-10-01T10:00:00+00:00", "2026-10-01T10:00:00+00:00"),
        ("r2", 4.0, "2026-10-01T10:00:00+00:00", "2026-10-02T11:00:00+00:00"),
    ]
    assert credits_of(pieces) == 6.0
    assert [(p["failed"], p["why"]) for p in pieces if p["failed"]] == [(True, whole_error)]


def test_re_splitting_earlier_credits_between_agents_never_creates_spend() -> None:
    """Sol's counterexample: an unsplit legacy total of 10, then the split cumulative total 11, made 13."""
    unsplit = usage(10.0)
    split = usage(11.0, main=agent("main", m1=8.0), x1=agent("explore", m1=3.0))
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:30:00+00:00", unsplit),
        start("r2", "2026-10-02T10:00:00+00:00", before=unsplit),
        end("r2", "2026-10-02T10:30:00+00:00", split),
    ]
    pieces = spend_shares.derive(lines)
    assert credits_of(pieces) == 11.0
    assert credits_of(pieces, run="r2") == 1.0
    assert sum(p["input"] for p in pieces) == 10  # tokens too: never more than the session's highest total


def test_runs_that_spent_nothing_new_or_reported_no_credits_still_count_with_their_stop() -> None:
    """Sol's counterexamples: credits None with no models vanished; so did a resume stopped at a reached limit."""
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", session="a", before={}),
        end("r1", "2026-10-01T10:10:00+00:00", {"credits": None, "models": {}}, session="a"),
        start("r2", "2026-10-01T11:00:00+00:00", session="b", before={}),
        end("r2", "2026-10-01T11:10:00+00:00", usage(2.0), session="b"),
        start("r3", "2026-10-01T12:00:00+00:00", session="b", before=usage(2.0)),
        end("r3", "2026-10-01T12:00:05+00:00", usage(2.0), session="b", ending="credit-limit", stopped="reached",
            stopped_by="session", limit=2.0),
    ]  # fmt: skip
    pieces = spend_shares.derive(lines)
    assert [(p["run"], p["kind"], p["credits"]) for p in pieces] == [
        ("r1", "unknown", None), ("r2", "run", 2.0), ("r3", "run", 0.0)
    ]  # fmt: skip
    r3 = next(p for p in pieces if p["run"] == "r3")
    assert (r3["ending"], r3["stopped"], r3["stopped_by"]) == ("credit-limit", "reached", "session")


def test_a_failed_final_read_is_unknown_until_the_next_run_recovers_it_in_its_window() -> None:
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:40:00+00:00", {"error": "TimeoutError"}),
        start("r2", "2026-10-01T12:00:00+00:00", before=usage(4.0)),
        end("r2", "2026-10-01T12:30:00+00:00", usage(6.0)),
    ]
    pieces = spend_shares.derive(lines)
    kinds = [(p["run"], p["kind"], p["credits"], p["lo"], p["hi"]) for p in pieces]
    assert kinds == [
        ("r1", "recovered", 4.0, "2026-10-01T10:00:00+00:00", "2026-10-01T12:00:00+00:00"),
        ("r2", "run", 2.0, "2026-10-01T12:30:00+00:00", "2026-10-01T12:30:00+00:00"),
    ]
    assert credits_of(pieces) == 6.0


def test_a_read_that_may_be_short_is_a_lower_bound_and_only_a_failed_one_says_it_failed() -> None:
    """#780: a read taken while its turn ran is a lower bound, not a failed read; a failed one, carried back too."""
    event = {"id": "event:e", "type": "event", "at": "2026-10-01T09:00:00+00:00", "session": "s3", "usage": usage(10.0),
             "agent": "builder", "project": "p", "change": "ch", "source": "import:activity"}  # fmt: skip
    mark = {"id": "mark:m", "type": "mark", "session": "s3", "usage": usage(10.0) | {"incomplete": "unread"},
            "agent": "", "project": "p", "source": "import:change"}  # fmt: skip
    lines = [
        start("turn", "2026-10-01T10:00:00+00:00", session="s1", before={}),
        end("turn", "2026-10-01T10:01:00+00:00", usage(9.33) | {"incomplete": "turn running"}, session="s1"),
        start("timeout", "2026-10-01T11:00:00+00:00", session="s2", before={}),
        end("timeout", "2026-10-01T11:01:00+00:00", usage(9.73) | {"incomplete": "TimeoutError: A"}, session="s2"),
        event,
        mark,
        start("exact", "2026-10-01T12:00:00+00:00", session="s4", before={}),
        end("exact", "2026-10-01T12:01:00+00:00", usage(5.0), session="s4"),
        start("resumed", "2026-10-01T13:00:00+00:00", session="s4", before=usage(5.0)),
        end("resumed", "2026-10-01T13:01:00+00:00", usage(5.0) | {"incomplete": "JsonRpcError: B"}, session="s4"),
    ]
    pieces = spend_shares.derive(lines)
    flags = {p["run"]: (p["incomplete"], p["failed"]) for p in pieces}
    assert flags == {"turn": (True, False), "timeout": (True, True), "event:e": (True, True),
                     "exact": (True, False), "resumed": (True, True)}  # fmt: skip
    assert (sum(p["incomplete"] for p in pieces), sum(p["failed"] for p in pieces)) == (5, 3)
    assert credits_of(pieces) == 34.06
    assert [p["why"] for p in pieces if p["failed"]] == ["TimeoutError: A", "unread", "JsonRpcError: B"]


def test_a_run_whose_usage_was_never_read_says_why() -> None:
    """Unread runs keep their errors; a run still open has none."""
    said = "JsonRpcError: JSON-RPC Error -32603: refused\nNOTE-MARK {'marker': 'DATA-MARK'}"
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", session="s1", before={}),
        end("r1", "2026-10-01T10:40:00+00:00", {"error": said}, session="s1"),
        start("r2", "2026-10-01T11:00:00+00:00", session="s2", before={}),
        end("r2", "2026-10-01T11:40:00+00:00", {"error": said}, session="s2"),
        start("r3", "2026-10-01T12:00:00+00:00", session="s3", before={}),
    ]
    pieces = spend_shares.derive(lines)
    assert [(p["kind"], p["credits"], p["why"]) for p in pieces] == [
        ("unknown", None, said),
        ("unknown", None, said),
        ("open", None, ""),
    ]


def test_pre_ledger_history_of_a_resumed_session_is_a_gap_with_no_day() -> None:
    lines = [start("r1", "2026-10-01T10:00:00+00:00", before=usage(3.0)), end("r1", "2026-10-01T10:30:00+00:00",
                                                                              usage(4.0))]  # fmt: skip
    pieces = spend_shares.derive(lines)
    assert [(p["kind"], p["credits"], p["lo"]) for p in pieces] == [("gap", 3.0, None), ("run", 1.0,
                                                                      "2026-10-01T10:30:00+00:00")]  # fmt: skip
    assert credits_of(pieces) == 4.0


def test_subagents_get_exclusive_shares_and_the_unsplit_rest_is_unallocated() -> None:
    first = usage(4.5, main=agent("main", m1=3.0), a1=agent("explore", m2=1.0))
    again = usage(9.5, main=agent("main", m1=5.0), a1=agent("explore", m2=1.0), a2=agent("explore", m2=3.0))
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:30:00+00:00", first),
        start("r2", "2026-10-02T10:00:00+00:00", before=first),
        end("r2", "2026-10-02T10:30:00+00:00", again),
    ]
    pieces = spend_shares.derive(lines)
    assert credits_of(pieces) == 9.5
    assert {(p["run"], p["agent"], p["under"], p["model"], p["credits"]) for p in pieces} == {
        ("r1", "builder", "", "m1", 3.0),
        ("r1", "explore", "builder", "m2", 1.0),
        ("r1", "", "builder", "", 0.5),
        ("r2", "builder", "", "m1", 2.0),
        ("r2", "explore", "builder", "m2", 3.0),
    }  # fmt: skip  (the unsplit rest is cumulative too: it did not grow in r2)


def test_a_run_with_subagents_but_no_split_is_uncertain_in_agent() -> None:
    lines = [start("r1", "2026-10-01T10:00:00+00:00", before={}),
             end("r1", "2026-10-01T10:30:00+00:00", usage(2.0), subagents=2)]  # fmt: skip
    pieces = spend_shares.derive(lines)
    assert [(p["agent"], p["under"], p["role"], p["uncertain"]) for p in pieces] == [
        ("", "builder", "builder", ["agent"])
    ]
    assert credits_of(pieces, agent="") == 2.0
    assert credits_of(pieces, agent="builder") == 0


def test_imported_marks_and_residuals_say_what_is_uncertain() -> None:
    lines = [
        {"id": "residual:x", "type": "residual", "session": "residual:c1:ch", "usage": {"credits": 1.5},
         "project": "p", "change": "ch", "source": "import:change"},
        {"id": "look:1", "type": "look", "at": "2026-10-01T10:00:00+00:00", "session": "look:1",
         "usage": {"error": "estimate"}, "agent": "spotter", "project": "p", "source": "import:spotter"},
    ]  # fmt: skip
    pieces = spend_shares.derive(lines)
    assert [(p["kind"], p["credits"], p["agent"], p["uncertain"]) for p in pieces] == [
        ("run", 1.5, "", ["agent", "at"]),
        ("unknown", None, "spotter", []),
    ]
    assert credits_of(pieces, source="import:change") == 1.5
    assert credits_of(pieces, source="import:spotter") == 0.0


def both(models: dict[str, float], **agents: dict) -> dict:
    """A usage as the runtime reports it: per model and, when given, per agent instance."""
    out: dict = {"credits": sum(models.values()), "models": {m: {"credits": c} for m, c in models.items()}}
    return out | ({"agents": agents} if agents else {})


def test_agents_named_later_never_move_credits_between_models() -> None:
    """Sol's counterexample: m1=7, m2=3, then main/m1=8 and explore/m2=3 reported m1=7.25, m2=3.75, not 8 and 3."""
    first = both({"m1": 7.0, "m2": 3.0})
    later = both({"m1": 8.0, "m2": 3.0}, main=agent("main", m1=8.0), x1=agent("explore", m2=3.0))
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:30:00+00:00", first),
        start("r2", "2026-10-02T10:00:00+00:00", before=first),
        end("r2", "2026-10-02T10:30:00+00:00", later),
    ]
    pieces = spend_shares.derive(lines)
    assert (credits_of(pieces, model="m1"), credits_of(pieces, model="m2")) == (8.0, 3.0)
    assert [(p["run"], p["agent"], p["model"], p["credits"]) for p in pieces if p["run"] == "r2"] == [
        ("r2", "builder", "m1", 1.0)
    ]


def test_a_model_whose_agents_re_split_earlier_spend_leaves_the_agent_unknown_not_invented() -> None:
    first = both({"m1": 10.0})
    later = both({"m1": 11.0}, main=agent("main", m1=8.0), x1=agent("explore", m1=3.0))
    lines = [
        start("r1", "2026-10-01T10:00:00+00:00", before={}),
        end("r1", "2026-10-01T10:30:00+00:00", first),
        start("r2", "2026-10-02T10:00:00+00:00", before=first),
        end("r2", "2026-10-02T10:30:00+00:00", later),
    ]
    r2 = [p for p in spend_shares.derive(lines) if p["run"] == "r2"]
    assert [(p["agent"], p["under"], p["model"], p["credits"], p["uncertain"]) for p in r2] == [
        ("", "builder", "m1", 1.0, ["agent"])
    ]


@pytest.mark.parametrize("live_first", [True, False])
def test_a_look_seen_by_its_own_lines_and_its_spotter_record_counts_once(live_first) -> None:
    """Sol's counterexample: a look finishing while a pass scanned was imported too (0.2 counted as 0.4)."""
    live = [
        start("L", "2026-10-27T10:00:01+00:00", session="look-sdk", before={}, agent="spotter", look="x"),
        end("L", "2026-10-27T10:00:09+00:00", usage(0.2), session="look-sdk", look="x"),
    ]
    imported = {"id": "look:x", "type": "look", "at": "2026-10-27T10:00:00+00:00", "session": "look:x",
                "usage": usage(0.2), "agent": "spotter", "look": "x", "source": "import:spotter"}  # fmt: skip
    pieces = spend_shares.derive([*live, imported] if live_first else [imported, *live])
    assert [(p["run"], p["credits"]) for p in pieces] == [("L", 0.2)]


@pytest.mark.parametrize("event_at", ["2026-10-01T10:29:59+00:00", "2026-10-01T10:30:01+00:00"])
def test_an_imported_checkpoint_repeating_a_runs_totals_adds_no_run(event_at) -> None:
    """Sol's counterexample: an invocation and its activity event with the same totals made an extra zero run."""
    event = {"id": "event:e", "type": "event", "at": event_at, "session": "s1", "usage": usage(3.0),
             "agent": "builder", "project": "p", "change": "ch", "source": "import:activity"}  # fmt: skip
    lines = [start("r1", "2026-10-01T10:00:00+00:00", before={}), end("r1", "2026-10-01T10:30:00+00:00", usage(3.0)),
             event]  # fmt: skip
    [piece] = spend_shares.derive(lines)
    assert (piece["run"], piece["credits"]) == ("r1", 3.0)


@pytest.mark.parametrize(("names", "model"), [(["m1"], "m1"), (["m1", "m2"], ""), ([], "")])
def test_a_step_event_listing_its_models_counts_for_its_one_model_else_by_its_total(names, model) -> None:
    """The owner's ledger: older step events list their models' names, with no totals per model."""
    listed = {"credits": 1.5, "model_mismatch": False, "models": names}
    event = {"id": "event:e", "type": "event", "at": "2026-10-01T09:00:00+00:00", "session": "s1", "usage": listed,
             "agent": "builder", "project": "p", "change": "ch", "source": "import:activity"}  # fmt: skip
    lines = [event, start("r2", "2026-10-02T10:00:00+00:00", before=usage(1.5)),
             end("r2", "2026-10-02T11:00:00+00:00", usage(2.0))]  # fmt: skip
    pieces = spend_shares.derive(lines)
    assert [(p["run"], p["model"], p["credits"]) for p in pieces if p["credits"]] == [("event:e", model, 1.5),
                                                                                     ("r2", "m1", 0.5)]  # fmt: skip
    assert credits_of(pieces) == 2.0
