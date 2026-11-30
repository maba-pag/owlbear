"""A Change's decisions: those shaped into its brief, those Delivery recorded, and the baseline pinned at approval.

TD-419 slices 2 and 4 (decision-system-build §7).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type Origin = Literal["decided", "approved", "autonomous"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BriefDecision(_Strict):
    """One choice made while shaping a brief version, with who made it."""

    id: str  # owlbear_decisions.new_id(), kept across brief versions
    question: str
    answer: str
    origin: Origin
    reason: str = ""  # the shaper's reasons for an autonomous choice, never the owner's words (TD-41, TD-449)
    scope: Literal["change", "project"] = "change"  # project: a lasting rule for later Changes (TD-426)
    replaces: str = ""  # the approved decision this one changes: an approved answer is never edited (TD-430)


class Decision(_Strict):
    """One recorded decision with its provenance."""

    id: str
    title: str = ""  # a clarification's: from the question it answers (TD-461); else its text is its title
    text: str
    origin: Origin
    at: datetime
    paths: list[str] = Field(default_factory=list)  # the UI paths a "Not a UI change" answer covers


class Published(_Strict):
    """A brief's project decision its approval published (TD-453), with that save's receipt."""

    id: str
    title: str
    state: str  # in force, or retired by a later approved version
    revision: str = ""  # the file's revision the save wrote
    rule: str = ""  # its rule revision, which a read-back leaves alone
    saved: bool = False
    committed: bool = False
    published: bool = False  # the remote held it after the save; else the data repository's next save pushes it
    notice: str = ""
    at: datetime


class Said(BaseModel):
    """What a pinned decision said, so a later difference can show the old wording."""

    model_config = ConfigDict(extra="forbid")

    title: str
    statement: str


class DecisionBaseline(BaseModel):
    """Every decision in force for the Change, by ID, rule revision and wording."""

    model_config = ConfigDict(extra="forbid")

    commit: str
    at: datetime
    revisions: dict[str, str] = Field(default_factory=dict)
    said: dict[str, Said] = Field(default_factory=dict)  # the pinned ones: what every step's input lists
