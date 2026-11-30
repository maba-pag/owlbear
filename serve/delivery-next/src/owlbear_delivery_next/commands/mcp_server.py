"""Chat tools over MCP: each tool asks this workspace's client (``chat_client``) of the running host.

The workspace is told at start, before any state is made (``chat_client.workspace``).
"""

from __future__ import annotations

import argparse
import json
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from owlbear_decisions.models import ID_PATTERN
from owlbear_delivery_next.change_contracts import (
    exception_chat,
    tools,
)
from owlbear_delivery_next.change_flow import brief_tools
from owlbear_delivery_next.commands.chat_client import WAIT, Chat, Closed, workspace
from owlbear_delivery_next.commands.mcp_launch import serve_stdio
from owlbear_delivery_next.git.command_failure import rpc_failure
from owlbear_delivery_next.project_host import answers
from owlbear_delivery_next.workflow_steps import lookup

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context
    from mcp.types import CallToolResult, InputRequiredResult
    from pydantic.fields import FieldInfo

_STATE: dict[str, Chat | Closed] = {}
ASKED = Field(min_length=1, max_length=1000, description="What you need to decide; a reply with failed is no answer")


def _d(name: str, model: type[BaseModel] = brief_tools.BriefDraft) -> FieldInfo:
    field = model.model_fields[name]
    return Field(description=field.description, examples=field.examples)


class _ChatServer(MCPServer):
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            if exc.__cause__ is not None:
                exc.args = (f"{exc}: {rpc_failure(exc.__cause__)}",)
            raise


mcp = _ChatServer(
    "owlbear-delivery",
    instructions="Shape a Change with the owner, save its brief and visual check, show Delivery status, answer a "
    "worker's question, find decisions, record one the owner confirmed or propose one, complete a finite "
    "OwlBear instruction, retire a rule, queue a "
    "read-back and record one, or start a read-only code audit.",
)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def save_brief(  # noqa: PLR0913 - the brief's ten fields
    *,
    title: Annotated[str, _d("title")] = "",
    outcome: Annotated[str, _d("outcome")] = "",
    problem: Annotated[str, _d("problem")] = "",
    criteria: Annotated[list[str] | None, _d("criteria")] = None,
    scope: Annotated[list[str] | None, _d("scope")] = None,
    non_goals: Annotated[list[str] | None, _d("non_goals")] = None,
    decisions: Annotated[list[brief_tools.DecisionDraft] | None, _d("decisions")] = None,
    person_checks: Annotated[list[brief_tools.PersonCheckDraft] | None, _d("person_checks")] = None,
    specified: Annotated[list[str] | None, _d("specified")] = None,
    change: Annotated[str, _d("change")] = "",
) -> dict[str, Any]:
    """Create or revise one Change's brief draft; the reply gives its handle or one error per field to fix."""
    fields = {"title": title, "outcome": outcome, "problem": problem, "criteria": criteria or [], "scope": scope or []}
    fields |= {"non_goals": non_goals or [], "decisions": [d.model_dump() for d in decisions or []]}
    checks = [p.model_dump() for p in person_checks or []]
    return _STATE["chat"].save_brief(fields | {"person_checks": checks, "specified": specified or [], "change": change})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def save_visual_check(  # noqa: PLR0913, PLR0917 - the visual check's six fields
    change: Annotated[str, _d("change", brief_tools.VisualDraft)],
    ui: Annotated[bool, _d("ui", brief_tools.VisualDraft)],
    states: Annotated[list[brief_tools.VisualStateDraft] | None, _d("states", brief_tools.VisualDraft)] = None,
    steps: Annotated[list[brief_tools.VisualStepDraft] | None, _d("steps", brief_tools.VisualDraft)] = None,
    recipe: Annotated[brief_tools.RecipeDraft | None, _d("recipe", brief_tools.VisualDraft)] = None,
    preparation: Annotated[str, _d("preparation", brief_tools.VisualDraft)] = "",
) -> dict[str, Any]:
    """Set a Change's UI flag, page states, their clicks or typing, and the recipe that renders the current pages.

    Delivery then captures the target's current pages; call await_capture for the pictures.
    """
    body = {"change": change, "ui": ui, "states": [s.model_dump() for s in states or []]}
    body |= {"recipe": recipe.model_dump() if recipe else None, "preparation": preparation}
    return _STATE["chat"].save_brief(body | {"steps": [s.model_dump() for s in steps or []]}, "/briefs/visual")


@mcp.tool(
    description="Ask for the saved version's brief challenge and wait about 70 seconds. Gives findings by ID, "
    "or says it is still running. While it runs, call await_challenge.",
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False),
)
def challenge_brief(
    change: Annotated[str, Field(description="Handle of the Change", examples=["c1"])],
    version: Annotated[int, Field(description="The brief version you saved and ask to be challenged", examples=[2])],
    rejected: Annotated[
        list[tools.Rejection] | None,
        Field(
            description="Findings of the previous round you do not take, by ID, with your evidence; the next "
            "challenger judges each"
        ),
    ] = None,
) -> dict[str, Any]:
    """Request a brief challenge and wait for its result."""
    found = [r.model_dump() for r in rejected or []]
    return _STATE["chat"].challenge_brief(change, version, found)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def await_challenge(
    change: Annotated[str, Field(description="Handle of the Change", examples=["c1"])],
    version: Annotated[int, Field(description="The brief version whose challenge you wait for", examples=[2])],
) -> dict[str, Any]:
    """Wait about 70 s for a requested challenge; it asks for nothing. Gives findings by ID, who must act, or running.

    While it says running, call it again at once.
    """
    return _STATE["chat"].await_challenge(change, version)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def await_capture(
    change: Annotated[str, Field(description="Handle of the Change", examples=["c1"])],
) -> list[TextContent | ImageContent]:
    """Wait about 70 s for the draft's capture of the target's current pages; it asks for nothing.

    Gives each state's picture at the first width and why any is missing, or running: then call it again at once.
    """
    out = _STATE["chat"].await_capture(change)
    shown: list[TextContent | ImageContent] = []
    for s in out.get("states", []):
        data, said = s.pop("png", None), f"state {s['name']} at {s['width']}px"
        if data:
            shown += [TextContent(type="text", text=said), ImageContent(type="image", data=data, mime_type="image/png")]
        elif s["bytes"]:
            shown.append(TextContent(type="text", text=f"{said}: over 4 MB, open it on the Changes page"))
    return [TextContent(type="text", text=json.dumps(out)), *shown]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def show_status(
    change: Annotated[str, Field(description="Handle of one Change; empty for all", examples=["c1"])] = "",
    *,
    include_decisions: Annotated[
        bool,
        Field(
            description="Include the complete list of decisions in force for this project and Global, "
            "and this Change's own rules when you name its handle."
        ),
    ] = False,
) -> dict[str, Any]:
    """Show each Change's status line, next action and open question with its id, and the Changes page."""
    return _STATE["chat"].show_status(change, include_decisions=include_decisions)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def start_code_audit(
    note: Annotated[
        str,
        Field(
            description="Optional instructions for auditor and verifier, at most 2000 characters; audits never edit. "
            "May change scope, target or issue destination; name a destination literally as owner/name.",
            max_length=2000,
            examples=["Check only serve/delivery-next."],
        ),
    ] = "",
) -> dict[str, Any]:
    """Start this project's code audit; OwlBear developer chats use its fixed registered project.

    Returns the initial pinned commit and Maintenance address. Uses AI credits. Never drops unpublished results:
    finish or discard them on Maintenance first. A note may move the final audited commit.
    """
    return _STATE["chat"].start_code_audit(note)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def answer_question(  # noqa: PLR0913 - the answer, its class and a clarification's confirmed intent
    question: Annotated[str, Field(description="Question id from show_status", examples=["c1.q2"])],
    kind: Annotated[Literal["event", "clarification", "brief_change"], Field(description=answers.KIND)],
    option: Annotated[str, Field(description="Chosen option id, if any", examples=["o1"])] = "",
    text: Annotated[str, Field(description="The owner's answer in words", max_length=2000)] = "",
    statement: Annotated[str, Field(description=answers.STATEMENT, max_length=240)] = "",
    *,
    confirmed: Annotated[bool, Field(description=answers.CONFIRMED)] = False,
) -> dict[str, Any]:
    """Answer one worker question for the owner, classed; read a clarification back to him before you pass it.

    Recovery decisions are made in the Changes page.
    """
    said = {"kind": kind, "statement": statement, "confirmed": confirmed}
    return _STATE["chat"].answer_question(question, option, text, said)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def find_decisions(
    *,
    text: Annotated[str, Field(description="Words the title or statement holds; empty for all", max_length=200)] = "",
    where: Annotated[
        Literal["project", "global", "all", "owlbear"],
        Field(
            description="This workspace's own decisions (OwlBear's in OwlBear's workspace), Global ones, both, or "
            "OwlBear's own with Global"
        ),
    ] = "all",
    include_retired: Annotated[bool, Field(description="Also replaced, withdrawn and spent decisions")] = False,
) -> dict[str, Any]:
    """Find the decisions in force (and drafts) of this project and Global, with the revision a read-back names."""
    return _STATE["chat"].find_decisions(text, where, include_retired=include_retired)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=False, destructive_hint=False))
def lookup_decisions(question: Annotated[str, ASKED]) -> dict[str, Any]:
    """Ask which decisions govern a question; waits about 70 s.

    Gives the decisions, `failed`, or running: then call await_lookup with its lookup_id at once.
    """
    return lookup.agent_reply(_STATE["chat"].lookup_decisions(question, WAIT))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def await_lookup(
    lookup_id: Annotated[str, Field(description="The lookup_id lookup_decisions gave", max_length=64)],
) -> dict[str, Any]:
    """Wait about 70 s more for a lookup_decisions answer; it asks for nothing.

    While it says running, call it again at once.
    """
    return lookup.agent_reply(_STATE["chat"].await_lookup(lookup_id))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def judge_exceptions(
    path: Annotated[str, _d("path", exception_chat.Request)],
    base: Annotated[str, _d("base", exception_chat.Request)],
    proposed: Annotated[list[exception_chat.Proposed] | None, _d("proposed", exception_chat.Request)] = None,
) -> dict[str, Any]:
    """Judge committed added suppressions, or proposed ones as advice without recording them; waits about 70 s.

    Gives each place, verdict and reason, failed, or running with a run_id for await_exceptions.
    Ask the owner before adding a suppression, even when the judge accepts it.
    """
    items = [item.model_dump() for item in proposed] if proposed is not None else None
    return _STATE["chat"].judge_exceptions(path, base, items)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, destructive_hint=False))
def await_exceptions(
    run_id: Annotated[
        str,
        Field(
            description="The run_id judge_exceptions gave, 1-64 characters",
            min_length=1,
            max_length=64,
            examples=["a" * 32],
        ),
    ],
) -> dict[str, Any]:
    """Wait about 70 s more for a judgment; asks for nothing. While running, call again at once."""
    return _STATE["chat"].await_exceptions(run_id)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def record_decision(  # noqa: PLR0913 - the decision's fields
    *,
    title: Annotated[str, Field(description="Short name of the decision", max_length=200)],
    statement: Annotated[
        str,
        Field(
            description="Whole rule, at most two lines; keep explicit finite bounds here, not only in rationale",
            max_length=240,
            examples=["Until the migration is verified, keep the old format readable."],
        ),
    ],
    rationale: Annotated[
        str,
        Field(
            description="Why; leave unknown reasons out. Required when it replaces one: why the rule changes",
            max_length=4000,
        ),
    ] = "",
    topic: Annotated[str, Field(description="Topic it belongs to, if any", max_length=80)] = "",
    scope: Annotated[
        Literal["here", "global"],
        Field(description="here: this project (OwlBear's own in OwlBear's workspace); global: every project"),
    ] = "here",
    confirmed: Annotated[
        bool,
        Field(
            description="True only when the owner confirmed this statement in this chat after you read it back to "
            "him; it is then his decision, in force at once. False: a draft of intent you believe he holds, which he "
            "activates; never your own choice. Never "
            "pass his words."
        ),
    ] = False,
    origin: Annotated[
        Literal["decided", "approved"],
        Field(
            description="With confirmed=true: decided when he chose or stated it himself; approved only for an "
            "answer given before the Autonomous option existed. A pick of Autonomous is your choice: record nothing"
        ),
    ] = "decided",
    replaces: Annotated[brief_tools.Replacement | None, Field(description="The decision it replaces, if any")] = None,
) -> dict[str, Any]:
    """Record a decision the owner confirmed (in force at once), or draft one for him to activate.

    In a chat about this project, record lasting owner intent when he states or picks it; never your own choices.

    Record only owner intent that code, tests and instruction files cannot hold: direction, priorities, rules across
    areas. A built behaviour's record is its code; a rule about how agents work goes into its instruction file.
    Keep implementation-only details in work evidence; do not record an unchanged rule again merely because it was used.
    Preserve the owner's scope and mixed intent unless he confirms separation; if full binding cannot fit, ask.
    Continuing intent does not expire on implementation or merge.
    Read back free text and unclear answers at once; before the chat ends, run one closing check of everything you
    record. A replacement retires what it replaces; the reply shows its impact on existing work.
    """
    why = {"rationale": "", "reason": rationale} if replaces else {"rationale": rationale}  # a successor says why
    body = {"title": title, "topic": topic, "statement": statement, "scope": scope, "confirmed": confirmed}
    body |= why | {"origin": origin}
    if replaces:
        body |= {"replaces": replaces.decision, "revision": replaces.revision, "redecide": replaces.redecide}
        body |= {"effect": replaces.effect}
    return _STATE["chat"].propose(body)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=True))
def retire_decision(
    *,
    decision: Annotated[str, Field(description="Decision id from find_decisions")],
    revision: Annotated[str, Field(description="Its revision from find_decisions", pattern=r"^[0-9a-f]{64}$")],
    reason: Annotated[str, Field(description="Why it no longer applies", min_length=1, max_length=4000)],
    redecide: Annotated[bool, Field(description="True only when it is decided and the owner re-decided it")] = False,
    confirmed: Annotated[
        bool, Field(description="True only when the owner confirmed retiring it in this chat after you read it back")
    ] = False,
) -> dict[str, Any]:
    """Withdraw a decision or draft the owner confirmed retiring; it stays in history, hidden by default.

    The reply shows its impact on existing work.
    """
    path = f"/decisions/{urllib.parse.quote(decision, safe='')}/retire"
    body = {"revision": revision, "reason": reason, "redecide": redecide, "confirmed": confirmed}
    return _STATE["chat"].write(path, body)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=True))
def complete_decision(
    *,
    decision: Annotated[
        str,
        Field(
            description="ID of the in-force OwlBear project instruction: D- and its 26-character ULID",
            pattern=ID_PATTERN,
            examples=["D-00000000000000000000000000"],
        ),
    ],
    revision: Annotated[
        str,
        Field(description="Its current revision from find_decisions", pattern=r"^[0-9a-f]{64}$", examples=["0" * 64]),
    ],
    condition: Annotated[
        str,
        Field(
            description="Exact quote of its explicit finite end condition from the whole binding, not its rationale",
            min_length=1,
            max_length=4000,
            examples=["Once the acceptance report is published"],
        ),
    ],
    evidence: Annotated[
        str,
        Field(
            description="Proof that the end condition and every binding clause are fulfilled; no continuing intent "
            "may be lost. Give references, not credentials or the owner's words",
            min_length=1,
            max_length=4000,
            examples=["PR 123 and its acceptance report establish every required check"],
        ),
    ],
) -> dict[str, Any]:
    """Mark a wholly finite OwlBear project instruction spent under the lead's standing delegation.

    The lead judges finiteness and verifies the evidence; a quote match is not that judgement. Investigate uncertain
    facts and leave unclear, mixed or continuing rules in force. This is completion, not changed owner intent:
    no new confirmation or re-decision flags are needed. Retain history, verify publication and report afterward.
    Global, consumer-project and Change-owned decisions use their existing authority paths.
    """
    path = f"/decisions/{urllib.parse.quote(decision, safe='')}/complete"
    return _STATE["chat"].write(path, {"revision": revision, "condition": condition, "evidence": evidence})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def read_back_decision(
    *,
    decision: Annotated[str, Field(description="Decision id from find_decisions")],
    revision: Annotated[str, Field(description="Its revision from find_decisions")],
    confirmed: Annotated[
        bool,
        Field(
            description="True only when the owner confirmed the statement as it stands after you read it back to "
            "him. A different intent is no read-back: record it as a replacement with record_decision. Never "
            "pass his words."
        ),
    ] = False,
) -> dict[str, Any]:
    """Record that the owner confirmed a decision read back to him; a change of mind is a replacement, not this."""
    path = f"/decisions/{urllib.parse.quote(decision, safe='')}/read-back"
    return _STATE["chat"].write(path, {"revision": revision, "confirmed": confirmed})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def correct_decision_origin(
    *,
    decision: Annotated[str, Field(description="Decision id from find_decisions")],
    revision: Annotated[str, Field(description="Its revision from find_decisions", pattern=r"^[0-9a-f]{64}$")],
    origin: Annotated[
        Literal["approved", "autonomous"],
        Field(description="approved: he took an agent's recommendation as shown; autonomous: an agent's own choice"),
    ],
    reason: Annotated[
        str,
        Field(description="Why, in your words, never his: what he stated about where it came from", max_length=4000),
    ],
    confirmed: Annotated[
        bool,
        Field(description="True only when the owner confirmed this correction in this chat after you read it back"),
    ] = False,
) -> dict[str, Any]:
    """Lower a decision's origin the owner says he never decided; its statement and state stay, the reason is recorded.

    Only downward: decided, approved, autonomous. Making it his again is a replacement he confirms
    (record_decision with confirmed=true); a read-back keeps the origin.
    """
    path = f"/decisions/{urllib.parse.quote(decision, safe='')}/correct-origin"
    body = {"revision": revision, "origin": origin, "reason": reason, "confirmed": confirmed}
    return _STATE["chat"].write(path, body)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False))
def queue_read_back(
    decision: Annotated[str, Field(description="Decision id from find_decisions")],
    revision: Annotated[str, Field(description="The revision find_decisions showed for it", pattern=r"^[0-9a-f]{64}$")],
    why: Annotated[
        str,
        Field(
            description="What makes it worth asking again: the ambiguity, new evidence, conflict or changed "
            "consequences, in one or two sentences",
            min_length=1,
            max_length=600,
        ),
    ],
    kind: Annotated[
        Literal["safety", "blocked", "uncertain", "improvement"],
        Field(
            description="How urgent: safety (imminent safety or irreversible effects), blocked (work waits on it), "
            "uncertain (consequential uncertainty), improvement (can wait)"
        ),
    ],
) -> dict[str, Any]:
    """Queue a decision for the owner's read-back on the Decisions page; its origin, wording and state stay.

    Only on real ambiguity, new evidence, a conflict or changed consequences; never for consent he already gave.
    """
    path = f"/decisions/{urllib.parse.quote(decision, safe='')}/queue-read-back"
    return _STATE["chat"].write(path, {"why": why, "kind": kind, "revision": revision})


def main(argv: list[str] | None = None) -> None:
    """Serve the chat tools over stdio for the folder at ``--repo`` (default: the working directory)."""
    parser = argparse.ArgumentParser(prog="python -m owlbear_delivery_next mcp")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    _STATE["chat"] = workspace(parser.parse_args(argv).repo.resolve())
    serve_stdio(mcp)
