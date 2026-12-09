"""Records and tool inputs for pre-approval brief reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from owlbear_delivery_next.change_contracts.round_records import RoundPolicy, Verdict
from owlbear_delivery_next.change_contracts.tool_types import Args, Spec

type Reader = Literal["need", "build", "pipeline", "route"]
READERS: tuple[Reader, ...] = ("need", "build", "pipeline", "route")
type State = Literal["open", "escalated", "answered", "settled", "handed_on"]
type FindingKind = Literal["proof", "commitment"]
type Disposition = Literal["revised", "no_change"]
type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Finding(Args):
    """A problem encountered by an assigned reader."""

    kind: FindingKind | None = Field(
        default=None,
        description=(
            "Required. `proof`: settling the problem changes only a test, command, check, fixture or assertion; "
            "what the owner sees and what the Change covers stay exactly as the brief says. `commitment`: everything "
            "else. Settling it could change what the Change does or covers, how data saved before it is treated, or "
            "what the owner does himself and when. That includes a criterion that no automated proof available to "
            "Delivery can show, a problem in a person check or in a visual state that the owner judges, and brief "
            "text that asks for more or less than an existing test or the rest of the brief allows. When unsure, "
            "`commitment`. A problem that is both is two findings."
        ),
    )
    state: Literal["open", "handed_on"] | None = Field(
        default=None,
        description="Required. `open`: the problem holds up this brief under the rule in your message. "
        "`handed_on`: a note for planning. A `proof` finding is always `handed_on`. When unsure, `open`.",
    )
    place: Text = Field(
        description="Give the criterion ID, check key, state key or brief field. "
        "Quote the sentence if the place names more than one sentence."
    )
    problem: Text = Field(description="Say what is wrong and cite the evidence from the brief, code or configuration.")
    ordinary_case: Text = Field(
        description="Say who or what reaches the problem in ordinary use, and what happens instead of "
        "what the brief calls for."
    )
    repeats: Text | None = Field(
        default=None,
        description="In a later read only, on a finding: the ID of an earlier finding on the same sentence, if any.",
    )


class Checked(Args):
    """Route's judgement of one shaper answer."""

    finding: Text = Field(description="Give the earlier finding ID as listed in your message.")
    settled: bool = Field(description="True if the answer settles the finding, false if the finding still holds.")
    reason: Text = Field(description="Give the evidence for that judgement. If the finding still holds, say why.")


class BriefReadResult(Args):
    """The accepted result of one brief reader."""

    findings: list[Finding] = Field(description="Every new problem found in this read. Give no fix.")
    checked: list[Checked] = Field(
        default_factory=list,
        description="For a later read, list each answer you were given to check once; empty on a first read.",
    )


@dataclass(frozen=True)
class Expectation:
    """The references a reader has been given to check."""

    checked: tuple[str, ...] = ()
    earlier: tuple[str, ...] = ()

    def errors(self, result: BriefReadResult) -> list[str]:
        """Check classification, judgement coverage and the round's eligible repeat references."""
        keys = [x.finding for x in result.checked]
        errors = []
        if sorted(keys) != sorted(self.checked):
            errors.append(
                f"checked: give one judgement with evidence for each supplied answer: {', '.join(self.checked)}"
            )
        for i, finding in enumerate(result.findings):
            if finding.kind is None:
                errors.append(f"findings[{i}].kind: give proof or commitment")
            if finding.state is None:
                errors.append(f"findings[{i}].state: give open or handed_on")
            elif finding.kind == "proof" and finding.state == "open":
                errors.append(f"findings[{i}].state: proof must be handed_on")
            if finding.repeats and finding.repeats not in self.earlier:
                errors.append(f"findings[{i}].repeats: name an earlier finding from this Change")
        return errors


SUBMIT = Spec(
    "submit_result",
    "Submit the brief challenge result once, after reading the assigned material. "
    "An empty findings list is a valid result.",
    BriefReadResult,
    "result",
)


class Answer(Args):
    """The shaper's answer to a finding, optionally on the owner's word."""

    finding: Text = Field(description="The finding ID from the last read.")
    disposition: Disposition = Field(
        description="Use revised for a saved change to the affected item. Use no_change when the text stays: "
        "the brief already answers the point, the finding's claim is false, or the owner chose to keep the wording."
    )
    reason: Text = Field(
        description="For revised, name the changed place and how it settles the problem. "
        "For no_change, give the evidence, or say that the owner chose to keep the wording."
    )
    owner_choice: str = Field(
        default="",
        description="The exact saved question the owner decided. Required for a finding marked as the owner's.",
    )


class BriefFinding(Finding):
    """One finding and its current settlement, kept under one ID."""

    id: str
    reader: Reader
    raised: int
    state: State = "open"
    owner: bool = False
    answer: Answer | None = None
    earlier_answer: Answer | None = None
    judgement: str = ""
    prior: JsonValue = None
    owner_answer: str = ""
    attached: bool = True


class Snapshot(Args):
    """The labelled text of the last draft read completely."""

    version: int
    items: dict[str, JsonValue]


class Request(Args):
    """A read in progress, with partial verdicts for the bound version and round."""

    version: int
    round: int
    answers: list[Answer] = Field(default_factory=list)
    readers: dict[Reader, BriefReadResult] = Field(default_factory=dict)


class BriefRead(BaseModel):
    """Every finding, completed verdict and the currently bound read of a Change."""

    model_config = ConfigDict(extra="forbid")

    policy: RoundPolicy
    verdicts: list[Verdict] = Field(default_factory=list)
    findings: list[BriefFinding] = Field(default_factory=list)
    snapshot: Snapshot | None = None
    request: Request | None = None
