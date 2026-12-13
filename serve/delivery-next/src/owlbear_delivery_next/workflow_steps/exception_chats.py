"""Committed-only chat judging and ephemeral, read-by-id runs, separate from every Change's authority."""

from __future__ import annotations

import subprocess
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from owlbear_quality import ledger
from owlbear_quality.inspect import added

from owlbear_delivery_next.change_flow import quality, worktree
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.state_store import spend_ledger
from owlbear_delivery_next.state_store.store import StoreError
from owlbear_delivery_next.workflow_steps import exceptions

if TYPE_CHECKING:
    from owlbear_delivery_next.change_contracts.exception_chat import Request
    from owlbear_delivery_next.state_store.store import Store


SLOT_WAIT = 5.0
KEPT = 16


def answer(store: Store, request: Request) -> dict[str, Any]:
    """Judge added committed copies for this checkout and branch, or proposed code without recording it."""
    root = Path(request.path).resolve()
    if Path(worktree.git(root, "rev-parse", "--show-toplevel").strip()).resolve() != root:
        return {"failed": "path: use the checkout root, not a subdirectory"}
    head = worktree.head(root)
    branch = worktree.git(root, "symbolic-ref", "--quiet", "--short", "HEAD").strip()
    ref = worktree.git(root, "rev-parse", "--verify", "--end-of-options", request.base + "^{commit}").strip()
    base = worktree.git(root, "merge-base", ref, head).strip()
    scope = f"chat:{root}:{branch}"
    context = exceptions.chat_authority(store) | {"for": scope, "commit": head}
    if "failed" in context:
        return context
    context["advice"] = request.proposed is not None
    items = _proposed(request) if request.proposed is not None else _added(store, root, base, head, scope)
    verdicts = []
    where = spend_ledger.Where.of(store, job="chat exception judgment")
    for start in range(0, len(items), exceptions.LIMIT):
        said, _ = exceptions.judge(store, root, items[start : start + exceptions.LIMIT], where, context)
        if "failed" in said:
            return said
        verdicts += said["verdicts"]
    reply: dict[str, Any] = {"verdicts": verdicts}
    if worktree.git(root, "status", "--porcelain").strip():
        reply["note"] = (
            "The checkout is dirty. Added suppressions are read from commits only; proposals read current code."
        )
    if request.proposed is not None:
        reply["advice"] = "Advice only; nothing was recorded. Ask the owner before adding a suppression."
    return reply


def _added(store: Store, root: Path, base: str, head: str, scope: str) -> list[dict]:
    items = []
    for addition in added(quality.git, root, base, head):
        previous = ledger.counting(store.root, addition.identity, scope=scope)
        for n, place in enumerate(addition.places[: addition.count]):
            items.append(
                {
                    "identity": addition.identity,
                    "place": f"{place.path}:{place.line}",
                    "directive": place.directive,
                    "code": place.code,
                    "replaces": [previous[n]["index"]] if n < len(previous) else [],
                }
            )
    return items


def _proposed(request: Request) -> list[dict]:
    """The chat's proposals as it sent them; the judge reads the named lines itself in repo/."""
    return [
        {
            "identity": f"proposed-{n}",
            "place": f"{item.file}:{item.line}",
            "directive": item.directive,
            "reason": item.reason,
        }
        for n, item in enumerate(request.proposed or [])
    ]


class Runs:
    """Admit one exception request at a time and keep the latest answers until the host restarts."""

    def __init__(self, store: Store) -> None:
        """Bind host-owned storage; requests cannot name a Change's ledger scope."""
        self.store = store
        self.slot = threading.BoundedSemaphore(1)  # a different thread can finish the run
        self.lock = threading.Lock()
        self.answers: dict[str, dict[str, Any] | None] = {}

    def start(self) -> str | None:
        """Hold the slot and return a new run's id, or None if the slot stays busy."""
        if not self.slot.acquire(timeout=SLOT_WAIT):
            return None
        run_id = uuid.uuid4().hex
        with self.lock:
            self.answers[run_id] = None
        return run_id

    def read(self, run_id: str) -> dict[str, Any] | None:
        """Report the run's state and answer, or None if the host does not hold it."""
        with self.lock:
            if run_id not in self.answers:
                return None
            said = self.answers[run_id]
        return {"running": True} if said is None else {"running": False, "answer": said}

    def finish(self, run_id: str, request: Request) -> None:
        """Keep the complete failure as an answer too, then release the host's running slot."""
        try:
            said = answer(self.store, request)
        except (OSError, ValueError, RuntimeError, StoreError, subprocess.SubprocessError) as exc:
            said = {"failed": failure(exc)}
        except BaseException as exc:
            said = {"failed": failure(exc)}
            raise
        finally:
            with self.lock:
                self.answers[run_id] = said
                for key in list(self.answers)[:-KEPT]:
                    del self.answers[key]
            self.slot.release()
