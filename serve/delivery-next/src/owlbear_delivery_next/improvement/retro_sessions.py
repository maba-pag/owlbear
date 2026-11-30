"""Change session ownership from exact worktrees and their replacement chains."""

from __future__ import annotations

from typing import Any


def change_sessions(
    lines: list[dict[str, Any]],
    place: str,
    *,
    project: str = "",
) -> list[str]:
    """Owned sessions in manifest-start order, including replacements."""
    places = {place, f"{place}.ro"} if place else set()
    starts = [d for d in lines if d.get("event") == "started"]

    def own(d: dict[str, Any]) -> bool:
        return (not project or d.get("project") in {None, "", project}) and (
            not d.get("worktree") or d["worktree"] in places
        )

    found = {d["session"] for d in starts if d.get("worktree") in places and own(d)}
    while more := {d["session"] for d in starts if d.get("replaces") in found and own(d)} - found:
        found.update(more)
    return list(dict.fromkeys(d["session"] for d in starts if d["session"] in found))
