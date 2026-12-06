"""The HTTP contract between OwlBear's host and its owlbear-delivery chat server.

The chat server may outlive the host it first called. It opens no Change state itself. Each request
names its contract in HEADER. The host serves only CHAT and refuses a different contract before any
route runs. Start a new Copilot-runtime chat or stop and start its owlbear-delivery server to use the
running host. Browser requests do not name a chat contract.

When a change is visible to the chat server, raise CHAT and replace the sole current contract fixture.
The contract endpoint also reports admit_by: the host refuses a decision save that starts past the
deadline in X-OwlBear-Admit-By.

The current tools, requests and replies are recorded in tests/fixtures/chat_contract_16.json.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from owlbear_delivery_next.local_system import codebase

CHAT = 16
SUPPORTED = frozenset({CHAT})
HEADER = "X-OwlBear-Chat"
USE = "X-OwlBear-Use"
CAPABILITY = "/api/next/chat/contract"
DECISIONS_UNREADABLE = "The decisions in force could not be read: "
UNSUPPORTED = (
    "OwlBear does not serve this chat's owlbear-delivery server (chat contract {sent}; it serves {served}): start a "
    f"new Copilot-runtime chat, or focus this chat and use {codebase.STOP_START}"
)


def refusal(sent: str) -> dict[str, object]:
    """The answer to a request whose contract this host does not serve."""
    served = ", ".join(str(n) for n in sorted(SUPPORTED))
    return {"detail": UNSUPPORTED.format(sent=sent or "none", served=served), "contract": "unsupported"}


def served(sent: str | None, use: str | None) -> bool:
    """Admit the current contract or an unmarked browser request."""
    return use != "chat" if sent is None else sent in {str(n) for n in SUPPORTED}


class HostFound(BaseModel):
    """What a chat reads of a host's ``host.json``: fields a later host adds never hide it from an older chat."""

    model_config = ConfigDict(extra="ignore")

    url: str
    token: str
    pid: int
    started_at: datetime
    ready: list[str] | None = None
    project: str = ""
