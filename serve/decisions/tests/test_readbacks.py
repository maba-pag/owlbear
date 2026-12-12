"""Confirming a decision changes its file revision but not the rule pinned by a Change."""

from __future__ import annotations

from owlbear_decisions.storage import parse, serialize


def test_readback_metadata_changes_only_file_revision(make):
    rule = make()
    answered = rule.model_copy(update={"read_back": "2026-10-21"})
    inherited = make(id=rule.id, inherited=True)
    variants = (rule, answered, inherited)
    assert {d.rule_revision for d in variants} == {rule.rule_revision}
    assert len({d.revision for d in variants}) == 3
    for decision in variants:
        assert parse(serialize(decision)) == decision
    assert make(id=rule.id, statement="Something else.").rule_revision != rule.rule_revision
    assert parse(serialize(rule)).revision == rule.revision
