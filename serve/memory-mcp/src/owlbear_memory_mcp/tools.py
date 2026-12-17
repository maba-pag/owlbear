"""MCP tool implementations for markdown-backed memory entries."""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict, Unpack, cast

from mcp.server.mcpserver.exceptions import ToolError
from owlbear_memory import (
    ConcurrencyError,
    DuplicateEntryError,
    MemoryBusyError,
    MemoryCategory,
    MemoryEngine,
    MemoryEntry,
    MemoryState,
    NotFoundError,
    TransitionError,
    Where,
    has_seen_line,
    selection,
    storage,
    validate_scope_agents,
    writer_lock,
)
from owlbear_memory import (
    ValidationError as MemoryValidationError,
)
from owlbear_memory.errors import diagnostic, read_warning
from owlbear_memory.recommended import CURATOR_THRESHOLD, OUTSTANDING_BOOST, PREFLIGHT_CAP
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator

from owlbear_memory_mcp import receipts
from owlbear_memory_mcp.git import commit_batch, commit_move, cut_short, format_git_failure, repo_locked
from owlbear_memory_mcp.store import StoreError
from owlbear_memory_mcp.store import shared_root as machine_shared_root

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context

__all__ = [
    "approve_memory",
    "assess_memories",
    "commit_memory_batch",
    "curate_memory",
    "curation_threshold",
    "delete_memory",
    "list_memories",
    "make_global",
    "read_memory",
    "recall_memory",
    "save_memory",
]

GLOBAL = "memory"  # Global memory: the shared repository's own memory folder (TD-241)
FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")  # a project folder's name in the shared repository
CONFIG = "config.json"  # the global settings, which hold the curator's threshold (TD-400) and the memory values
_WITNESSES = frozenset({MemoryState.CURATED, MemoryState.APPROVED})  # entries whose scope vouches for a named agent
AssessmentTaskId = Annotated[StrictStr, Field(pattern=r"^[\x21-\x7e]{1,128}$")]


class ReadDiagnostics(TypedDict, total=False):
    """Optional internal collectors, never agent-facing tool arguments."""

    read_errors: dict[str, str]


class AssessmentItem(BaseModel):
    """Strict input shape for one revision-bound assessment."""

    model_config = ConfigDict(extra="forbid", strict=True)

    entry_id: StrictStr
    revision: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{16}$")]
    bucket: Literal["outstanding", "unremarkable", "didnt_use", "factually_wrong"]


class _AssessmentBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assessments: list[AssessmentItem] = Field(min_length=1)
    task_id: AssessmentTaskId

    @field_validator("task_id")
    @classmethod
    def _validate_task_id(cls, value: str) -> str:
        if any(not "!" <= character <= "~" for character in value):
            msg = "task_id must be 1-128 printable ASCII characters without whitespace"
            raise ValueError(msg)
        return value


_LOGGER = logging.getLogger(__name__)


def _engine_from_ctx(ctx: Context) -> MemoryEngine:
    try:
        return ctx.request_context.lifespan_context.engine
    except AttributeError as exc:
        msg = "memory engine is not available in MCP context"
        raise ToolError(msg) from exc


def _global_engine(ctx: Context) -> MemoryEngine | None:
    """Global memory's engine, opened once its folder exists: the owner's first Make global may create it later."""
    context = ctx.request_context.lifespan_context
    engine, folder = getattr(context, "global_engine", None), getattr(context, "global_dir", None)
    if engine is None and folder is not None and folder.is_dir():
        engine = context.global_engine = MemoryEngine(folder)
    return engine


def collect(engine: MemoryEngine, read_errors: dict[str, str] | None, where: str = "project") -> None:
    """Keep the loaded snapshot's safe errors, including the folder's reading context."""
    if read_errors is not None:
        read_errors.update({path: f"{where}: {detail}" for path, detail in engine.read_errors.items()})


def with_read_errors(data: dict[str, Any], read_errors: dict[str, str]) -> dict[str, Any]:
    """Leave healthy result shapes unchanged."""
    return data | {"read_errors": read_errors} if read_errors else data


def _readable(ctx: Context, *, read_errors: dict[str, str] | None = None) -> list[tuple[MemoryEntry, Where]]:
    """The store's entries, then Global memory's ones it does not hold: what agents read (TD-241)."""
    engine = _engine_from_ctx(ctx)
    entries = engine.get_entries()
    collect(engine, read_errors)
    shared = _global_engine(ctx)
    common = []
    if shared is not None:
        common = shared.get_entries()
        collect(shared, read_errors, "Global")
    return selection.readable(entries, common)


def _shared_root(ctx: Context) -> Path | None:
    """The shared repository whose project folder this server is bound to, beside its Global memory (TD-72, TD-241)."""
    common = getattr(ctx.request_context.lifespan_context, "global_dir", None)
    if common is None:
        return None
    root = _memory_dir_from_ctx(ctx).parent.parent
    return root if Path(common) == root / GLOBAL else None


def _global_values(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        msg = f"the global settings {path} can't be read, so no memory value is known: {type(exc).__name__}: {exc}"
        raise ToolError(msg) from exc
    if not isinstance(data, dict):
        msg = f"the global settings {path} must be a JSON object"
        raise ToolError(msg)
    return data


def _memory_values(ctx: Context, *names: str) -> dict[str, float]:
    """Resolve the current boost and read cap from Global or the recommendations."""
    try:
        root = _shared_root(ctx) or machine_shared_root()
    except StoreError as exc:
        raise ToolError(str(exc)) from exc
    path = root / CONFIG if root is not None else None
    block = _global_values(path).get("memory") if path is not None else None
    if block is not None and not isinstance(block, dict):
        msg = f"memory in {path} must be an object or null"
        raise ToolError(msg)
    values = {} if block is None else block
    boost, cap = values.get("outstanding_boost"), values.get("preflight_cap")
    if boost is not None and (
        isinstance(boost, bool) or not isinstance(boost, (int, float)) or not math.isfinite(boost) or boost < 0
    ):
        msg = f"memory.outstanding_boost in {path} must be a finite nonnegative number, got {boost!r}"
        raise ToolError(msg)
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
        msg = f"memory.preflight_cap in {path} must be a positive integer, got {cap!r}"
        raise ToolError(msg)
    effective = {
        "outstanding_boost": OUTSTANDING_BOOST if boost is None else boost,
        "preflight_cap": PREFLIGHT_CAP if cap is None else cap,
    }
    return {name: effective[name] for name in names}


def _in_folder(ctx: Context, folder: str | None) -> Context:
    """The context of another project folder of the shared repository, for the curator; the bound one for None."""
    if folder is None:
        return ctx
    root = _shared_root(ctx)
    if root is None:
        msg = "this memory server is bound to no shared repository: it works on its own folder only"
        raise ToolError(msg)
    if not FOLDER.fullmatch(folder) or folder == GLOBAL:
        msg = f"{folder!r} is no project folder of the shared repository; Global memory changes only by make_global"
        raise ToolError(msg)
    path = root / folder / "memory"
    real = path.resolve() if path.is_dir() and not (path.is_symlink() or path.parent.is_symlink()) else None
    if real is None or real.parent.parent != root.resolve() or real == (root / GLOBAL).resolve():
        msg = f"the shared repository has no memory folder for {folder}"  # links never lead to Global or elsewhere
        raise ToolError(msg)
    base = ctx.request_context.lifespan_context
    swapped = SimpleNamespace(
        engine=MemoryEngine(path), memory_dir=path, global_dir=base.global_dir,
        global_engine=getattr(base, "global_engine", None), agents=getattr(base, "agents", frozenset()),
    )  # fmt: skip
    return cast("Context", SimpleNamespace(request_context=SimpleNamespace(lifespan_context=swapped)))


def _memory_dir_from_ctx(ctx: Context) -> Path:
    try:
        memory_dir = ctx.request_context.lifespan_context.memory_dir
    except AttributeError as exc:
        msg = "memory directory is not available in MCP context"
        raise ToolError(msg) from exc
    if not isinstance(memory_dir, Path):
        msg = "memory directory is not available in MCP context"
        raise ToolError(msg)
    return memory_dir


def _validate_scope(agents: list[str]) -> None:
    """Validate nonblank named and universal scope values."""
    try:
        validate_scope_agents(agents)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _uncorroborated(
    ctx: Context, current: MemoryEntry, scope: list[str], *, read_errors: dict[str, str] | None = None
) -> list[str]:
    """Named members a pending entry's scope keeps, or a reviewed entry's scope adds, that nothing vouches for.

    A member is vouched for by the server's known agents or by another curated or approved entry, here or in Global
    memory, that has it in scope; provenance never vouches, and neither does a pending or exceptional entry.
    """
    named = {agent for agent in scope if agent != "*"}
    if current.state != MemoryState.PENDING:
        named -= set(current.scope_agents)
    if not named:
        return []
    known = getattr(ctx.request_context.lifespan_context, "agents", frozenset())
    vouched = {
        agent
        for entry, _ in _readable(ctx, read_errors=read_errors)
        if entry.state in _WITNESSES and entry.id != current.id
        for agent in entry.scope_agents
    }
    return sorted(named - known - vouched)


def _recognized_agent_names(entries: list[MemoryEntry]) -> list[str]:
    """Return sorted non-universal provenance and scope names on live memories."""
    return sorted(
        {
            name
            for entry in entries
            if entry.state != MemoryState.DELETED
            for name in [entry.source_agent, *entry.scope_agents]
            if name and name != "*"
        }
    )


def _recall_fallback(known_agents: list[str]) -> str:
    """Render the universal-only guidance for an unrecognized caller."""
    names = ", ".join(known_agents) or "none discovered"
    return (
        f"This recall_memory caller is not recognized from stored memory data. Known agents: {names}. "
        "It receives only memories scoped to all agents (*); recognition is relevance scoping, "
        "not write authorization."
    )


def _recall_block(entry: MemoryEntry) -> str:
    """Render one recall block with challenge context when required."""
    lines = [f"## {entry.title}", f"Entry ID: `{entry.id}`", f"Revision: `{entry.revision}`"]
    if entry.state == MemoryState.CONTESTED:
        lines.append("State: contested")
        lines.extend(f"Challenge task: `{challenge.task_id}`" for challenge in entry.challenges)
    lines.append(entry.content)
    return "\n".join(lines)


def _allowed_category_values() -> str:
    return ", ".join(str(category) for category in MemoryCategory)


def _allowed_state_values() -> str:
    return ", ".join(str(state) for state in MemoryState)


def _coerce_categories(
    categories: list[MemoryCategory | str] | None,
) -> list[MemoryCategory] | None:
    if categories is None:
        return None
    coerced: list[MemoryCategory] = []
    for category in categories:
        try:
            coerced.append(MemoryCategory(str(category)))
        except ValueError as exc:
            msg = f"Unknown category {category!r}. Use one of: {_allowed_category_values()}."
            raise ToolError(msg) from exc
    return coerced


def _coerce_states(states: list[MemoryState | str] | None) -> list[MemoryState] | None:
    if states is None:
        return None
    coerced: list[MemoryState] = []
    for state in states:
        try:
            coerced.append(MemoryState(str(state)))
        except ValueError as exc:
            msg = f"Unknown state {state!r}. Use one of: {_allowed_state_values()}."
            raise ToolError(msg) from exc
    return coerced


def _validate_limit(limit: int | None) -> int | None:
    if limit is not None and limit < 0:
        msg = "Limit must be zero or greater."
        raise ToolError(msg)
    return limit


def _challenges(entry: MemoryEntry) -> dict[str, object]:
    """The entry's challenge history, or nothing when no task has challenged it."""
    if not entry.challenges:
        return {}
    return {"challenges": [challenge.model_dump(mode="json") for challenge in entry.challenges]}


def _entry_to_dict(entry: MemoryEntry) -> dict[str, object]:
    return {
        "id": entry.id,
        "revision": entry.revision,
        "title": entry.title,
        "categories": [str(category) for category in entry.categories],
        "confidence": entry.confidence,
        "state": str(entry.state),
        "content": entry.content,
        "outstanding_count": entry.outstanding_count,
        "unremarkable_count": entry.unremarkable_count,
        "didnt_use_count": entry.didnt_use_count,
        "scope_agents": entry.scope_agents,
        "source_agent": entry.source_agent,
        "recommended": entry.recommended,
        "origin": entry.origin,
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
        "approved_at": entry.approved_at,
        **_challenges(entry),
    }


def _load_entry_or_raise(
    engine: MemoryEngine, entry_id: str, *, read_errors: dict[str, str] | None = None
) -> MemoryEntry:
    try:
        return engine.get_entry(entry_id)
    except NotFoundError as exc:
        errors: dict[str, str] = {}
        collect(engine, errors)
        msg = f"entry not found: {entry_id}"
        if warning := read_warning(errors):
            msg += f"\n{warning}"
        raise ToolError(msg) from exc
    finally:
        collect(engine, read_errors)


def _stale_revision_error(exc: ConcurrencyError) -> ToolError:
    return ToolError(f"Entry changed since it was read: {exc}. Re-read before retrying.")


def _metadata_dict(entry: MemoryEntry) -> dict[str, object]:
    data = _entry_to_dict(entry)
    data.pop("content", None)
    return data


def _state_rank_for_list(state: MemoryState) -> int:
    if state == MemoryState.PENDING:
        return 0
    if state in {MemoryState.CURATED, MemoryState.CONTESTED}:
        return 1
    if state == MemoryState.APPROVED:
        return 2
    return 3


def _teaching_validation_message(exc: ValidationError) -> str:
    for err in exc.errors():
        location = err.get("loc", ())
        field = str(location[-1]) if location else ""
        if field == "title":
            return "Title must be non-empty."
        if field == "content":
            return "Content exceeds 1024-character limit. Split into focused entries."
        if field == "confidence":
            return "Confidence must be between 0.7 and 1.0."
        if "categories" in location:
            return f"Provide at least one category from: {_allowed_category_values()}."
        if field == "source_agent":
            return "Source agent must be non-empty."
    return str(exc)


def _with_hint(data: dict[str, Any], hint: str) -> dict[str, Any]:
    return {**data, "hint": hint}


async def save_memory(  # noqa: PLR0913
    ctx: Context,
    *,
    title: str,
    content: str,
    categories: list[MemoryCategory | str],
    confidence: float,
    source_agent: str,
    where: Where,
) -> dict[str, Any]:
    """Save an evidenced lesson as pending and unscoped in the bound project."""
    if not has_seen_line(content):
        msg = (
            "content must end with a line `Seen: <place>` that names where you observed the fact: a "
            "file with a function, test or heading, or the command and its output. Nothing was saved."
        )
        raise ToolError(msg)
    engine = _engine_from_ctx(ctx)
    coerced_categories = _coerce_categories(categories)
    try:
        entry = engine.save(
            title=title,
            content=content.rstrip(),
            categories=coerced_categories,
            confidence=confidence,
            scope_agents=[],
            source_agent=source_agent,
            recommended=where,
        )
    except (DuplicateEntryError, ConcurrencyError) as exc:
        raise ToolError(str(exc)) from exc
    except ValidationError as exc:
        raise ToolError(_teaching_validation_message(exc)) from exc
    hint = (
        f"Saved as pending and unscoped in this project, recommended {where}. "
        "The memory curator decides its scope and assigns relevance before promotion."
    )
    read_errors: dict[str, str] = {}
    collect(engine, read_errors)
    return with_read_errors(_with_hint(_entry_to_dict(entry), hint), read_errors)


async def commit_memory_batch(ctx: Context, *, session_type: str, folder: str | None = None) -> dict[str, Any]:
    """Commit non-pending memory entries through the state-aware Git helper."""
    memory_dir = _memory_dir_from_ctx(_in_folder(ctx, folder))
    try:
        result = commit_batch(memory_dir, session_type=session_type)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except subprocess.CalledProcessError as exc:
        detail = format_git_failure(exc)
        _LOGGER.exception("Memory batch commit failed: %s", detail)
        msg = (
            f"memory batch commit failed: {detail}. "
            "Memory paths may remain staged after this failure; inspect Git staging before retrying."
        )
        raise ToolError(msg) from exc
    except OSError as exc:
        detail = diagnostic(exc)
        _LOGGER.exception("Memory batch commit failed: %s", detail)
        msg = f"memory batch commit failed: {detail}"
        raise ToolError(msg) from exc

    committed = result.commit_sha is not None
    hint = "Reviewed memory changes committed." if committed else "No memory changes to commit."
    deferred_deletions = list(result.deferred_deletions)
    if deferred_deletions:
        hint += " Curate the surviving pending entry before retrying the batch commit."
    return {
        "session_type": session_type,
        "commit_sha": result.commit_sha,
        "committed": committed,
        "deferred_deletions": deferred_deletions,
        "hint": hint,
    }


async def list_memories(
    ctx: Context,
    *,
    states: list[MemoryState | str] | None = None,
    categories: list[MemoryCategory | str] | None = None,
    scope_agents: list[str] | None = None,
    folder: str | None = None,
    **diagnostics: Unpack[ReadDiagnostics],
) -> list[dict[str, Any]]:
    """Return metadata-only entries with pending-first ordering."""
    read_errors = diagnostics.get("read_errors")
    ctx = _in_folder(ctx, folder)
    coerced_states = _coerce_states(states)
    coerced_categories = _coerce_categories(categories)
    allowed_states = (
        set(coerced_states)
        if coerced_states
        else {
            MemoryState.PENDING,
            MemoryState.CURATED,
            MemoryState.APPROVED,
            MemoryState.CONTESTED,
            MemoryState.DISPUTED,
            MemoryState.STALE,
        }
    )
    category_filter = set(coerced_categories or [])
    scope_filter = set(scope_agents or [])
    _validate_scope(list(scope_filter))

    entries = [
        (entry, where) for entry, where in _readable(ctx, read_errors=read_errors) if entry.state in allowed_states
    ]
    if category_filter:
        entries = [(entry, where) for entry, where in entries if category_filter.intersection(entry.categories)]
    if scope_filter:
        entries = [
            (entry, where)
            for entry, where in entries
            if entry.scope_agents
            and bool(scope_filter.intersection(set(entry.scope_agents)) or "*" in entry.scope_agents)
        ]

    entries.sort(
        key=lambda pair: (
            _state_rank_for_list(pair[0].state),
            pair[0].created_at,
            pair[0].id,
        )
    )
    return [_metadata_dict(entry) | {"where": where} for entry, where in entries]


async def read_memory(ctx: Context, *, entry_id: str, folder: str | None = None) -> dict[str, Any]:
    """Return a full entry by ID, excluding deleted state."""
    ctx = _in_folder(ctx, folder)
    engine = _engine_from_ctx(ctx)
    shared = _global_engine(ctx)
    read_errors: dict[str, str] = {}
    for candidate, source, label in ((engine, "project", "project"), (shared, "global", "Global")):
        if candidate is None:
            continue
        try:
            entry, where = candidate.get_entry(entry_id), source
        except NotFoundError:
            continue
        finally:
            collect(candidate, read_errors, label)
        break
    else:
        msg = f"entry not found: {entry_id}"
        if warning := read_warning(read_errors):
            msg += f"\n{warning}"
        raise ToolError(msg)
    if entry.state == MemoryState.DELETED:
        msg = f"entry is deleted: {entry_id}"
        raise ToolError(msg)
    return with_read_errors(_entry_to_dict(entry) | {"where": where}, read_errors)


async def recall_memory(
    ctx: Context,
    *,
    agent: str | int | None,
    categories: list[MemoryCategory | str] | None = None,
    limit: int | None = None,
    ids: list[str] | None = None,
) -> str:
    """List a caller's eligible lessons or read selected lessons from that same list."""
    category_filter = set(_coerce_categories(categories) or []) if ids is None else set()
    values = _memory_values(ctx, "outstanding_boost", "preflight_cap")
    capped_limit = _validate_limit(limit) if ids is None else None
    read_errors: dict[str, str] = {}
    readable = _readable(ctx, read_errors=read_errors)
    known_agents = _recognized_agent_names([entry for entry, _ in readable])
    named = getattr(ctx.request_context.lifespan_context, "agents", frozenset())
    recognised = isinstance(agent, str) and bool(agent.strip()) and agent != "*"
    caller = agent if recognised and (agent in named or agent in known_agents) else None
    ranked = selection.ranked(readable, caller, outstanding_boost=values["outstanding_boost"])
    parts = [_recall_fallback(known_agents)] if caller is None else []
    if ids is not None:
        parts.extend(_recall_ids(ranked, ids))
    else:
        lines = selection.lines(ranked)
        visible = [
            lines[c.entry.id] for c in ranked if not category_filter or category_filter.intersection(c.entry.categories)
        ]
        if visible := visible[:capped_limit]:
            parts.append("\n".join([selection.instruction(int(values["preflight_cap"]), caller), *visible]))
    parts.append(read_warning(read_errors))
    return "\n\n".join(part for part in parts if part)


def _recall_ids(ranked: list[selection.Candidate], ids: list[str]) -> list[str]:
    found: set[str] = set()
    notes: list[str] = []
    for prefix in ids:
        if len(prefix) < selection.PREFIX_LENGTH:
            notes.append(f"{prefix!r}: use an ID or prefix of at least {selection.PREFIX_LENGTH} characters.")
            continue
        matches = [c.entry.id for c in ranked if c.entry.id.startswith(prefix)]
        if len(matches) == 1:
            found.add(matches[0])
        elif matches:
            notes.append(f"{prefix!r}: matches more than one lesson on your list.")
        else:
            notes.append(f"{prefix!r}: matches no lesson on your list.")
    return [_recall_block(c.entry) for c in ranked if c.entry.id in found] + (["\n".join(notes)] if notes else [])


async def _update_entry(  # noqa: C901, PLR0912, PLR0913
    ctx: Context,
    *,
    current: MemoryEntry,
    revision: str,
    title: str | None = None,
    content: str | None = None,
    categories: list[MemoryCategory | str] | None = None,
    confidence: float | None = None,
    scope_agents: list[str] | None = None,
    read_errors: dict[str, str],
) -> dict[str, Any]:
    """Update mutable fields on an existing entry.

    Auto-promotes pending→curated when ``scope_agents`` are provided and
    auto-downgrades approved→curated.
    """
    engine = _engine_from_ctx(ctx)
    coerced_categories = _coerce_categories(categories)

    if current.state == MemoryState.DELETED:
        msg = "update_entry cannot modify deleted entries"
        raise ToolError(msg)
    if current.state in {MemoryState.CONTESTED, MemoryState.DISPUTED, MemoryState.STALE}:
        msg = f"update_entry cannot modify exceptional entry in state {current.state}"
        raise ToolError(msg)

    next_scope_agents = current.scope_agents if scope_agents is None else scope_agents
    if scope_agents is not None:
        _validate_scope(scope_agents)
    if current.state == MemoryState.PENDING and not next_scope_agents:
        msg = "scope_agents are required when curating pending entries"
        raise ToolError(msg)
    if current.state != MemoryState.PENDING and scope_agents is not None and not scope_agents:
        msg = "scope_agents cannot be blanked on curated or approved entries"
        raise ToolError(msg)
    if missing := _uncorroborated(ctx, current, next_scope_agents, read_errors=read_errors):
        names = ", ".join(repr(agent) for agent in missing)
        msg = (
            f"No agent this memory server knows and no other curated or approved entry here or in Global memory has "
            f"{names} in scope; scope the entry to known agents or '*', or skip it. Nothing was changed."
        )
        if warning := read_warning(read_errors):
            msg += f"\n{warning}"
        raise ToolError(msg)

    payload: dict[str, Any] = {}
    if title is not None:
        payload["title"] = title
    if content is not None:
        payload["content"] = content
    if categories is not None:
        payload["categories"] = coerced_categories
    if confidence is not None:
        payload["confidence"] = confidence
    if scope_agents is not None:
        payload["scope_agents"] = scope_agents
    if current.state == MemoryState.PENDING and "scope_agents" not in payload:
        payload["scope_agents"] = next_scope_agents

    try:
        updated = engine.edit(
            current.id,
            payload,
            expected_revision=revision,
        )
    except MemoryBusyError as exc:
        raise ToolError(str(exc)) from exc
    except ConcurrencyError as exc:
        raise _stale_revision_error(exc) from exc
    except (TransitionError, NotFoundError, DuplicateEntryError) as exc:
        raise ToolError(str(exc)) from exc
    except ValidationError as exc:
        raise ToolError(_teaching_validation_message(exc)) from exc
    collect(engine, read_errors)
    return with_read_errors(_entry_to_dict(updated), read_errors)


async def _delete_entry(ctx: Context, *, entry_id: str, revision: str, read_errors: dict[str, str]) -> dict[str, Any]:
    """Delete an entry.

    Pending entries are hard-deleted from disk; curated and approved entries
    are soft-deleted to deleted state.
    """
    engine = _engine_from_ctx(ctx)
    current = _load_entry_or_raise(engine, entry_id, read_errors=read_errors)

    if current.state == MemoryState.DELETED:
        msg = "delete_memory cannot delete an entry that is already deleted"
        raise ToolError(msg)

    try:
        deleted = engine.delete(current.id, expected_revision=revision)
    except MemoryBusyError as exc:
        raise ToolError(str(exc)) from exc
    except ConcurrencyError as exc:
        raise _stale_revision_error(exc) from exc
    except (TransitionError, NotFoundError, DuplicateEntryError) as exc:
        raise ToolError(str(exc)) from exc

    if current.state == MemoryState.PENDING:
        deleted = current.model_copy(
            update={
                "state": MemoryState.DELETED,
            }
        )

    collect(engine, read_errors)
    return with_read_errors(_entry_to_dict(deleted), read_errors)


async def curate_memory(  # noqa: PLR0913
    ctx: Context,
    *,
    entry_id: str,
    revision: str,
    title: str | None = None,
    content: str | None = None,
    categories: list[MemoryCategory | str] | None = None,
    confidence: float | None = None,
    scope_agents: list[str] | None = None,
    folder: str | None = None,
) -> dict[str, Any]:
    """Curate entries using code-managed lifecycle transitions."""
    ctx = _in_folder(ctx, folder)
    engine = _engine_from_ctx(ctx)
    read_errors: dict[str, str] = {}
    current = _load_entry_or_raise(engine, entry_id, read_errors=read_errors)
    updated = await _update_entry(
        ctx,
        current=current,
        revision=revision,
        title=title,
        content=content,
        categories=categories,
        confidence=confidence,
        scope_agents=scope_agents,
        read_errors=read_errors,
    )
    if current.state == MemoryState.PENDING and updated["state"] == str(MemoryState.CURATED):
        hint = "Promoted from pending to curated with explicit scope."
    elif current.state == MemoryState.APPROVED and updated["state"] == str(MemoryState.CURATED):
        hint = "Downgraded from approved to curated; re-approve after review."
    else:
        hint = "Curated entry updated."
    return _with_hint(updated, hint)


async def delete_memory(ctx: Context, *, entry_id: str, revision: str, folder: str | None = None) -> dict[str, Any]:
    """Compatibility alias for delete semantics."""
    ctx = _in_folder(ctx, folder)
    engine = _engine_from_ctx(ctx)
    read_errors: dict[str, str] = {}
    current = _load_entry_or_raise(engine, entry_id, read_errors=read_errors)
    deleted = await _delete_entry(ctx, entry_id=entry_id, revision=revision, read_errors=read_errors)
    if current.state == MemoryState.PENDING:
        hint = "Hard-delete applied: pending entry removed and never committed."
    else:
        hint = "Soft-delete applied: entry retained for audit history."
    return _with_hint(deleted, hint)


async def _approve_entry(ctx: Context, *, entry_id: str, revision: str) -> dict[str, Any]:
    """Promote a curated entry to approved."""
    engine = _engine_from_ctx(ctx)
    read_errors: dict[str, str] = {}
    current = _load_entry_or_raise(engine, entry_id, read_errors=read_errors)

    try:
        updated = engine.approve(current.id, expected_revision=revision)
    except MemoryBusyError as exc:
        raise ToolError(str(exc)) from exc
    except ConcurrencyError as exc:
        raise _stale_revision_error(exc) from exc
    except (TransitionError, NotFoundError, DuplicateEntryError) as exc:
        raise ToolError(str(exc)) from exc

    collect(engine, read_errors)
    return with_read_errors(_entry_to_dict(updated), read_errors)


async def approve_memory(ctx: Context, *, entry_id: str, revision: str) -> dict[str, Any]:
    """Compatibility alias for approving curated memory entries."""
    approved = await _approve_entry(ctx, entry_id=entry_id, revision=revision)
    return _with_hint(approved, "Entry approved. Now visible to scoped agents.")


async def assess_memories(
    ctx: Context,
    *,
    assessments: list[AssessmentItem],
    task_id: str,
) -> dict[str, Any]:
    """Apply each assessment as the bound voter or, in a chat, the supplied task ID."""
    try:
        batch = _AssessmentBatch.model_validate({"assessments": assessments, "task_id": task_id})
    except ValidationError as exc:
        msg = (
            "Invalid assessment batch. Each item requires entry_id, revision, and a supported bucket "
            "(outstanding, unremarkable, didnt_use, factually_wrong); "
            "task_id must be 1-128 printable ASCII characters without whitespace."
        )
        raise ToolError(msg) from exc

    engine = _engine_from_ctx(ctx)
    voter = getattr(ctx.request_context.lifespan_context, "voter", "") or batch.task_id
    results: list[dict[str, object]] = []
    root = _shared_root(ctx)
    ids = [assessment.entry_id for assessment in batch.assessments]
    read_errors: dict[str, str] = {}
    with receipts.committed(root, _memory_dir_from_ctx(ctx) if root else None, ids, voter, read_errors=read_errors):
        for assessment in batch.assessments:
            entry_id = assessment.entry_id
            bucket = assessment.bucket
            try:
                if bucket == "factually_wrong":
                    outcome = engine.record_factually_wrong(
                        entry_id,
                        voter,
                        expected_revision=assessment.revision,
                    )
                else:
                    outcome = engine.record_assessment(
                        entry_id,
                        bucket,
                        task_id=voter,
                        expected_revision=assessment.revision,
                    )
                results.append(
                    {
                        "entry_id": entry_id,
                        "success": True,
                        "already_applied": outcome.already_applied,
                        "recorded_bucket": outcome.recorded_bucket,
                        **({"state": str(outcome.entry.state)} if outcome.entry.challenges else {}),
                        **_challenges(outcome.entry),
                    }
                )
            except NotFoundError as exc:
                error = _missing_assessment(ctx, entry_id) or str(exc)
                results.append({"entry_id": entry_id, "success": False, "error": error})
            except (
                TransitionError,
                ConcurrencyError,
                DuplicateEntryError,
                MemoryValidationError,
                ValidationError,
            ) as exc:
                results.append({"entry_id": entry_id, "success": False, "error": str(exc)})
            finally:
                collect(engine, read_errors)

    return with_read_errors({"results": results}, read_errors)


def _missing_assessment(ctx: Context, entry_id: str) -> str:
    """Explain a project-store miss when Global memory holds the lesson."""
    if shared := _global_engine(ctx):
        try:
            shared.get_entry(entry_id)
        except NotFoundError:
            pass
        else:
            return "A Global lesson takes no vote from a project's session. This vote was not counted."
    return ""


def _unmoved(root: Path, entry_id: str) -> None:
    """Refuse a move while Delivery's apply of a curation run is cut short: its record names the entries in place."""
    if why := cut_short(root):
        msg = f"{entry_id} stays: {why}"
        raise ToolError(msg)


def _global_candidate(
    source: Path, target: Path, entry_id: str, revision: str, read_errors: dict[str, str]
) -> tuple[Path, MemoryEntry, Path]:
    source_errors: dict[str, str] = {}
    found = [
        (p, e)
        for p in sorted(source.glob("*.md"))
        if (e := storage.read_entry(p, read_errors=source_errors)) and e.id == entry_id
    ]
    read_errors.update({p: f"project: {detail}" for p, detail in source_errors.items()})
    if len(found) != 1:
        msg = f"entry not found: {entry_id}"
        raise ToolError(msg)
    path, entry = found[0]
    if entry.revision != revision:
        msg = f"Entry changed since it was read: {entry_id}. Re-read before retrying."
        raise ToolError(msg)
    if entry.state not in {MemoryState.CURATED, MemoryState.APPROVED}:  # the owner resolves the others first
        msg = f"{entry.title} is {entry.state}: only a curated or approved entry goes global"
        raise ToolError(msg)
    moved = target / path.name
    target_errors: dict[str, str] = {}
    duplicate = moved.exists() or any(
        getattr(storage.read_entry(p, read_errors=target_errors), "id", "") == entry_id for p in target.glob("*.md")
    )
    read_errors.update({p: f"Global: {detail}" for p, detail in target_errors.items()})
    if duplicate:
        msg = f"Global memory holds {entry.title} already"
        raise ToolError(msg)
    return path, entry, moved


async def make_global(ctx: Context, *, entry_id: str, revision: str, folder: str | None = None) -> dict[str, Any]:
    """Move one entry of a project's memory into Global, recording the project (TD-292), and commit both paths."""
    ctx = _in_folder(ctx, folder)
    root = _shared_root(ctx)
    if root is None:
        msg = "this memory server is bound to no shared repository, so it has no Global memory"
        raise ToolError(msg)
    source, target = _memory_dir_from_ctx(ctx), root / GLOBAL
    project = source.parent.name
    if target.is_symlink() or (target.exists() and target.resolve().parent != root.resolve()):
        msg = "Global memory is a link out of the shared repository: nothing moves"
        raise ToolError(msg)
    target.mkdir(exist_ok=True)
    read_errors: dict[str, str] = {}
    try:
        with repo_locked(root), writer_lock(source), writer_lock(target):  # the repository lock first, as the page
            _unmoved(root, entry_id)
            path, entry, moved = _global_candidate(source, target, entry_id, revision, read_errors)
            moving = entry.model_copy(update={"origin": project})
            storage.write_entry(path, moving, memory_dir=source)  # rewritten in place, then moved whole
            try:
                path.replace(moved)
            except OSError as exc:
                storage.write_entry(path, entry, memory_dir=source)  # as it was, so it can be tried again
                msg = f"{entry.title} could not move: {exc.strerror or exc}; try again"
                raise ToolError(msg) from exc
            try:
                # Not the Memory page's "memory <project>: " subject: Maintenance reads that as the owner's action.
                sha = commit_move([path, moved], f"chore: memory make global {entry.title} from {project} (memory-mcp)")
            except subprocess.CalledProcessError as exc:
                moved.replace(path)
                storage.write_entry(path, entry, memory_dir=source)  # back where it was, so it can be tried again
                msg = f"{entry.title} stays in {project}: the commit failed: {format_git_failure(exc)}"
                raise ToolError(msg) from exc
    except (ToolError, MemoryBusyError, TimeoutError) as exc:
        msg = str(exc)
        if warning := read_warning(read_errors):
            msg += f"\n{warning}"
        raise ToolError(msg) from exc
    hint = f"Moved into Global memory and committed; the owner can move it back to {project} on the Memory page."
    return with_read_errors(_with_hint(_entry_to_dict(moving) | {"commit_sha": sha}, hint), read_errors)


async def curation_threshold(ctx: Context) -> dict[str, Any]:
    """The curator's confidence threshold in percent from Global or the recommendation."""
    root = _shared_root(ctx)
    if root is None:
        return {"threshold": CURATOR_THRESHOLD, "source": "recommended"}
    path = root / CONFIG
    try:
        value = _global_values(path).get("curator_threshold")
    except ToolError as exc:
        return {"threshold": None, "source": "error", "error": str(exc)}
    if value is None:
        return {"threshold": CURATOR_THRESHOLD, "source": "recommended"}
    if isinstance(value, int) and not isinstance(value, bool) and 50 <= value <= 100:  # noqa: PLR2004
        return {"threshold": value, "source": "global"}
    return {
        "threshold": None,
        "source": "error",
        "error": f"curator_threshold in {path} must be an integer from 50 to 100, got {value!r}",
    }
