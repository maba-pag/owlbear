"""Tool use across Changes (C-28): each run's Delivery tool tallies and wrong tool choices, from the spend ledger.

A run is measured when its end line carries both ``tools`` and ``wrong``: SDK runs from this release on. Runs known
only from the runtime's logs or imported records carry none, nor do runs before it, so only measured runs are counted
and the answer says since when. Tool use belongs to the run's main agent (its role at the start), never to a subagent.
"""

from __future__ import annotations

import threading
from typing import Any

from owlbear_delivery_next.change_contracts.tool_use import ToolUse
from owlbear_delivery_next.state_store import spend_ledger, spend_shares

_cache: dict[str, Any] = {"stamp": None, "runs": [], "changes": None}
_lock = threading.Lock()


def runs() -> list[dict[str, Any]]:
    """Every run the ledger holds, derived again only when a line was added."""
    stamp = spend_ledger.stamp()
    with _lock:
        if _cache["stamp"] != stamp:
            _cache["runs"], _cache["changes"] = spend_shares.runs(spend_ledger.lines()), None
            _cache["stamp"] = stamp
        return _cache["runs"]


def _measured(run: dict[str, Any]) -> bool:
    """A run Delivery's gate measured, counted once: its end carries ``tools`` and ``wrong``, it is no continuation."""
    return not run.get("continued") and "tools" in run and "wrong" in run


def by_change(found: list[dict[str, Any]]) -> dict[tuple[str, str], ToolUse]:
    """Each Change's tool use, by its clone's id and its slug: the measured runs' tallies and wrong choices summed.

    The clone's id is where the Change lives and never changes; its project's key changes with a rename.
    """
    out: dict[tuple[str, str], ToolUse] = {}
    for r in found:
        if not _measured(r) or not r.get("clone") or not r.get("change"):
            continue
        key = (str(r["clone"]), str(r["change"]))
        tools = {t: {k: int(v or 0) for k, v in (n or {}).items()} for t, n in (r.get("tools") or {}).items()}
        wrong = {k: int(n or 0) for k, n in (r.get("wrong") or {}).items()}
        out[key] = out.get(key, ToolUse()).plus(tools, wrong)
    return out


def of_change(clone: str, slug: str) -> ToolUse:
    """The tool use the ledger holds for one Change by clone and slug, stopped runs included."""
    found = runs()
    with _lock:
        if _cache["runs"] is found and _cache["changes"] is not None:
            return _cache["changes"].get((clone, slug), ToolUse())
    changes = by_change(found)
    with _lock:
        if _cache["runs"] is found:
            _cache["changes"] = changes
    return changes.get((clone, slug), ToolUse())
