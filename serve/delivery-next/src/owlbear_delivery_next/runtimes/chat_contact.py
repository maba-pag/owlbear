"""Exact contact with an existing editor chat."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.runtimes import ahp

if TYPE_CHECKING:
    from owlbear_delivery_next.runtimes.ahp import Transport

GONE = "VS Code's agent host is not running"
CHATS = "SELECT owner_session_uri, chat_uri, provider_data FROM chats_v2 WHERE tombstoned = 0 AND provider_data LIKE ?"


class ChatError(RuntimeError):
    """The chat to act on is not known for certain."""


def store() -> Path:
    """VS Code's agent-host database, opened read-only by the mapper."""
    return Path.home() / "Library/Application Support/Code/User/globalStorage/agent-host.db"


def chat_of(session: str, db: Path | None = None) -> tuple[str, str]:
    """The unique editor owner/chat naming the runtime session, never a title or latest-chat match."""
    path = db or store()
    with contextlib.closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)) as conn:
        rows = conn.execute(CHATS, (f"%{session}%",)).fetchall()
    found = {(owner, chat) for owner, chat, data in rows if _sdk(data) == session}
    if len(found) != 1:
        msg = f"no exact chat for session {session}: {len(found)} matches"
        raise ChatError(msg)
    return found.pop()


def default_sdk_session(owner: str, chat: str) -> str:
    """The runtime backing of the bound default chat, not the editor's own session id."""
    sid = owner.split(":/", 1)[-1]
    address = urlsplit(chat)
    key = address.netloc or address.path.removeprefix("/")
    with contextlib.closing(sqlite3.connect(f"file:{quote(str(store()))}?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT chat_uri, provider_data FROM chats_v2 WHERE tombstoned = 0 AND owner_session_uri IN (?, ?, ?)",
            (owner, f"copilotcli:/{sid}", f"ahp-session:/{sid}"),
        ).fetchall()
    matches = [_sdk(data) for uri, data in rows if uri == chat or (not address.netloc and urlsplit(uri).netloc == key)]
    if not matches:
        # The store may name the default chat by its role even when the host lists it by UUID.
        matches = [_sdk(data) for uri, data in rows if urlsplit(uri).netloc == "default"]
    if len(matches) != 1:
        msg = f"no exact runtime backing for editor chat {chat}: {len(matches)} matches"
        raise ChatError(msg)
    return str(uuid.UUID(matches[0]))


def _sdk(data: str | None) -> str:
    try:
        said = json.loads(data or "")
    except ValueError:
        return ""
    return str(said.get("sdkSessionId") or "") if isinstance(said, dict) else ""


def channel(conn: Transport, owner: str, chat: str, *, timeout: float = 60) -> str:
    """Resolve the database's chat URI to exactly the channel the host currently lists."""
    sid = owner.split(":/", 1)[-1]
    head = chat.removeprefix("ahp-chat://").split("/", 1)[0]
    items = conn.request("listSessions", {"channel": ahp.ROOT}, timeout=timeout).get("items") or []
    sessions = [s for s in items if s.get("resource", "").split(":/", 1)[-1] == sid]
    listed = [c.get("resource", "") for s in sessions for c in s.get("chats") or []]
    if head == "default":
        found = [c for c in listed if c.startswith("ahp-chat://default/")] or [
            d for s in sessions if (d := s.get("defaultChat")) and d in listed
        ]
    else:
        found = [c for c in listed if c in {chat, f"ahp-chat:/{head}"}]
    if len(found) != 1:
        msg = f"the agent host lists {len(found)} chats for {chat} of session {owner}, not one"
        raise ChatError(msg)
    return found[0]


def opened() -> Transport:
    """Connect only to a running host; never launch or sign in to the editor."""
    if (entry := ahp.endpoint()) is None:
        raise ahp.HostError(GONE)
    try:
        return ahp.connect(entry, f"owlbear-chat-{uuid.uuid4().hex[:8]}")
    except OSError as exc:
        msg = f"{GONE}: its published endpoint failed: {failure(exc)}"
        raise ahp.HostError(msg) from exc
