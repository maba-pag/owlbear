"""Visual review slice 3: the round records on the Change and the design-failure setting."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from owlbear_delivery_next.change_contracts.models import Change
from owlbear_delivery_next.change_contracts.visual_records import (
    DetectorFinding,
    DetectorScan,
    JudgeFinding,
    JudgeVerdict,
    OwnerCriterion,
    OwnerDecision,
    VisualRound,
)
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, resolve

NOW = datetime(2026, 10, 14, 12, tzinfo=UTC)


def decided(number: int, at: datetime) -> VisualRound:
    finding = JudgeFinding(
        id="design-1", state="home", width=1280, text="cramped", rule="cramped-padding", severity="P2"
    )
    return VisualRound(
        number=number,
        head="a" * 40,
        tree="b" * 40,
        states={"home": 1},
        widths=[1280],
        pack="impeccable-4.5.2.1+x",
        verdicts=[
            JudgeVerdict(lens="correctness", verdict="pass", usage_verified=True),
            JudgeVerdict(lens="design", verdict="fail", findings=[finding], unanchored="fail", usage_verified=True),
        ],
        detector=[
            DetectorScan(
                state="home",
                width=1280,
                kind="page",
                scanned=True,
                findings=[
                    DetectorFinding(
                        rule="cramped-padding", category="quality", advisory=False, where=".card", freshness="new"
                    )
                ],
            ),
        ],
        decision=OwnerDecision(outcome="fail", findings=["design-1"], comment="too tight", at=at),
        outcome="back",
        at=at,
    )


def test_a_change_keeps_its_rounds_and_the_owners_criteria() -> None:
    change = Change(
        slug="c1",
        visual_rounds=[decided(1, NOW)],
        owner_criteria=[OwnerCriterion(id="owner-1", text="too tight", round=1, brief_version=2, at=NOW)],
    )
    again = Change.model_validate_json(change.model_dump_json())
    assert again == change
    assert Change.model_validate({"slug": "old"}).visual_rounds == []  # Changes stored before keep loading
    with pytest.raises(ValidationError):
        JudgeVerdict.model_validate({"lens": "taste"})


def test_a_round_is_decided_only_on_one_verified_verdict_from_each_judge() -> None:
    good = decided(1, NOW).model_dump()
    unverified = [good["verdicts"][0], {**good["verdicts"][1], "usage_verified": False}]
    for verdicts in (good["verdicts"][:1], unverified, [*good["verdicts"], good["verdicts"][1]]):
        with pytest.raises(ValidationError, match="one verified verdict from each judge"):
            VisualRound.model_validate({**good, "verdicts": verdicts})
    assert VisualRound.model_validate({**good, "verdicts": unverified, "decision": None}).decision is None


def test_design_failures_resolve_project_then_global_then_ask() -> None:
    assert resolve(None, Layer()).design_failures == "ask"
    assert resolve(None, Layer()).sources["design_failures"] == "default"
    assert resolve(GlobalLayer(design_failures="back"), Layer()).design_failures == "back"
    chosen = resolve(GlobalLayer(design_failures="back"), Layer(design_failures="ask"))
    assert (chosen.design_failures, chosen.sources["design_failures"]) == ("ask", "project")
    with pytest.raises(ValidationError):
        Layer.model_validate({"design_failures": "reject"})
