"""The one status line, next action and next actor of a Change (D3 §3.4)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_contracts.failures import QUOTA, USAGE, WRONG_MODEL
from owlbear_delivery_next.change_contracts.merge_records import QUEUE_UNSEEN
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, StepKind, Waiting
from owlbear_delivery_next.change_flow import brief_starts, loop, shaping_capture, step_stages
from owlbear_delivery_next.change_flow.brief_rounds import MODES, clean
from owlbear_delivery_next.change_flow.budgets import EPISODE_QUIET, RETRY_LIMIT, WRONG_MODEL_LIMIT, episode
from owlbear_delivery_next.change_flow.loop import CONSENT
from owlbear_delivery_next.local_system.mask import redact

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from owlbear_delivery_next.change_contracts.models import Actor, Change, Outcome, Stop

_AGENT, _ENGINE = timedelta(minutes=10), timedelta(minutes=2)
QUIET: dict[StepKind, timedelta] = {
    StepKind.SHAPE: _AGENT,
    StepKind.PLAN: _AGENT,
    StepKind.BUILD: _AGENT,
    StepKind.REVIEW: _AGENT,
    StepKind.CHECK: _AGENT,
    StepKind.PUBLISH: _ENGINE,
    StepKind.FOLLOW: _ENGINE,
    StepKind.MERGE: _ENGINE,
    StepKind.CLEANUP: _ENGINE,
}  # a pending wait has no runner, so it is never quiet
# The card's words for a logged event match the activity log's (web/pages/changes/activity.mjs), in lower case.
_STEP_SAID = {
    "shape": "shaping", "plan": "planning", "build": "building", "review": "review",
    "publish": "publishing", "follow": "following the pull request",
    "check": "check preparation", "merge": "merge", "cleanup": "clean-up",
}  # fmt: skip
_EXIT_SAID = {
    "done": "finished", "retry": "will try again", "ask": "asks you", "back": "went back", "stop": "stopped",
    "pending": "waiting",
}  # fmt: skip
TOOL_SAID = {
    "submit_result": "submitted its result", "ask_question": "asked a question",
    "report_wrong_premise": "reported a wrong premise", "report_missing_tool": "reported a missing tool",
    "lookup_decisions": "looked up decisions", "submit_first_look": "submitted its first look",
    "scan_design": "scanned the design",
}  # fmt: skip


def _tool_said(tool: object) -> str:
    return TOOL_SAID.get(str(tool), f"called {tool}")


_SAID: dict[str, Callable[[dict[str, Any]], str]] = {
    "tool": lambda e: _tool_said(e.get("tool")) + ("" if e.get("accepted", True) else " (refused)"),
    "denied": lambda e: f'denied "{redact(str((e.get("request") or [""])[0]))[:60]}"',
    "warned": lambda e: f'warned "{redact(str((e.get("request") or [""])[0]))[:60]}"',
    "session": lambda e: "session resumed" if e.get("resumed") else "session started",
    "step": lambda e: (
        f"{_STEP_SAID.get(str(e.get('kind')), str(e.get('kind')).replace('-', ' '))} "
        + _EXIT_SAID.get(str(e.get("exit")), "ended")
    ),
    "pids": lambda _e: "started a process",
    "force-stop": lambda _e: "stopped the session",
    "wave": lambda _e: "started judges",
    "answer": lambda e: f"answered {e.get('question')}: {str(e.get('class')).replace('_', ' ')}",  # TD-461
    "ended": lambda _e: "session ended",
    "runner-failed": lambda _e: "the runner failed",
}
_WHO = {
    Waiting.CI: "CI",
    Waiting.CHECK_START: "CI to start",
    Waiting.OWNER_ACTION: "your action in GitHub",
    Waiting.GITHUB: "GitHub",
}
APPROVE = "Approve brief"  # the wait to approve a challenged brief version
CONTINUE = "Continue in the shaping chat"  # a Change whose shaping chat acts next (D-01M6JY6QW936SGFAJ6W3DV48KA)
_ACTION = {Waiting.PERSON_CHECK: "Report result", Waiting.OWNER_ACTION: "Act in GitHub", Waiting.CHAT: APPROVE}
RESUME = "Resume Delivery"
_WORK = {
    StepKind.SHAPE: ("Shape", "shaping", "reviewer"),
    StepKind.PLAN: ("Plan", "planning", "planner"),
    StepKind.BUILD: ("Build", "implementing", "builder"),
    StepKind.REVIEW: ("Build", "reviewing", "reviewer"),
    StepKind.CHECK: ("Check", "preparing", "preparer"),
    StepKind.PUBLISH: ("Publish", "publishing", "delivery"),
    StepKind.FOLLOW: ("Publish", "following", "delivery"),
    StepKind.MERGE: ("Merge", "merging", "delivery"),
    StepKind.CLEANUP: ("Done", "cleaning up", "delivery"),
}


@dataclass(frozen=True)
class Activity:
    """Observed liveness; never inferred from the record alone."""

    host_up: bool
    runner_alive: bool = False
    holder_pid: int | None = None
    last_event_at: datetime | None = None
    start_failure: Stop | None = None
    paused: bool = False  # Delivery itself waits for Resume (TD-259)
    waiting_slot: str = ""  # how full the session slots are while its step waits for one (TD-336)
    events: tuple[dict[str, Any], ...] = ()  # the Change's retained events, its running step's stage among them


@dataclass(frozen=True)
class Status:
    """One line, the one next action (None when nothing is needed) and who takes it.

    *error* says the line carries an error (a stop, or a retry's reason), which a card shows whole (#971).
    *stopped* identifies the selected stop status, independently of its wording or an old Stop in the record.
    """

    line: str
    action: str | None
    actor: Actor
    error: bool = False
    stopped: bool = False


@dataclass(frozen=True)
class Told:
    """A status as the Changes page reads it, in its fixed order: what happened, what the owner must do, why, evidence.

    The rule that picked the status line picks these, so the record shown decides: one that holds its explanation
    and evidence apart gives both; one with a single reason string gives it whole as *why*, with no evidence.
    *record* names the stop record shown (``stop``, ``blocked``, ``start``, ``gate``), whose offer the host adds;
    *apart* says that record holds its explanation apart from its evidence, also where it has no evidence.
    *failing* is the environment failure being waited out, which *happened* and the card's ``now`` both name: the page
    shows it once. *logged* holds the texts a record held apart was logged with whole (its whole reason, a stop's
    ``logged``; a usage gate's unread usage too): Recent activity names those entries without the text the page
    already shows. *resume*: the owner's pause holds beside the record shown; Resume is his own control and lifts
    only the pause. *since*: when the owner's wait began, as the Change records it (a question's or owned wait's
    ``Outcome.at``, a stored stop's ``Stop.at``); None where nothing records it. It is no part: the list's row
    holds it as its waiting age (`card`).
    """

    happened: str
    do: tuple[str, ...] = ()
    why: str = ""
    evidence: str = ""
    record: str = ""
    apart: bool = False
    failing: str = ""
    logged: tuple[str, ...] = ()
    resume: bool = False
    since: datetime | None = None

    def parts(self) -> dict[str, Any]:
        """The parts in their reading order; an empty one is absent."""
        out = {"happened": self.happened, "do": list(self.do), "why": self.why, "evidence": self.evidence}
        marks = {"record": self.record, "apart": self.apart, "failing": self.failing, "logged": list(self.logged)}
        marks |= {"resume": self.resume}
        return {k: v for k, v in (out | marks).items() if v}


type Said = tuple[Status, Told]


def _said(s: Status, happened: str, why: str = "", evidence: str = "", record: str = "") -> Said:
    """*s* with its parts; what the owner must do is its action."""
    return s, Told(happened, (s.action,) if s.action else (), why, evidence, record)


def _since(said: Said, at: datetime | None) -> Said:
    """*said*, whose owner's wait began *at*, as the Change records it."""
    return said[0], replace(said[1], since=at)


def _only(s: Status) -> Said:
    """*s*, whose line is all that happened: no reason and nothing for the owner to do but its action."""
    return _said(s, s.line)


def _stop(s: str, stop: Stop, record: str, since: datetime | None) -> Said:
    """The stop *stop* shown at stage *s*, what it names to do before its action first; an old one reads whole.

    *since*: its ``at`` where the Change stores it, else None.
    """
    line = Status(f"{s} · stopped: {stop.reason}", stop.action, stop.actor, error=True, stopped=True)
    why, evidence = (stop.explanation, stop.evidence) if stop.explanation else (stop.reason, "")
    said = replace(_said(line, f"{s} · stopped", why, evidence, record)[1], since=since)
    apart = bool(stop.explanation)
    do = (stop.first, *said.do) if stop.first else said.do
    return line, replace(said, do=do, apart=apart, logged=(stop.reason, *stop.logged) if apart else ())


_DAY = 86400


def _age(delta: timedelta) -> str:
    n = int(delta.total_seconds())
    for size, unit in ((86400, "day"), (3600, "h"), (60, "min")):
        if n >= size:
            return f"{n // size} {unit}{'s' if unit == 'day' and n >= 2 * size else ''}"
    return f"{n} s"


def _waited(delta: timedelta) -> str:
    """How long the owner has waited: as `_age` under a day, from one day on with its hours kept."""
    n = int(delta.total_seconds())
    if n < _DAY:
        return _age(delta)
    return f"{n // _DAY} day{'s' if n >= 2 * _DAY else ''} {n % _DAY // 3600} h"


def stage(c: Change) -> str:
    """Return the stage shown for the current step, with the task position while building."""
    if shaping_capture.owed(c):
        return "Capturing pages"
    kind = c.step.kind
    if kind in {StepKind.BUILD, StepKind.REVIEW} and c.plan and c.plan.tasks:
        ids = [t.id for t in c.plan.tasks]
        return f"Build {ids.index(c.step.task) + 1 if c.step.task in ids else len(ids)}/{len(ids)}"
    return _WORK[kind][0]


def unloadable(stop: Stop) -> Status:
    """Status of a Change whose state cannot load, from the store error's stop (restore or upgrade)."""
    return Status(f"stopped: {stop.reason}", stop.action, stop.actor, error=True, stopped=True)


def unloadable_told(stop: Stop) -> Told:
    """What the page reads of a Change whose state cannot load: the read diagnostic whole, never split."""
    return Told("stopped", (stop.action,), stop.reason)


def _tool_at(c: Change, tool: dict[str, Any] | None) -> datetime | None:
    """When the current step's latest tool call (the now line) was written; None for an earlier step's."""
    shown = datetime.fromisoformat(tool["at"]) if tool and isinstance(tool.get("at"), str) else None
    return None if shown and c.step.started_at and shown < c.step.started_at else shown


def silent(c: Change, activity: Activity, now: datetime, tool: dict[str, Any] | None = None) -> timedelta | None:
    """How long the running step has had no activity, once that exceeds its kind's quiet threshold."""
    since = max((t for t in (activity.last_event_at, c.step.started_at, _tool_at(c, tool)) if t), default=None)
    if not (activity.runner_alive and since and now - since > QUIET[c.step.kind]):
        return None
    return now - since


def _direct_error(cause: str | None) -> bool:
    """Direct diagnostic asks carry their failure even when no retry budget was spent (#1007)."""
    kind, _, rest = (cause or "").partition(":")
    step, _, subject = rest.partition(":")
    if step in {StepKind.PUBLISH, StepKind.FOLLOW, StepKind.MERGE} and kind in {
        ErrorKind.AUTH,
        ErrorKind.POLICY,
        ErrorKind.TOOLING,
        ErrorKind.NETWORK,
    }:
        return True
    if kind in {ErrorKind.PROJECT_ENV, ErrorKind.SCOPE} and subject.startswith("tool-"):
        return True
    if kind == ErrorKind.PROJECT_ENV and step == StepKind.CHECK:
        return subject in {"preparation", "preparation-missing", "preparation-unsafe"}
    return kind == ErrorKind.GATE and (
        cause in {"gate:publish:ssh", QUEUE_UNSEEN, "gate:merge:queue-timed-out", "gate:merge:queue-removed"}
        or (step == StepKind.FOLLOW and subject.startswith("missing:"))
        or (
            step in {StepKind.FOLLOW, StepKind.MERGE}
            and (subject == "reopen" or subject.startswith(("repost:", "resolve:")))
        )
    )


def _enqueue_error(c: Change, activity: Activity) -> bool:
    """The refused enqueue of the current completed attempt, never an older refusal behind another step."""
    o, events = c.outcome, reversed(activity.events)
    if c.step.kind != StepKind.MERGE or not o or o.waiting != Waiting.OWNER_ACTION:
        return False
    step = next((event for event in events if event.get("event") == "step"), None)
    if step is None:
        return False
    if (step.get("kind"), step.get("exit")) != (StepKind.MERGE, Exit.PENDING) or (
        datetime.fromisoformat(step["at"]).replace(microsecond=0) != o.at.replace(microsecond=0)
    ):
        return False
    for event in events:
        if event.get("event") == "step":
            break
        if event.get("event") == "merge-enqueue":
            return event.get("status") == "refused" and event.get("pr") == c.names.pr
    return False


def _owned(c: Change, s: str, o: Outcome, activity: Activity) -> Said | None:
    """A wait the owner or his shaping chat ends, or the brief challenge Delivery starts by itself (#986); else None."""
    if shaping_capture.owed(c):  # the chat's wait goes on, but Delivery works first
        return _only(
            Status(f"{s} · brief v{c.brief.version}'s states at {c.names.target}; approval waits", None, "delivery")
        )
    if brief_starts.waiting(c):  # no chat needed: Delivery starts the version's challenge
        at = f" at {o.wake_at.astimezone():%H:%M}" if o.wake_at else " after the wait set in Settings"
        return _only(Status(f"{s} · brief v{c.brief.version}'s challenge starts by itself{at}", None, "delivery"))
    if o.who != "you":
        return None
    action = (
        CONTINUE  # the shaping chat acts next, unless the owner approves a challenged version
        if o.waiting == Waiting.CHAT and not (clean(c) and c.brief.version != c.brief.approved_version)
        else _ACTION.get(o.waiting)
    )
    refused = o.cause == brief_starts.REFUSED  # the approval he asked for, refused: its reason whole (#986)
    line = Status(f"{s} · waiting for you: {o.reason}", action, "you", error=refused or _enqueue_error(c, activity))
    return _since(_said(line, f"{s} · waiting for you", o.reason), o.at)


def _episode(c: Change, now: datetime) -> tuple[str, bool]:
    """The environment failure being waited out, as ``failing for <age>, attempt <n>``, and whether it is quiet."""
    if not (b := episode(c)) or not b.since:
        return "", False
    kind = (c.outcome.cause or "").split(":", 1)[0] if c.outcome else ""
    return f"{kind} failing for {_age(now - b.since)}, attempt {b.attempts}", now - b.since >= EPISODE_QUIET


def card(
    c: Change,
    activity: Activity,
    now: datetime,
    tool: dict[str, Any] | None = None,
    *,
    waiting_since: datetime | None = None,
) -> dict[str, Any]:
    """The Change card: the step and its latest tool call or logged event, step time, quiet flag and credits.

    *activity* holds the Change's events. *waiting_since*, when the owner's wait began as the status rule shown
    records it (``Told.since``), adds ``waiting``: how long he has waited.
    """
    events, line, since = activity.events, stage(c), c.step.started_at
    last = next((e for e in reversed(events) if "at" in e and "event" in e), None)
    shown = _tool_at(c, tool)
    if shown and tool and (not last or shown > datetime.fromisoformat(last["at"])):
        said = tool.get("summary") if tool.get("summary") not in {None, "", tool.get("tool")} else None
        line += f" · {said or _tool_said(tool.get('tool'))} {_age(now - shown)} ago"
    elif last:
        said = _SAID.get(last["event"], lambda e: str(e["event"]))(last)
        line += f" · {said} {_age(now - datetime.fromisoformat(last['at']))} ago"
    failing, quiet = _episode(c, now)
    line += _left(events, since)
    if failing:
        line += f" · {failing}"
    step = sum(
        (e.get("usage") or {}).get("credits") or 0.0
        for e in events
        if e.get("event") == "step" and since and "at" in e and datetime.fromisoformat(e["at"]) >= since
    )
    return {
        "now": line,
        "step_time": _age(now - since) if since and not c.finished_at else None,
        "quiet": quiet or silent(c, activity, now, tool) is not None,
        "credits": {"change": round(c.spend.credits, 2), "step": round(step, 2), "unknown": len(c.spend.unread)},
        "overlaps": [f"overlaps with {o.other}: {', '.join(o.paths[:5])}" for o in c.overlaps],
    } | ({"waiting": _waited(now - waiting_since)} if waiting_since else {})


def unpublished(c: Change, pending: Callable[[], str] | None = None) -> list[str]:
    """The brief's project decisions its approval committed but did not push, until a later save pushed (TD-453).

    Shown after the Change finished too: its cleanup never pushes them.
    """
    left = [p for p in c.decisions_published if p.committed and not p.published]  # planned ones: resume's line
    if not left or (pending is not None and not pending()):
        return []
    titles, why = ", ".join(p.title for p in left), left[-1].notice or "not pushed"
    return [f"Project decisions not yet pushed: {titles}: {why}; the data repository's next save pushes them"]


def _left(events: Sequence[dict[str, Any]], since: datetime | None) -> str:
    """A visual round running in waves: the judges not yet ended when its latest wave started (TD-336)."""
    wave = next((e for e in reversed(events) if e.get("event") == "wave"), None)
    if wave and since and datetime.fromisoformat(wave["at"]) >= since:
        n = wave["left"]
        return f" · {n} judge{'s' if n != 1 else ''} left"
    return ""


def passes(c: Change, now: datetime) -> bool:
    """Whether the next step runs while Delivery is paused (TD-287, TD-303).

    A cleanup, the brief challenge the owner's chat asked for, or the draft's capture: pause never
    blocks shaping (D-01M5DW3X0016A1M4CK96QKWM6Z). Planning, building, publishing and merging wait for Resume.
    """
    step = loop.next_step(c, now)
    owed = shaping_capture.owed(c)
    shaping = step is not None and step.kind == StepKind.SHAPE and (step.mode in MODES or owed)
    return step is not None and (step.kind == StepKind.CLEANUP or shaping)


def status(c: Change, activity: Activity, now: datetime, tool: dict[str, Any] | None = None) -> Status:
    """Derive the status; while Delivery is paused, a step that would start waits for Resume instead (TD-282)."""
    return told(c, activity, now, tool)[0]


def told(c: Change, activity: Activity, now: datetime, tool: dict[str, Any] | None = None) -> Said:
    """The status and what the Changes page reads of it, from the same rule.

    The owner's pause shows whichever rule won, so a blocker, stop or usage gate that still holds shows beside it,
    with its own action; Resume, which lifts only the pause, stays his own control, never a step after that action.
    """
    line, said = _paused(c, activity, now, tool)
    if (at := c.intent.paused_at) and not (c.finished_at or activity.runner_alive) and "Resume" not in said.do:
        said = replace(said, happened=f"{said.happened} · paused by you {_age(now - at)} ago", resume=True)
    return line, said


def _paused(c: Change, activity: Activity, now: datetime, tool: dict[str, Any] | None) -> Said:
    """The status, overlaid while Delivery is paused (TD-282)."""
    line = _status(c, activity, now, tool)
    if not (activity.paused and activity.host_up) or c.finished_at:
        return line
    if activity.runner_alive:
        return _only(Status(f"{stage(c)} · finishing {c.step.kind} (started before the restart)", None, "delivery"))
    if passes(c, now):
        return line
    if line[0].actor in {"delivery", "github"}:  # nothing is observed or started until Resume
        return _only(Status(f"{stage(c)} · Delivery is paused: continues after Resume", RESUME, "you"))
    return line


def _asked(c: Change, o: Outcome) -> str:
    """What waits on the owner: the question's headline only, or the reason of one saved before headlines."""
    return next((q.headline for q in c.questions if q.id == o.question and q.headline), o.reason)


def _stopped(c: Change, s: str) -> Said | None:
    if not (c.outcome and c.outcome.exit == Exit.STOP and c.stop):
        return None
    return _stop(s, c.stop, "stop", c.stop.at)


def _gate(c: Change, s: str, o: Outcome) -> Said:
    """A retry-only usage gate: one recorded with its evidence apart reads its question's headline and details."""
    line = Status(f"{s} · stopped: {o.reason}", "Run this step again", "you", error=True, stopped=True)
    q = next((q for q in c.questions if q.id == o.question), None)
    if o.evidence_apart and q and q.headline:
        logged = (o.reason, q.details.removeprefix(USAGE))  # the step's reason, and its unread usage whole
        said = _said(line, f"{s} · stopped", q.headline, q.details, "gate")[1]
        return line, replace(said, apart=True, logged=logged, since=o.at)
    return _since(_said(line, f"{s} · stopped", o.reason, record="gate"), o.at)


def _status(c: Change, activity: Activity, now: datetime, tool: dict[str, Any] | None = None) -> Said:
    """Derive the status by the first matching rule; host-down overlays every unfinished Change."""
    s = stage(c)
    if not activity.host_up and not c.finished_at:
        return _down(s, activity.start_failure)
    if c.finished_at:
        return _finished(c)
    if (b := c.blocked) and not activity.runner_alive:
        return _stop(s, b, "blocked", b.at)
    if c.intent.paused_at:
        return _owner_paused(c, s, activity, now)
    if c.intent.hold and activity.runner_alive:
        return _only(Status(f"{s} · holding for your change: finishing {c.step.kind}", None, "delivery"))
    return _step(c, s, activity, now, tool)


def _down(s: str, stop: Stop | None) -> Said:
    """An unfinished Change while its host is down: the stop that kept it from starting, else Start Delivery."""
    if stop:  # not stored with the Change: no recorded wait start
        return _stop(s, stop, "start", None)
    return _only(Status(f"{s} · Delivery is not running", "Start Delivery", "you"))


def _finished(c: Change) -> Said:
    """A finished Change: abandoned or merged, with a pull-back that left it behind.

    The cleanup's mode tells them apart: a PR that merged before an abandon intent took effect is cleaned up as merged.
    """
    if c.intent.abandoned_at and c.step.mode == "abandon":
        return _only(Status("Abandoned · PR closed, branch kept", None, "delivery"))
    saved = f" · unmerged work saved in {', '.join(c.names.preserved)}" if c.names.preserved else ""
    pr = f" PR #{c.names.pr}" if c.names.pr else ""
    if (p := c.pullback) and p.state == "behind":  # its reason reads "local <target> is behind: <why>"
        line = Status(f"Done · merged{pr}{saved} · {p.reason}", "Pull on the Changes page", "you", error=True)
        return _said(line, f"Done · merged{pr}{saved}", p.reason)
    return _only(Status(f"Done · merged{pr}{saved}", None, "delivery"))


def _owner_paused(c: Change, s: str, activity: Activity, now: datetime) -> Said:
    """A Change the owner paused: finishing its running step, else waiting for Resume.

    A stop or usage gate the pause does not clear is what the page reads; `told` adds the pause and Resume to it.
    """
    if activity.runner_alive:
        return _only(Status(f"{s} · pausing: finishing {c.step.kind}", None, "delivery"))
    line = Status(f"{s} · paused by you {_age(now - c.intent.paused_at)} ago", "Resume", "you")
    o = c.outcome
    held = _stopped(c, s) or (_gate(c, s, o) if o and loop.usage_gated(c) else None)
    return (line, replace(held[1], since=None)) if held else _only(line)  # Resume, not the held record, waits


def _step(c: Change, s: str, activity: Activity, now: datetime, tool: dict[str, Any] | None) -> Said:
    """The current step's status: a usage gate, a question, a stop, an amendment, a wait, or its work."""
    o = c.outcome
    if o and loop.usage_gated(c):
        return _gate(c, s, o)
    if o and o.exit == Exit.ASK:  # a question its cause's spent retry budget asked carries that failure (#971)
        action = "Approve merge" if o.cause == CONSENT else "Answer"
        error = o.cause in c.budgets.causes or _direct_error(o.cause)
        line = Status(f"{s} · waiting for you: {_asked(c, o)}", action, "you", error=error)
        return _since(_said(line, f"{s} · waiting for you", _asked(c, o)), o.at)
    if (stopped := _stopped(c, s)) is not None:
        return stopped
    if c.amending and o is None:
        return _only(Status(f"{s} · brief amendment {c.amending.id} in progress", None, "delivery"))
    if o and o.exit == Exit.PENDING:
        return _pending(c, s, o, activity, now)
    return _working(c, s, activity, now, tool)


def _pending(c: Change, s: str, o: Outcome, activity: Activity, now: datetime) -> Said:
    """A pending step's wait: the owner's, a reviewer's, the quota's, a failure's being waited out, or another's."""
    if (yours := _owned(c, s, o, activity)) is not None:
        return yours
    checked = f"(checked {_age(now - o.at)} ago)"
    if o.waiting == Waiting.REVIEWER:  # the reason names the reviewers
        return _said(Status(f"{s} · {o.reason} {checked}", None, o.who), f"{s} · waiting {checked}", o.reason)
    wake = f", next try at {o.wake_at:%H:%M}" if o.wake_at else ""
    if (o.cause or "").endswith(f":{QUOTA}"):  # never asked about: the quota resets on its own
        used = f"{c.spend.shown()} used"  # the page shows the total once, apart: what happened leaves it out
        line = Status(f"{s} · waiting for Copilot quota to reset{wake} · {used}", None, o.who)
        return _said(line, f"{s} · waiting for Copilot quota to reset{wake}")
    if failing := _episode(c, now)[0]:
        capacity = (o.cause or "").startswith(f"{ErrorKind.CAPACITY}:")
        used = f" · {c.spend.shown()} used" if capacity else ""
        line = Status(f"{s} · retrying: {o.reason} · {failing}{wake}{used}", None, o.who, error=bool(o.reason))
        return line, replace(_said(line, f"{s} · retrying · {failing}{wake}", o.reason)[1], failing=failing)
    who = _WHO.get(o.waiting, str(o.waiting)) if o.waiting else o.who
    line = Status(f"{s} · waiting for {who}: {o.reason} {checked}", None, o.who)
    return _said(line, f"{s} · waiting for {who} {checked}", o.reason)


def _failed(o: Outcome | None) -> str:
    """The last try's failure, as the line names it after the step's activity; empty when none."""
    return f"last try failed: {o.reason}" if o and o.exit == Exit.RETRY and o.reason else ""


def _working(c: Change, s: str, activity: Activity, now: datetime, tool: dict[str, Any] | None) -> Said:
    """A step that runs, waits to start or waits for its retry."""
    o, role, failed = c.outcome, _WORK[c.step.kind][2], _failed(c.outcome)
    tried = f" · {failed}" if failed else ""
    if activity.runner_alive:
        return _running(c, s, activity, now, tool)
    if o and o.exit == Exit.RETRY and o.wake_at and o.wake_at > now and o.cause:
        k = c.budgets.causes[o.cause].count if o.cause in c.budgets.causes else 1
        limit = WRONG_MODEL_LIMIT if o.cause.endswith(f":{WRONG_MODEL}") else RETRY_LIMIT
        said = f" · {o.reason}" if o.reason else ""
        retrying = f"{s} · retrying: {o.cause} ({k} of {limit}) at {o.wake_at:%H:%M}"
        return _said(Status(f"{retrying}{said}", None, "delivery", error=bool(said)), retrying, o.reason or "")
    if activity.holder_pid:
        waiting = f"{s} · not running: waiting for process {activity.holder_pid} to end"
        return _said(Status(f"{waiting}{tried}", None, "delivery", error=bool(tried)), waiting, failed)
    if activity.waiting_slot:
        waiting = f"{s} · waiting for a session slot ({activity.waiting_slot})"
        return _said(Status(f"{waiting}{tried}", None, "delivery", error=bool(tried)), waiting, failed)
    starting = f"{s} · not running: starting {role}"
    return _said(Status(f"{starting}{tried}", None, "delivery", error=bool(tried)), starting, failed)


def _running(c: Change, s: str, activity: Activity, now: datetime, tool: dict[str, Any] | None) -> Said:
    """A step whose runner is alive: its stage and task, then silence, a denial or its activity and last failed try."""
    o, (_, verb, role), failed = c.outcome, _WORK[c.step.kind], _failed(c.outcome)
    tried = f" · {failed}" if failed else ""
    task = next((t for t in c.plan.tasks if t.id == c.step.task), None) if c.plan else None
    items = sum(1 for t in c.plan.tasks if t.item and not t.done) if task and task.item and c.plan else 0
    label = (task.title if task else None) or next((f"check {p.id}" for p in c.checks if p.id == c.step.task), None)
    verb = step_stages.of(c, activity.events, role) or verb  # #718
    more = f" · {items} open conversation item{'s' if items > 1 else ''}" if items else ""
    line = f"{s} · {verb}: {label or c.brief.title or c.brief.outcome}{more}"
    # the page heads the Change with its handle and title: its status names the step's task or check, else nothing
    shown = f"{s} · {verb}{f': {label}' if label else ''}{more}"
    last = activity.last_event_at
    if gap := silent(c, activity, now, tool):
        quiet = f" · no activity for {_age(gap)}"
        return _said(Status(f"{line}{quiet}", None, "delivery"), f"{shown}{quiet}")
    if o and o.denial:
        denied = f"last denied: {redact(o.denial)}"
        return _said(Status(f"{line} · {denied}", None, "delivery"), shown, denied)
    active = f" · {role} active {_age(now - last) if last else '0 s'} ago"
    return _said(Status(f"{line}{active}{tried}", None, "delivery", error=bool(tried)), f"{shown}{active}", failed)
