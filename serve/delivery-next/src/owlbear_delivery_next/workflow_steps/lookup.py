"""Read the complete in-force decision list for a chat or a Change worker."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from owlbear_decisions import Decision, Scope, State
from owlbear_delivery_next.change_contracts import pick_tools
from owlbear_delivery_next.change_contracts.decision_wording import problem, whole
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.settings.config import GlobalLayer, Layer, MachineLayer, resolve
from owlbear_delivery_next.state_store import decision_store
from owlbear_delivery_next.state_store.store import MACHINE_SETTINGS, StoreError, read_layer
from owlbear_delivery_next.workflow_steps import decisions_gate, sessions

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_decisions import Snapshot
    from owlbear_delivery_next.change_contracts import tools
    from owlbear_delivery_next.change_contracts.models import Change
    from owlbear_delivery_next.local_system.data_repo import DataRepo
    from owlbear_delivery_next.runtimes.session_result import Run
    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.state_store.store import Lock, Store

_log = logging.getLogger(__name__)
LABEL = "decision-lookup"
NO_SHARED = "no shared data repository is set up, so no decision could be read"
NONE = "no decision is in force"
UNRESOLVED = (
    "the scoped decision authority is conflicted or invalid; resolve the listed rules before relying on a lookup"
)
ENDED = "the step has ended"
BUSY = "another call is running; try again"


def authority(shared: DataRepo | None, project: str, c: Change | None) -> dict[str, Any]:
    """Read all in-force decisions for this scope, refusing unresolved authority; load errors propagate."""
    if shared is None:
        return {"failed": NO_SHARED}
    view = decision_store.load(shared, project)
    found = decisions_gate.in_force(view.snapshot, c)
    if blocked := unresolved(view.snapshot, found):
        return blocked
    if c is not None:
        found += own(c, project, found)
    return {"decisions": [row(d) for d in found]}


def _reply(shared: DataRepo | None, project: str, c: Change | None) -> dict[str, Any]:
    try:
        said = authority(shared, project, c)
    except (StoreError, OSError, ValueError) as exc:
        return {"failed": failure(exc)}
    if said.get("decisions") == []:
        said["note"] = NONE
    return said


def worker(store: Store, c: Change) -> dict[str, Any]:
    """Read the decisions in force for the Change, including its own decisions."""
    return _reply(store.shared, store.name, c)


def own(c: Change, project: str, found: list[Decision]) -> list[Decision]:
    """*c*'s approved brief decisions and those recorded during its work, each whole, once, when not on *found*.

    Its Change ones stay in it until archival; a clarification confirmed during the work is one of them (TD-461).
    """
    brief = c.brief.approved[-1] if c.brief.approved else c.brief
    at, stem = c.brief.approved_at or datetime.now(UTC), decisions_gate.stem(c) or c.slug
    fields = {"scope": Scope.CHANGE, "project": project, "change": stem, "state": State.IN_FORCE}
    shaped = [
        Decision(
            id=d.id, title=_one(d.question), topic=brief.title,
            statement=d.answer, origin=d.origin, actor="owner" if d.origin == "decided" else "shaper", created_at=at,
            **fields,
        )
        for d in brief.decisions
    ]  # fmt: skip
    later = [
        Decision(
            id=d.id, title=_one(d.title or d.text), topic=brief.title,
            statement=d.text, origin=d.origin, actor="owner" if d.origin == "decided" else "delivery",
            created_at=d.at, **fields,
        )
        for d in c.decisions
        if d.text.strip()
    ]  # fmt: skip
    held, kept = {d.id for d in found}, []
    for d in [*shaped, *later]:
        if d.id not in held:
            held.add(d.id)
            kept.append(d)
    return kept


def chat(shared: DataRepo | None, project: str) -> dict[str, Any]:
    """Read Global and project decisions in force; log a failed answer on the host."""
    said = _reply(shared, project, None)
    if "failed" in said:
        _log.warning("decision lookup failed: %s", said["failed"])
    return said


def machine(shared: DataRepo) -> Settings:
    """This machine's settings outside any project: its layer over the global one over the defaults."""
    glob = read_layer(shared.global_path, GlobalLayer)
    return resolve(glob, Layer(), read_layer(local_home.root() / MACHINE_SETTINGS, MachineLayer))


def unresolved(seen: Snapshot, found: list[Decision]) -> dict[str, Any] | None:
    """An unresolved scoped rule fails the whole lookup, even beside otherwise valid authority."""
    held = []
    for d in found:
        reasons = ["flagged conflict"] if d.conflict else []
        reasons += [f"{f.rule}: {f.message}" for f in seen.findings_for(d.id)]
        if why := problem(d):
            reasons.append(why)
        if seen.active(d.id) and not reasons:
            continue
        held.append(
            {
                "id": d.id,
                "title": d.title,
                "scope": str(d.scope),
                "reason": "; ".join(reasons) or "not semantically active",
            }
        )
    return {"failed": UNRESOLVED, "unresolved": held} if held else None


def row(d: Decision) -> dict[str, str]:
    """One whole decision for an agent-facing answer or supplied judging context."""
    return {"id": d.id, "title": d.title, "statement": whole(d), "scope": str(d.scope), "origin": str(d.origin)}


def agent_reply(answer: dict[str, Any]) -> dict[str, Any]:
    """The instructions' fallback calls this on the installed runtime: an older one's leaves out its picker's notes."""
    return answer


def _one(text: str) -> str:
    return " ".join(text.split())[:300]


class Asked:
    """Admit one helper call at a time; settlement closes admission and logs any finished runs."""

    def __init__(
        self,
        store: Store,
        lock: Lock,
        current: Callable[[], Change],
        *,
        answer: Callable[[], tuple[dict[str, Any], Run | None]] | None = None,
    ) -> None:
        """Bind the step's store and lock, and how to read the Change the runner holds now."""
        self.store, self.lock, self.current = store, lock, current
        self.answer = answer or (lambda: (worker(store, current()), None))
        self.label = LABEL
        self.turn, self.state = threading.Lock(), threading.Condition()
        self.open, self.admitted = True, 0
        self.runs: list[tuple[Run, str]] = []

    def __call__(self, _args: tools.Args) -> str:
        """The answer as JSON; whatever goes wrong is a failed lookup, never the step's end."""
        with self.state:
            if not self.open:
                return json.dumps({"failed": ENDED})
            if self.admitted:
                return json.dumps({"failed": BUSY})
            self.admitted += 1
        try:
            with self.turn:
                return json.dumps(self._answer())
        finally:
            with self.state:
                self.admitted -= 1
                self.state.notify_all()

    def _answer(self) -> dict[str, Any]:
        with self.state:
            if not self.open:  # the step settled while this call waited its turn
                return {"failed": ENDED}
        try:
            said, done = self.answer()
        except Exception as exc:  # noqa: BLE001 - a lookup that cannot run is failed, never "none apply"
            said, done = {"failed": failure(exc)}, None
        if "failed" in said:
            at = datetime.now(UTC).isoformat()
            self.store.log(self.lock, self.lock.slug, {"event": "lookup-failed", "at": at, "reason": said["failed"]})
        if done is not None:
            with self.state:
                self.runs.append((done, "failed" if "failed" in said else "ok"))
        return said

    def helper(self) -> tuple[tools.Spec, Callable[[tools.Args], str]]:
        """The lookup tool and its handler."""
        return pick_tools.LOOKUP, self

    def settled[T](self, step: Callable[[], T]) -> T:
        """Run *step*, then close admission, wait for admitted calls and log their runs on the current Change."""
        try:
            return step()
        finally:
            with self.state:
                self.open = False
                self.state.wait_for(lambda: self.admitted == 0)
                runs, self.runs = self.runs, []
            for done, end in runs:
                sessions.logged(self.store, self.lock, self.current(), done, {"kind": self.label, "exit": end})
