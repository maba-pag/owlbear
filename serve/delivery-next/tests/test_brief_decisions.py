"""A brief's decisions keep their identity across its versions."""

from datetime import UTC, datetime

from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_flow import brief_tools
from owlbear_delivery_next.state_store import briefs

AT = datetime(2026, 10, 15, 9, tzinfo=UTC)
LIMIT, WHERE = "Limit the notes?", "Where do notes live?"


def test_brief_question_identity_and_successor_rules() -> None:
    def draft(*decisions: tuple[str, str]) -> brief_tools.BriefDraft:
        made = [{"question": q, "answer": a, "origin": "decided"} for q, a in decisions]
        fields = {"title": "Notes", "outcome": "Owners keep notes on a page.", "criteria": ["A note keeps 800 chars"]}
        return brief_tools.BriefDraft(**fields, scope=["web"], decisions=made)

    c = briefs.drafted(None, draft((LIMIT, "Yes"), (WHERE, "SQLite")), "notes", "c4", Profile())
    first = {d.question: d.id for d in c.brief.decisions}
    c = briefs.drafted(
        c, draft((WHERE, "Postgres"), (LIMIT, "Yes"), ("Which colour?", "Blue")), "notes", "c4", Profile()
    )
    second = {d.question: d.id for d in c.brief.decisions}

    assert (second[LIMIT], second[WHERE]) == (first[LIMIT], first[WHERE])  # a changed answer keeps the identity
    assert second["Which colour?"] not in first.values()
    assert all(i.startswith("D-") for i in second.values())
    assert {d.scope for d in c.brief.decisions} == {"change"}
    repeated = draft((LIMIT, "Yes"), ("  limit the NOTES? ", "Yes"))
    assert any(e.startswith("decisions: a question repeats") for e in brief_tools.check_brief(repeated))
    c = briefs.drafted(None, draft((LIMIT, "Yes, 800")), "notes", "c4", Profile())
    c.brief = c.brief.model_copy(update={"approved_at": AT, "approved": [c.brief.model_copy()]})
    first = c.brief.decisions[0]
    c = briefs.drafted(c, draft((LIMIT, "Yes, 1000")), "notes", "c4", Profile())
    second = c.brief.decisions[0]
    assert (second.id != first.id, second.replaces) == (True, first.id)
    c = briefs.drafted(c, draft((LIMIT, "Yes, 1200")), "notes", "c4", Profile())
    assert (c.brief.decisions[0].id, c.brief.decisions[0].replaces) == (second.id, first.id)
    c = briefs.drafted(c, draft((LIMIT, "Yes, 800")), "notes", "c4", Profile())
    assert (c.brief.decisions[0].id, c.brief.decisions[0].replaces) == (first.id, "")
