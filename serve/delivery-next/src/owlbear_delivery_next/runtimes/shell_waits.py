"""A step's shell waits stay under the prompt cache's lifetime.

The provider keeps a session's context in its prompt cache for five minutes after a model call; a model call that
comes later pays the whole context again at the write price. A shell call that asks to wait longer than ``LIMIT``
seconds waits ``LIMIT``; its command is never stopped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from copilot import PreToolUseHookOutput

LIMIT = 240  # seconds: a minute under the cache's five, which start with the model call before the wait
WAITS = {"bash": "initial_wait", "read_bash": "delay"}  # the runtime's shell tools and their wait argument
NOTE = (
    f"OwlBear lets one shell call wait at most {LIMIT} seconds and has shortened this wait: a model call that comes "
    "later than five minutes after the last one pays the session's whole context again. A command that is still "
    "running after the wait goes on; read it with read_bash."
)


def capped(data: Mapping[str, Any]) -> PreToolUseHookOutput | None:
    """The call's whole arguments with its wait set to ``LIMIT``, and the note; None unless it asks for more."""
    key = WAITS.get(data.get("toolName", ""))
    args = data.get("toolArgs") or {}
    wait = args.get(key) if key else None
    if not isinstance(wait, int | float) or wait <= LIMIT:
        return None
    return {"modifiedArgs": {**args, key: LIMIT}, "additionalContext": NOTE}  # the runtime takes the arguments whole
