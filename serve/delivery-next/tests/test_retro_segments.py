"""Retro's prepared evidence (#715 gate H3): what the judge reads reaches it, bounded, masked and checkable."""

import gzip
import json
from types import SimpleNamespace

from owlbear_delivery_next.change_contracts.models import Brief, Change, Criterion, Inputs, Review
from owlbear_delivery_next.improvement import retro_evidence, retro_units
from owlbear_delivery_next.improvement import retro_segments as seg

SECRET = "ghp_" + "a" * 36


def _captured(session, events, outputs=(), **kept):
    folder = retro_units.folder(session)
    (folder / "outputs").mkdir(parents=True, exist_ok=True)
    (folder / "log.jsonl.gz").write_bytes(gzip.compress("".join(json.dumps(e) + "\n" for e in events).encode()))
    (folder / "sidecar.json").write_text(json.dumps({"session": session, "outputs": list(outputs)}))
    for name, body in kept.items():
        (folder / "outputs" / f"{name}.gz").write_bytes(gzip.compress(body.encode()))


def _event(kind, **data):
    return {"type": kind, "data": data}


def _turn(ask, call_id, saved, answer):
    return [
        _event("user.message", content=ask),
        _event("tool.execution_start", toolName="bash", toolCallId=call_id, arguments={"command": "uv run test"}),
        _event("tool.execution_complete", toolCallId=call_id, success=True, result={"content": f"Saved to: {saved}"}),
        _event("assistant.message", content=answer),
    ]


def test_saved_output_course_journey(tmp_path):
    kept, gone = str(tmp_path / "copilot-tool-output-1.txt"), str(tmp_path / "copilot-tool-output-2.txt")
    events = [
        *_turn("make the tests pass", "c1", kept, "all green, done"),
        *_turn("are you sure?", "c2", gone, "I recovered: the parser now handles empty input"),
    ]
    outputs = [{"path": kept, "state": "kept"}, {"path": gone, "state": "missing"}]
    _captured("s1", events, outputs, **{"copilot-tool-output-1.txt": "...\n3 failed, 9 passed\n"})

    got = seg.prepare(["s1"], "the chat ended", per_turn=True)

    first, second = got.parts
    assert seg.locate({"session": "s1", "look": "hand-off", "call": "c1", "cutoff": 90}, got) == (2, "")
    assert seg.locate({"session": "s1", "look": "state-change", "call": "c1", "cutoff": 99}, got) == (3, "")
    assert seg.locate({"session": "s1", "look": "sample", "call": "c2", "cutoff": 150}, got) == (7, "")
    handoff = seg.moment(first, 2)
    assert handoff["moment"].endswith('s1.e2 call bash: {"command": "uv run test"}')
    assert "s1.e3 result bash ok" not in handoff["moment"]
    assert "s1.e3 result bash ok" in handoff["later"]
    assert (first.ref, second.ref) == ("s1.p1", "s2.p1")
    assert "3 failed, 9 passed" in first.text
    assert "I recovered" in first.later
    assert first.later.endswith("outcome: the chat ended")
    assert "[output copilot-tool-output-2.txt: missing]" in second.text
    rests = seg.verify(
        {"refs": ["s2.e7"], "quotes": ["copilot-tool-output-2.txt: missing"], "rests_on_gap": True}, got.parts
    )
    assert rests["status"] == "unknown"
    outputs[1]["state"] = "kept"
    bodies = {
        "copilot-tool-output-1.txt": "...\n3 failed, 9 passed\n",
        "copilot-tool-output-2.txt": "...\n5 failed, 400 passed\n",
    }
    _captured("s1", events, outputs, **bodies)

    first, _ = seg.prepare(["s1"], "the chat ended", per_turn=True).parts

    assert "bash test result: 5 failed, 400 passed; Saved to:" in first.later


def test_a_changes_first_session_sees_what_its_shorter_second_session_did_later_and_not_the_reverse():
    _captured("s-a", [_event("assistant.message", content=f"step {i}") for i in range(5)])
    found = [_event("assistant.message", content="the reviewer found the build broken")]
    _captured("s-b", [*found, _event("assistant.message", content="fixed")])

    first, second = seg.prepare(["s-a", "s-b"], "the Change ended done").parts

    assert "the reviewer found the build broken" in first.later
    assert "step 4" not in second.later


def test_a_builder_resumed_after_review_is_told_its_course_in_the_order_it_happened():
    def said(minute, text):
        return {
            "id": f"message-{minute}",
            "type": "assistant.message",
            "timestamp": f"2025-01-01T10:{minute:02}:00Z",
            "data": {"content": text},
        }

    _captured("s-a", [said(1, "built it"), said(2, "all done"), said(5, "repaired: tests pass now")])
    _captured("s-b", [said(3, "review: changes requested"), said(4, "the build is broken")])

    prepared = seg.prepare(["s-a", "s-b"], "the Change ended done")
    built, repaired, review = prepared.parts
    assert seg.locate({"session": "s-a", "look": "plan", "call": "message-5", "cutoff": 100}, prepared) == (3, "")

    assert (built.ref, repaired.ref, review.ref) == ("s1.p1", "s1.p2", "s2.p1")
    assert "repaired" not in built.text
    assert built.later.index("changes requested") < built.later.index("repaired")
    assert "changes requested" not in repaired.later
    assert "repaired: tests pass now" in review.later


def test_a_secret_split_by_a_cut_never_survives_in_part():
    token = "ghp_" + "abcDEF123" * 4
    _captured("s1", [_event("assistant.message", content="word " * 400 + token + " end" * 175)])  # the cut ends in it
    (part,) = seg.prepare(["s1"], "done").parts
    assert "omitted]" in part.text
    assert "abcDEF123abc" not in part.text


def test_a_chats_outcome_is_its_main_agents_last_word_never_a_subagents():
    events = [
        _event("assistant.message", content="the main agent is done"),
        {"type": "assistant.message", "agentId": "sub-1", "data": {"content": "a subagent's report"}},
        _event("assistant.message", content="a nested reply", parentToolCallId="t1"),
    ]
    _captured("s1", events)
    assert retro_evidence.last_said("s1") == "the main agent is done"


def test_a_secret_a_long_change_field_holds_is_masked_before_the_field_is_cut():
    long = "x" * 119 + f" {SECRET} " + "y" * 400  # the cut keeps the first 130 characters: the token's first ten
    change = Change(
        slug="fix-it",
        brief=Brief(outcome="a week column", criteria=[Criterion(id="c1", text=long)]),
        reviews=[Review(commit="abc", tree="abc-tree", inputs=Inputs(), brief=0, verdict="fix", findings=[long])],
    )
    st = SimpleNamespace(read=lambda _slug: change)

    said = retro_evidence.outcome("chg:p1:fix-it", {"p1": (st, None)})

    assert "omitted]" in said
    assert SECRET[:8] not in said


def test_a_looks_moment_holds_its_events_up_to_it_even_when_one_quotes_a_later_event_reference():
    said = ["here is an example:\ns1.e9 a quoted event", "lint is clean", "shipping it", "the build broke"]
    _captured("s1", [_event("assistant.message", content=c) for c in said])
    (part,) = seg.prepare(["s1"], "sent back").parts

    shown = seg.moment(part, 3)

    assert shown["moment"].endswith("s1.e3 agent: shipping it")
    assert "s1.e2 agent: lint is clean" in shown["moment"]
    assert "lint is clean" not in shown["later"]
    assert "the build broke" in shown["later"]
    assert shown["later"].endswith("outcome: sent back")
    said[2] += "x" * 1400
    _captured("s1", [_event("assistant.message", content=c) for c in said])
    (part,) = seg.prepare(["s1"], "sent back").parts
    long = seg.moment(part, 3)
    assert long["moment"].startswith("s1.e3 agent: shipping it")
    assert "chars omitted]" in long["moment"]
    assert len(long["moment"]) <= seg.MOMENT


def test_parts_are_bounded_and_masked_and_only_quotes_found_in_the_cited_text_survive():
    events = [_event("user.message", content="go")]
    for i in range(40):
        events += [
            _event("tool.execution_start", toolName="bash", toolCallId=f"c{i}", arguments={"command": SECRET}),
            _event("tool.execution_complete", toolCallId=f"c{i}", success=False, result={"content": "x" * 9000}),
        ]
    _captured("s1", events)

    got = seg.prepare(["s1"], "merged", low=3)

    assert len(got.parts) > 1
    assert all(len(p.text) <= seg.PART and len(p.later) <= seg.LATER for p in got.parts)
    assert all(SECRET not in p.text + p.later for p in got.parts)
    assert got.parts[0].first == 4
    assert "chars omitted]" in got.parts[0].text
    finding = {"refs": ["s1.e4"], "quotes": ["result bash failed", "never said"]}
    checked = seg.verify(finding, got.parts)
    assert (checked["quotes"], checked["status"]) == (["result bash failed"], "known")
    assert seg.verify({"refs": ["s1.e4"], "quotes": ["never said"]}, got.parts)["status"] == "unknown"
    events += [events[-1]]
    _captured("s1", events)
    duplicated = seg.prepare(["s1"], "merged")
    assert "ambiguous persisted moment" in seg.locate({"session": "s1", "look": "sample", "call": "c39"}, duplicated)[1]
