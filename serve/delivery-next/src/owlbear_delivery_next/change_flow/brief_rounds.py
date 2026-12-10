"""Requests, settlement and the exact-version pre-approval gate."""

from __future__ import annotations

from collections import Counter
from itertools import zip_longest
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts import brief_review as review
from owlbear_delivery_next.change_contracts.models import Exit, Outcome, StepKind, Waiting
from owlbear_delivery_next.change_contracts.round_records import Verdict
from owlbear_delivery_next.change_flow import brief_snapshot, moves

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.change_contracts.round_records import RoundPolicy

CHALLENGE = "challenge"
MODES = frozenset({CHALLENGE})


def shaped(c: Change) -> bool:
    """Whether the brief is still being shaped."""
    return c.step.kind == StepKind.SHAPE and not c.finished_at and not c.intent.abandoned_at


def pending(c: Change) -> review.Request | None:
    """The bound request, if any."""
    return c.brief_read.request if c.brief_read else None


def addressing(c: Change) -> list[review.BriefFinding]:
    """Findings whose answers the next request must supply."""
    return [f for f in c.brief_read.findings if f.state in {"open", "escalated"}] if c.brief_read else []


def saving(c: Change) -> str:
    """Why the shaper may not replace the draft right now."""
    return "its challenge runs; save the revision after it" if pending(c) else ""


def clean(c: Change) -> bool:
    """Whether a completed read found the current version clean."""
    read = c.brief_read
    return bool(
        read
        and read.snapshot
        and read.verdicts
        and not read.request
        and read.snapshot.version == read.verdicts[-1].version == c.brief.version == c.brief.challenged
        and all(f.state in {"settled", "handed_on"} for f in read.findings)
    )


def handed_on(c: Change) -> list[review.BriefFinding]:
    """Findings left for planning to check."""
    return [f for f in c.brief_read.findings if f.state == "handed_on"] if c.brief_read else []


def _clean_reason(c: Change) -> str:
    version = c.brief.version
    ids = [f.id for f in handed_on(c)]
    if not ids:
        return f"No findings remain for brief v{version}. You can approve this version."
    names = " and ".join((", ".join(ids[:-1]), ids[-1])) if len(ids) > 1 else ids[0]
    return (
        f"Nothing is left to settle in brief v{version}. Planning checks the automated proof of {names}. "
        "You can approve this version."
    )


def next_reason(c: Change) -> str:
    """The same brief state explanation for the page and the shaper."""
    version = c.brief.version
    if pending(c):
        return f"Delivery is reading brief v{version}."
    found = addressing(c)
    if owners := ", ".join(f.id for f in found if f.owner):
        return f"Your choice is needed for {owners}. The shaper will ask you in the shaping chat."
    if found:
        return f"Brief v{version} has findings to settle. Continue in the shaping chat."
    if clean(c):
        return _clean_reason(c)
    if c.brief_read and c.brief_read.snapshot:
        return f"Brief v{version} changed since the last read. Route must read the changes before you can approve it."
    return f"Brief v{version} needs its first challenge. Continue in the shaping chat."


def approvable(c: Change) -> str:
    """Why this version is not ready to approve, or empty when read clean."""
    if not shaped(c):
        return "the Change is not being shaped"
    return "" if clean(c) else next_reason(c)


def _refusal(c: Change, version: int) -> str:
    if not shaped(c):
        return "the Change is not being shaped"
    if version != c.brief.version:
        return f"brief v{version} is not the current draft v{c.brief.version}"
    if clean(c):
        return f"brief v{version} is challenged already; the owner may approve it"
    return saving(c)


def _answers(c: Change, answers: Sequence[review.Answer]) -> str:
    found, given = {f.id: f for f in addressing(c)}, {a.finding: a for a in answers}
    if twice := [k for k, count in Counter(a.finding for a in answers).items() if count > 1]:
        return f"answers: {', '.join(twice)} listed twice - one entry per finding"
    if unknown := [key for key in given if key not in found]:
        return f"answers: {', '.join(unknown)} are not outstanding findings"
    if missing := [key for key in found if key not in given]:
        return f"answers: give one answer for each outstanding finding: {', '.join(missing)}"
    return _validate_answers(c, found, given) if found else ""


def _owner_choices(c: Change) -> dict[str, str]:
    """The saved answers that settle a finding he owns: his own pick, or a choice he left to the agent."""
    return {d.question: d.answer for d in c.brief.decisions if d.origin in {"decided", "autonomous"}}


def _validate_answers(c: Change, found: dict[str, review.BriefFinding], given: dict[str, review.Answer]) -> str:
    if c.brief_read is None or c.brief_read.snapshot is None:
        msg = "outstanding brief findings have no last-read snapshot"
        raise ValueError(msg)
    old = c.brief_read.snapshot
    choices = _owner_choices(c)
    current = brief_snapshot.snapshot(c)
    edits = brief_snapshot.edits(old, current)
    changed = {x.before for x in edits if x.before == x.after or not x.after}
    added = {x.after for x in edits if not x.before}
    for key, answer in given.items():
        f = found[key]
        if f.kind == "proof" and answer.owner_choice:
            return f"answers: {key} is automated proof: answer it without the owner"
        if (f.owner or answer.owner_choice) and answer.owner_choice not in choices:
            return (
                f"answers: {key} needs owner_choice: the exact saved question of a decision"
                " the owner decided or left to the agent"
            )
        before = brief_snapshot.keys_at(f.place, old.items)
        new = added.intersection(brief_snapshot.keys_at(f.place, current.items))
        if brief_snapshot.key_of(f.place, old.items) in old.items:
            new = new.difference(before)  # an entry inserted before a named item takes its label, not its text
        if answer.disposition == "revised" and changed.isdisjoint(before) and not new:
            return f"answers: {key} names a revision but the affected item did not change"
    return ""


def request(c: Change, version: int, answers: Sequence[review.Answer], policy: RoundPolicy) -> str:
    """Bind the saved version and all answers to the next round under the Change lock."""
    if why := _refusal(c, version) or _answers(c, answers):
        return why
    if c.brief_read is None:
        c.brief_read = review.BriefRead(policy=policy)
    read = c.brief_read
    choices = _owner_choices(c)
    found = {f.id: f for f in addressing(c)}
    for answer in answers:
        f = found[answer.finding]
        if f.answer is not None:
            f.earlier_answer = f.answer
        f.answer = answer
        f.state = "settled" if answer.owner_choice else "answered"
        f.owner_answer = choices.get(answer.owner_choice, "")
    read.request = review.Request(version=version, round=len(read.verdicts) + 1, answers=list(answers))
    c.brief.requested = version
    moves.go(c, StepKind.SHAPE, mode=CHALLENGE)
    c.outcome = None
    return ""


def expected(c: Change) -> review.Expectation:
    """Which answer judgements and repeat links this run may submit."""
    read, active = c.brief_read, pending(c)
    if not read or not active:
        return review.Expectation()
    return review.Expectation(
        checked=tuple(a.finding for a in active.answers if not a.owner_choice),
        earlier=tuple(f.id for f in read.findings),
    )


def _new_findings(read: review.BriefRead, active: review.Request, current: review.Snapshot) -> bool:
    readers = review.READERS if read.snapshot is None else ("route",)
    streams = [[(name, f) for f in active.readers[name].findings] for name in readers]
    for batch in zip_longest(*streams):
        for item in batch:
            if item is None:
                continue
            reader, f = item
            place = brief_snapshot.key_of(f.place, current.items)
            keys = brief_snapshot.keys_at(f.place, current.items)
            state: review.State = "handed_on" if f.kind == "proof" else "open"
            found = review.BriefFinding(
                **f.model_dump(),
                id=f"F{len(read.findings) + 1}",
                reader=reader,
                raised=active.round,
                state=state,
                owner=False,
                prior=current.items[place] if place in current.items else {key: current.items[key] for key in keys},
            )
            read.findings.append(found)
    return any(streams)


def _apply_check(f: review.BriefFinding, check: review.Checked) -> None:
    if check.settled:
        f.state = "settled"
    elif f.kind == "proof":
        f.state = "handed_on"
    else:
        f.state = "escalated" if f.earlier_answer is not None else "open"
    f.owner = f.state == "escalated"
    f.judgement = check.reason


def complete(c: Change, active: review.Request, now: datetime) -> None:
    """Record a full read atomically with its snapshot and approval eligibility."""
    read = c.brief_read
    if read is None or read.request is not active or active.version != c.brief.version:
        return
    readers = review.READERS if read.snapshot is None else ("route",)
    if not all(name in active.readers for name in readers):
        return
    current = brief_snapshot.snapshot(c)
    checks = {x.finding: x for name in readers for x in active.readers[name].checked}
    edits = {x.before: x.after for x in brief_snapshot.edits(read.snapshot, current)} if read.snapshot else {}
    for f in read.findings:
        if f.attached and read.snapshot and (key := brief_snapshot.key_of(f.place, read.snapshot.items)) in edits:
            if moved := edits[key]:
                f.place = moved + f.place[len(key) :]
            else:
                f.attached = False
        if (check := checks.get(f.id)) is not None:
            _apply_check(f, check)
    raised = _new_findings(read, active, current)
    outstanding = addressing(c)
    read.snapshot, read.request = current, None
    read.verdicts.append(
        Verdict(
            round=active.round,
            version=active.version,
            upheld=sum(f.id in checks for f in outstanding),
        )
    )
    b = c.brief
    b.requested = None
    if raised:
        b.approve_if_clean = None
    if outstanding:
        b.challenged = b.approve_if_clean = None
    else:
        b.challenged = active.version
    moves.go(c, StepKind.SHAPE)
    c.outcome = Outcome(exit=Exit.PENDING, waiting=Waiting.CHAT, who="you", reason=next_reason(c), at=now)


def finding_row(f: review.BriefFinding) -> dict[str, object]:
    """One finding and its current settlement, for chat and Changes."""
    out: dict[str, object] = f.model_dump(
        include={
            "id",
            "kind",
            "reader",
            "place",
            "problem",
            "ordinary_case",
            "state",
            "owner",
            "judgement",
            "raised",
            "repeats",
        },
    )
    if f.answer:
        out |= f.answer.model_dump(include={"disposition", "reason", "owner_choice"}, exclude_defaults=True)
    if f.earlier_answer:
        out["earlier_answer"] = f.earlier_answer.model_dump(include={"disposition", "reason"})
    if f.owner_answer:
        out["owner_answer"] = f.owner_answer
    return out


def status(c: Change) -> dict[str, object]:
    """The current or pending read, including the findings and their settlement."""
    read, active = c.brief_read, pending(c)
    latest = read.verdicts[-1] if read and read.verdicts else None
    current = latest if latest and latest.version == c.brief.version else None
    out: dict[str, object] = {
        "version": c.brief.version,
        "requested": c.brief.requested,
        "running": active is not None and shaped(c),
        "round": active.round if active else current.round if current else 0,
        "challenged": c.brief.challenged,
        "approvable": not approvable(c),
        "next": next_reason(c) if shaped(c) else "the Change is not being shaped",
        "findings": [finding_row(f) for f in read.findings] if read else [],
    }
    if latest:
        out["last_read_version"] = latest.version
    if active or current:
        out["read"] = "whole" if out["round"] == 1 else "changes"
    if ids := [f.id for f in addressing(c) if f.owner]:
        out["owner_action"] = ids
    return out
