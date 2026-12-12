"""A Change's decisions: those shaped into its brief and those Delivery recorded."""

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
