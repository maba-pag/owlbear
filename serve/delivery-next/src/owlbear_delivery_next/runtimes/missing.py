"""The missing-tool report's cases (TD-36), in order.

A guard denial, missing executable setup, one of the step's own checks that cannot finish (a setup stop, unless its
text names the network: #1065), a temporary failure, a tool only a VS Code window has, nowhere. Delivery never grants a
tool, and a window-only tool is asked of the owner, naming it, never run elsewhere (D-01M5WG7TB1292KJ05CH0R11WE0).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.failures import CHECK, ENVIRONMENT, cause_key, transient
from owlbear_delivery_next.change_contracts.models import ErrorKind, Exit, Option, Part, Question, StepKind
from owlbear_delivery_next.change_flow.loop import StepResult

if TYPE_CHECKING:
    from datetime import datetime

    from owlbear_delivery_next.change_contracts.tools import MissingTool
    from owlbear_delivery_next.runtimes.session_result import Run

WINDOW = "exists only in a VS Code window; Delivery steps run only through the SDK"  # why no step can use such a tool
PAUSE = Option(id="pause", label="Pause", next="pause", short="Pause", effect="The Change pauses until you resume it.")
# Setup texts that name the tool itself, so "npm: ENOENT package.json" never reads as "npm is not installed".
_ABSENT = (
    r"command not found:\s*{n}(?![\w.-])",
    r"(?<![\w.-]){n}: (?:command )?not found",
    r"spawn {n} ENOENT",
    r"No such file or directory: '(?:[^']*/)?{n}'",
    r"Failed to spawn:?\s*`?{n}`?(?![\w.-])",
    r"(?<![\w.-]){n}(?:\s+\w+)?\s+(?:(?:is|are|was|were)\s+)?not (?:installed|running)",
    r"Executable doesn't exist at \S*{n}",
    r"(?:Cannot connect to|Is) the {n} daemon",
)
# The categories and tools only a VS Code window offers (runtime research P15 to P19). Delivery steps run only through
# the SDK (D-01M5WG8RGCBKADW6XPGP0E2FAP), so a step that needs one is asked of the owner.
WINDOW_ONLY = (
    "browser", "problems", "tasks",
    "openBrowserPage", "readPage", "screenshotPage", "navigatePage", "clickElement", "typeInPage", "hoverElement",
    "dragElement", "handleDialog", "runPlaywrightCode", "get_errors", "runTask", "getTaskOutput", "createAndRunTask",
)  # fmt: skip


def _key(name: str) -> str:
    """One spelling for a tool name: ``open_browser_page`` and ``openBrowserPage`` are the same tool."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def window_only(found: set[str]) -> bool:
    """Whether one of *found* is a tool, or a category of tools, that only a VS Code window has."""
    keys = {_key(n) for n in found}
    return any(_key(name) in keys for name in WINDOW_ONLY)


def names(tool: str) -> set[str]:
    """The report's tool as Delivery matches it: its whole name and its program, lower case."""
    words = tool.strip().lower().split()
    return {" ".join(words), words[0].rsplit("/", 1)[-1]} if words else set()


def absent(tool: str, error: str) -> bool:
    """Whether *error* says this very tool is not installed or not running on the machine."""
    return any(re.search(p.format(n=re.escape(n)), error, re.IGNORECASE) for n in names(tool) for p in _ABSENT if n)


def slug(tool: str) -> str:
    """The tool's part of a cause key."""
    return re.sub(r"[^a-z0-9]+", "-", tool.lower()).strip("-")[:40] or "unknown"


def checked(tool: str, checks: tuple[str, ...]) -> bool:
    """Whether the reported *tool* is one of the step's resolved *checks*, or a command run inside one.

    c1's builder reported `uv run test --changed`, part of its check `uv run test --changed && uv run lint --no-fix`.
    """
    said = re.escape(" ".join(tool.split()))
    found = re.compile(rf"(?<![^\s;&|(){{}}]){said}(?![^\s;&|(){{}}])")  # bounded by blanks or shell operators
    return bool(said) and any(found.search(" ".join(c.split())) for c in checks)


def setup(cause: str, reason: str, told: tuple[str, str]) -> StepResult:
    """A setup problem stops rather than retrying as temporary or going back to the brief.

    *reason* holds it whole; *told* is the stop's explanation and its diagnostic apart.
    """
    return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, setup=True, operational=True, told=told)


def _without(enclosing: StepKind, tool: str) -> list[Option]:
    """Go on without the tool: the plan or the brief changes, whichever the step's work comes from.

    A brief challenge offers none: the brief it challenges changes only in chat (its step back is its finding).
    """
    if enclosing == StepKind.SHAPE:
        return []
    if enclosing == StepKind.PLAN:
        return [
            Option(
                id="revise",
                label=f"Revise the brief without {tool}",
                next=StepKind.SHAPE,
                short="Revise the brief",
                effect=f"The shaper revises the brief with you so it needs no {tool}.",
            )
        ]
    return [
        Option(
            id="replan",
            label=f"Plan again without {tool}",
            next=StepKind.PLAN,
            short="Plan again",
            effect=f"Delivery plans the work again without {tool}.",
        )
    ]


def _ask(p: MissingTool, enclosing: StepKind, why: str, text: str, cause: str) -> StepResult:
    """Ask how the Change goes on without the tool; *why* says why no Delivery step can use it."""
    question = Question(
        step=enclosing,
        text=text,
        headline=f"The {enclosing} step needs {p.tool.strip()}, {why}: how should this Change go on without it?",
        parts=[Part(label="Needed for", text=p.need)],
        details=f"The error: {p.error}",
        options=[*_without(enclosing, p.tool.strip()), PAUSE],
        cause=cause,
    )
    return StepResult(exit=Exit.ASK, reason=text, cause=cause, question=question, operational=True)


def classify(run: Run, p: MissingTool, enclosing: StepKind, now: datetime) -> StepResult:
    """The step result for one missing-tool report; *enclosing* is the step the session ran for."""
    result = _classify(run, p, enclosing, now)
    if result.setup or result.exit == Exit.ASK:
        return result.model_copy(update={"root": f"missing-tool:{enclosing}"})
    return result


def _classify(run: Run, p: MissingTool, enclosing: StepKind, now: datetime) -> StepResult:
    tool, subject = p.tool.strip(), f"tool-{slug(p.tool)}"
    said = f"{tool} for {p.need}: {p.error}"
    if denied := next((run.denied[n] for n in names(tool) if n in run.denied), None):
        reason = f"{tool} was denied by Delivery's guard, which grants nothing: {denied}"
        cause = cause_key(ErrorKind.POLICY, enclosing, subject)
        return StepResult(exit=Exit.RETRY, cause=cause, reason=reason, denial=denied, operational=True)
    if absent(tool, p.error):
        told = (f"The step needs {tool} for {p.need}, and it is not installed or running.", p.error)
        return setup(
            cause_key(ErrorKind.PROJECT_ENV, enclosing, subject), f"needs {said}; it is not installed or running", told
        )
    own = checked(tool, run.checks)
    if (kind := transient(p.error, local=own)) not in ENVIRONMENT and own:
        cause = cause_key(ErrorKind.PROJECT_ENV, enclosing, f"{CHECK}-{slug(tool)}")
        return setup(cause, f"the check {tool} cannot finish: {p.error}", (f"The check {tool} cannot finish.", p.error))
    if kind in ENVIRONMENT:
        return StepResult(
            exit=Exit.RETRY,
            cause=cause_key(kind, enclosing, subject),
            reason=f"{tool} failed temporarily",
            detail=p.error,
            wake_at=now,
            operational=True,
        )
    if window_only(names(tool)):
        text = f"{tool} {WINDOW}. The step needs {said}"
        why = "which exists only in a VS Code window, while Delivery steps run only through the SDK"
        return _ask(p, enclosing, why, text, cause_key(ErrorKind.PROJECT_ENV, enclosing, subject))
    return _nowhere(p, said, enclosing, subject)


def _nowhere(p: MissingTool, said: str, enclosing: StepKind, subject: str) -> StepResult:
    """No runtime here has it: a plan, build, review or check stops with a setup problem."""
    reason = f"needs {said}, which no runtime here provides"
    cause = cause_key(ErrorKind.SCOPE, enclosing, subject)
    if enclosing in {StepKind.PLAN, StepKind.BUILD, StepKind.REVIEW, StepKind.CHECK}:
        told = (f"The {enclosing} step needs {p.tool.strip()} for {p.need}, which no runtime here provides.", p.error)
        return setup(cause, f"the {enclosing} {reason}", told)
    if enclosing == StepKind.SHAPE:
        return StepResult(exit=Exit.BACK, back_to=StepKind.SHAPE, cause=cause, reason=reason, operational=True)
    return _ask(p, enclosing, "which no runtime here provides", f"The step {reason}.", cause)
