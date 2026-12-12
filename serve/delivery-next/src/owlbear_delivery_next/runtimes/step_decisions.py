"""Render and hold the complete decisions in force for the roles that receive them."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.decision_wording import WHOLE, whole
from owlbear_delivery_next.change_contracts.models import StepKind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from owlbear_decisions import Decision
    from owlbear_delivery_next.change_contracts.decision_records import BriefDecision
    from owlbear_delivery_next.change_contracts.decision_records import Decision as ChangeDecision

SHAPED = 30  # the brief's own decisions listed; brief_tools.DecisionDraft bounds each question and answer
HEAD = (
    "## The complete list: decisions in force (follow them; where this Change's brief records that the owner "
    "departs from one, the brief holds; any other conflict goes to the owner)"
)
NONE = "- none recorded: this project has no shared data repository"


@dataclass(frozen=True)
class Section:
    """The rendered section and the texts it labels as decisions in force."""

    lines: list[str]
    sources: dict[str, str] = field(default_factory=dict)


_HELD: list[Section | None] = []


def shaped(decisions: Sequence[BriefDecision], sources: dict[str, str] | None = None) -> list[str]:
    """The brief's own decisions as the shaper recorded them, each whole on one line; labelled for *sources*."""
    if not (kept := list(decisions)[:SHAPED]):
        return []
    head = "Decisions while shaping (origin: decided by the owner, approved with the brief, or autonomous):"
    lines = []
    for i, d in enumerate(kept, 1):
        text = f"{' '.join(d.question.split())} -> {' '.join(d.answer.split())}"
        if sources is not None:
            sources[f"SD-{i}"] = text
            text = f"SD-{i}: {text}"
        lines.append(f"- {text} ({d.origin})")
    return ["", head, *lines]


def entry(decision: Decision, *, replaced: bool = False, sources: dict[str, str] | None = None) -> str:
    """One decision in full: id and aliases, scope, origin, title and statement, a cut one's whole wording too."""
    names = ", ".join([decision.id, *decision.aliases])
    note = " [this Change's brief replaces it]" if replaced else ""
    statement = " ".join(decision.statement.split())
    expanded = " ".join(whole(decision).split())
    if expanded != statement:
        statement += f" ({WHOLE}{expanded})"  # the archive cut a long answer and kept it whole in the rationale
    text = f"{' '.join(decision.title.split())}: {statement}"
    if sources is not None and not replaced:
        sources.update(dict.fromkeys((decision.id, *decision.aliases), text))
    return f"- {names} ({decision.scope}, {decision.origin}): {text}{note}"


def section(decisions: Sequence[Decision], replaced: Collection[str] = ()) -> Section:
    """The section for roles that read the decisions: each decision in force whole."""
    sources: dict[str, str] = {}
    lines = [entry(d, replaced=d.id in replaced, sources=sources) for d in decisions]
    return Section([HEAD, *(lines or ["- none in force"])], sources)


def own(section: Section | None, recorded: Sequence[ChangeDecision]) -> Section | None:
    """*lines* with the decisions recorded on the Change during its work, such as a confirmed clarification (TD-461).

    They hold for this Change alone, in force from when they were recorded, whole like every other.
    """
    if section is None or not recorded:
        return section
    texts = {d.id: _titled(d) for d in recorded}
    mine = [f"- {d.id} (change, {d.origin}): {texts[d.id]}" for d in recorded]
    head, *rest = section.lines
    return Section([head, *mine, *(x for x in rest if x != "- none in force")], section.sources | texts)


def _titled(d: ChangeDecision) -> str:
    text = " ".join(d.text.split())
    return f"{' '.join(d.title.split())}: {text}" if d.title else text


@contextmanager
def using(section: Section | None) -> Iterator[None]:
    """Hold the same section for every input built until the block ends."""
    _HELD.append(section)
    try:
        yield
    finally:
        _HELD.pop()


def held(sources: dict[str, str] | None = None) -> list[str]:
    """The complete section held for the running step, after a blank line."""
    if not _HELD or (section := _HELD[-1]) is None:
        return []
    if sources is not None:
        sources.update(section.sources)
    return ["", *section.lines]


def resumed(message: str, kind: StepKind) -> str:
    """A message to a resumed session with the held section, so decisions accepted since it started reach it."""
    if kind in {StepKind.BUILD, StepKind.CHECK}:
        return message
    return "\n".join([message, *held()])
