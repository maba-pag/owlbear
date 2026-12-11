"""Permission decisions for one step's worker session and their reasons (D4 §3.6, TD-82, TD-86).

Delivery does not read shell commands: a step's shell request is allowed, except in a confined step, which
runs no shell and writes only inside its folder (TD-194). A read-only step may not use the file-writing
tools; an MCP or memory request needs the role's agent file to name the tool; a custom tool must be one of
Delivery's own. A Change's read-only steps run in a worktree that Delivery resets before each session, and
a run that moved a ref or changed shared Git settings is void (``workflow_steps/disposable.py``,
``workflow_steps/sessions.py``); a write outside that worktree is not seen. A read-only session outside a
Change (the exception judge, the check finder) has its instructions and its tool list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from owlbear_delivery_next.change_contracts import tools

if TYPE_CHECKING:
    from pathlib import Path

    from copilot import PermissionRequest
    from copilot.session_events import PermissionRequestRead, PermissionRequestWrite


@dataclass(frozen=True)
class Policy:
    """One step's permission policy: its worktree, and whether the step may write (D4 §3.6)."""

    root: Path
    write: bool = True
    confined: bool = False  # writes only inside the root and no shell: an editor of third-party text (TD-194)


@dataclass(frozen=True)
class Request:
    """The parts of a permission request the policy judges."""

    kind: str
    paths: tuple[str, ...] = ()
    tool: str = ""
    server: str = ""  # an MCP request's server


def decide(
    policy: Policy,
    req: Request,
    offered: frozenset[str] = frozenset(),
    *,
    memory: bool = False,
) -> str | None:
    """Return None to allow, or the denial reason the agent and the activity log see.

    *offered* are the MCP tools the role's agent file names as server/tool, such as saving a memory (TD-70); the
    runtime names a request's tool server-tool. *memory* is the owner's Copilot Memory switch: with it on, a role
    whose agent file names store_memory or vote_memory may save or vote (D-01M69EQN3KZE2QSBPH1CMDFK22).
    """
    match req.kind:
        case "mcp" | "memory":
            return _offered(req, offered, memory=memory)
        case "custom-tool":
            return (
                None
                if req.tool in {*(s.name for s in tools.SPECS), tools.FIRST_LOOK, tools.SCAN_DESIGN, tools.LOOKUP}
                else f"tool {req.tool} is not allowed"
            )
        case "read" | "url":
            return None
        case "write":
            if not policy.write:
                reason = "writes are not allowed in this step"
            else:
                reason = _outside(policy, req) if policy.confined else None
            return reason
        case "shell":
            return "this step runs no shell commands" if policy.confined else None
        case _:
            return f"{req.kind} requests are not allowed in this step"


def _offered(req: Request, offered: frozenset[str], *, memory: bool) -> str | None:
    """An MCP server's tool, or with Copilot Memory on the runtime's memory tool, that the role's agent file names."""
    if req.kind == "mcp":
        named = f"{req.server}/{req.tool.removeprefix(f'{req.server}-')}" in offered
        return None if named else "mcp requests are not allowed in this step"
    if not memory:
        return "Copilot Memory is off for Delivery's sessions"
    return None if req.tool in offered else f"{req.tool or 'this memory request'} is not offered to this role"


def _outside(policy: Policy, req: Request) -> str | None:
    root = policy.root.resolve()
    if not req.paths:
        return "a write must name its file"
    for path in req.paths:
        if not (root / path).resolve().is_relative_to(root):
            return f"{path} is outside this step's folder; write only under {root}"
    return None


def view(r: PermissionRequest) -> Request:
    """Normalise one SDK permission request into a Request."""
    kind = getattr(r, "kind", type(r).__name__)
    if kind == "shell":
        return Request("shell")
    if kind in {"read", "write"}:
        file = cast("PermissionRequestRead | PermissionRequestWrite", r)
        path = file.resolved_path or getattr(file, "path", None) or getattr(file, "file_name", "")
        edits = getattr(file, "file_edits", None) or ()  # a move names a before and an after path
        moved = [side.path for e in edits for side in (e.before, e.after) if side is not None and side.path]
        return Request(kind, paths=tuple(dict.fromkeys([*([path] if path else []), *moved])))
    if kind == "memory":  # a Copilot Memory save or vote names its tool by its action
        action = getattr(r, "action", None)
        return Request(kind, tool=f"{getattr(action, 'value', action)}_memory" if action else "")
    return Request(kind, tool=getattr(r, "tool_name", ""), server=getattr(r, "server_name", ""))
