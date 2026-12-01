"""The owner chat's brief tool: one fixed draft schema and the checks its schema cannot express (D4 §3.3, T3-T5).

It also holds the chat's replacement of a decision, the one other argument object a chat tool takes.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, field_validator

from owlbear_delivery_next.change_contracts import evidence, owner_look
from owlbear_delivery_next.change_contracts.models import VISUAL
from owlbear_delivery_next.change_contracts.tools import LOCAL_URL, Args, bounded, relative

type Criterion = Annotated[str, Field(min_length=10, max_length=500)]
NAME = r"^[a-z0-9][a-z0-9-]{0,39}$"


class PersonCheckDraft(Args):
    """One check only the owner can perform, done after the PR's CI passes."""

    name: str = Field(pattern=NAME, description="Short id of the check", examples=["preview"])
    steps: list[str] = bounded(10, "What the owner does, step by step", ["Open the preview page"])
    expect: str = bounded(300, "What the owner should see", "The page shows 'Hallo, Ada!'")
    covers: list[str] = Field(
        default_factory=list, max_length=30, description="The criteria it checks (AC-1 is the first); empty for all",
        examples=[["AC-1"]],
    )  # fmt: skip
    visual: bool = Field(default=False, description="Whether the owner judges how the UI looks", examples=[True])
    served: bool = Field(
        default=True,
        description="Whether the check uses a served app Delivery starts; false for a check the owner does in his "
        "editor, terminal or desktop app",
        examples=[False],
    )
    owner: bool = Field(default=False, description="Whether the owner stated this check himself", examples=[True])


class VisualStateDraft(Args):
    """One page state the visual check renders and a reviewer judges from screenshots."""

    name: str = Field(pattern=NAME, description="Short id of the state", examples=["home"])
    path: str = Field(pattern=r"^/\S{0,199}$", description="URL path under the preview root", examples=["/settings"])
    expect: str = bounded(300, "What the rendered page must show", "The greeting is centred and readable")
    owner: bool = Field(default=False, description="Whether the owner stated this state himself", examples=[True])


class VisualStepDraft(Args):
    """One click or typing step before a state's screenshot, in order; runs only on a prepared test copy."""

    state: str = Field(pattern=NAME, description="Name of the state this step belongs to", examples=["search"])
    do: Literal["click", "type"] = Field(description="click a button or link, or type into a field", examples=["type"])
    target: str = bounded(120, "The control's visible name or the field's label, exactly as shown", "Search")
    text: str = Field(default="", max_length=300, description="What to type; empty for a click", examples=["Ada"])


STEPS = 10  # steps per state, so one state stays one short interaction


class RecipeDraft(Args):
    """How Delivery starts the target's preview to capture its pages; it picks the port for each launch (TD-40)."""

    command: str = bounded(
        200, "The command that starts it, passing `{port}` to its server", "npm run dev -- --port {port}"
    )
    directory: str = bounded(300, "Repository-relative directory to run it in", "packages/app")
    ready_url: str = bounded(300, "Local URL that answers once it is ready, with `{port}`", "http://127.0.0.1:{port}/")


RECIPE = "the render recipe that starts the target's preview"
PREPARATION = "The id of the project's declared test preparation the capture runs on; needed when it declares several"


class DecisionDraft(Args):
    """One choice made while shaping, with its origin; the planner, reviewers and a resumed chat see it."""

    question: str = bounded(300, "What was decided, as a question", "Which greeting wording?")
    answer: str = bounded(500, "The choice", "'Hello, Ada!' with the first name only")
    origin: Literal["decided", "approved", "autonomous"] = Field(
        description="decided: the owner chose it; approved: it came with something he approved without being "
        "asked; autonomous: the shaping agent chose it, also when he picked the Autonomous option",
        examples=["decided"],
    )
    reason: str = Field(
        default="",
        max_length=500,
        description="Why you chose it, in your words, never the owner's; required when origin is autonomous",
        examples=["One table keeps the notes' backup with the rest of the data"],
    )
    scope: Literal["change", "project"] = Field(
        default="change",
        description="project: a lasting rule for later Changes in this project, only for owner intent no code, "
        "test or instruction can hold; change: only this Change",
        examples=["project"],
    )

    @field_validator("question", "answer")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            msg = "must not be blank"
            raise ValueError(msg)
        return value


class Replacement(Args):
    """The decision a lead chat's new one replaces, as find_decisions showed it."""

    decision: str = Field(description="Its id from find_decisions")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$", description="Its revision from find_decisions")
    redecide: bool = Field(default=False, description="True only when it is decided and the owner re-decided it here")
    effect: Literal["", "forbids", "wording"] = Field(
        default="",
        description="As the owner said: the new rule forbids existing behaviour, or changes wording only; "
        "empty when he did not say.",
    )


class VisualDraft(Args):
    """``save_visual_check``: set a shaping Change's UI flag, page states and their steps as a new brief version."""

    change: str = Field(pattern=r"^c\d{1,4}$", description="Handle of the Change", examples=["c3"])
    ui: bool = Field(description="Whether the Change changes what a page shows", examples=[True])
    states: list[VisualStateDraft] = Field(
        default_factory=list,
        max_length=6,
        description="Page states Delivery renders and a reviewer judges",
        examples=[[{"name": "search", "path": "/", "expect": "The results list shows Ada"}]],
    )
    steps: list[VisualStepDraft] = Field(
        default_factory=list,
        max_length=30,
        description="Clicks and typing before a state's screenshot, in order; needs a declared test preparation",
        examples=[[{"state": "search", "do": "type", "target": "Search", "text": "Ada"}]],
    )
    recipe: RecipeDraft | None = Field(
        default=None,
        description=f"With states: {RECIPE}; Delivery captures the current pages with it before approval",
        examples=[
            {"command": "npm run dev -- --port {port}", "directory": "web", "ready_url": "http://127.0.0.1:{port}/"}
        ],
    )
    preparation: str = Field(default="", max_length=40, description=PREPARATION, examples=["test-data-only"])


class BriefDraft(Args):
    """``save_brief``: create or revise one Change's brief draft; the host returns its handle or field errors."""

    change: str = Field(
        default="",
        pattern=r"^(c\d{1,4})?$",
        description="Handle of the Change to revise; empty for new",
        examples=["c3"],
    )
    title: str = bounded(100, "Short title of the Change", "Add a farewell function")
    outcome: str = bounded(2000, "What the owner has when it is done, in a few sentences", "farewell(name) exists", 20)
    problem: str = Field(
        default="",
        max_length=2000,
        description="The problem the owner brought, as you summarised it and he confirmed: the pain, and each example "
        "he gave with what is wrong in it; never his words. Every worker reads it first; empty keeps the saved one",
        examples=["Leaving the app shows no goodbye. His example: after `quit` the prompt just returns."],
    )
    criteria: list[Criterion] = bounded(
        10, "Acceptance criteria, each checkable by a test or command", ["farewell('Ada') returns 'Bye, Ada!'"]
    )
    scope: list[str] = bounded(20, "Repository-relative paths or directories the Change may touch", ["packages/app"])
    non_goals: list[Annotated[str, Field(min_length=3, max_length=300)]] = Field(
        default_factory=list,
        max_length=10,
        description="What the owner agreed is out of this Change",
        examples=[["No translations of the greeting"]],
    )
    decisions: list[DecisionDraft] = Field(
        default_factory=list,
        max_length=30,
        description="Every choice the owner made and each consequential choice of the shaping agent",
        examples=[[{"question": "Which wording?", "answer": "'Hello, Ada!'", "origin": "decided"}]],
    )
    person_checks: list[PersonCheckDraft] = Field(
        default_factory=list,
        max_length=5,
        description="Checks only the owner can perform; empty when the tests and a real run prove every criterion",
        examples=[[{"name": "preview", "steps": ["Open the preview"], "expect": "The greeting shows"}]],
    )
    ui: bool = Field(default=False, description="Whether the Change changes what a page shows", examples=[True])
    visual: list[VisualStateDraft] = Field(
        default_factory=list,
        max_length=6,
        description="Page states Delivery renders and a reviewer judges; required for a UI Change without "
        "a person-only check",
        examples=[[{"name": "home", "path": "/", "expect": "The greeting is centred"}]],
    )
    steps: list[VisualStepDraft] = Field(
        default_factory=list,
        max_length=30,
        description="Clicks and typing before a state's screenshot, in order",
        examples=[[{"state": "search", "do": "type", "target": "Search", "text": "Ada"}]],
    )
    recipe: RecipeDraft | None = Field(default=None, description=RECIPE)
    preparation: str = Field(default="", max_length=40, description=PREPARATION)
    specified: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="The criteria the owner stated himself: AC-1 is the first; the rest count as your proposals",
        examples=[["AC-1"]],
    )


def _steps(brief: BriefDraft) -> list[str]:
    """Each step names a state of the brief, typing has text to type, and no state takes more than ``STEPS``."""
    names = {v.name for v in brief.visual}
    errors = [
        f"steps[{i}].state: {s.state} is not a state of this brief - use one of {sorted(names) or 'the states'}"
        for i, s in enumerate(brief.steps)
        if s.state not in names
    ]
    errors += [
        f'steps[{i}].text: empty - say what to type into "{s.target}"'
        for i, s in enumerate(brief.steps)
        if s.do == "type" and not s.text
    ]
    counts = {n: sum(s.state == n for s in brief.steps) for n in names}
    return errors + [f"steps: state {n} has {k} steps, over {STEPS}" for n, k in sorted(counts.items()) if k > STEPS]


def question_key(question: str) -> str:
    """A decision question as its identity across brief versions: case and spacing do not count."""
    return " ".join(question.split()).casefold()


def check_brief(brief: BriefDraft) -> list[str]:
    """Return field errors the schema cannot express, including an eligible UI draft's missing recipe."""
    errors = [
        f'scope[{i}]: {p} is not repository-relative - e.g. "packages/app"'
        for i, p in enumerate(brief.scope)
        if not relative(p)
    ]
    if len({c.strip().lower() for c in brief.criteria}) < len(brief.criteria):
        errors.append("criteria: repeated criterion - state each one once")
    if len({p.name for p in brief.person_checks}) < len(brief.person_checks):
        errors.append("person_checks: names repeat - give each check its own name")
    if len({question_key(d.question) for d in brief.decisions}) < len(brief.decisions):
        errors.append("decisions: a question repeats - ask each once; its question is a decision's identity")
    errors += [
        f"decisions[{i}].reason: empty for an autonomous choice - say why you chose it"
        for i, d in enumerate(brief.decisions)
        if d.origin == "autonomous" and not d.reason.strip()
    ]
    errors += [
        f'person_checks[{i}].name: "{VISUAL}" is reserved for the visual check - choose another name'
        for i, p in enumerate(brief.person_checks)
        if p.name == VISUAL
    ]
    if len({v.name for v in brief.visual}) < len(brief.visual):
        errors.append("visual: names repeat - give each state its own name")
    errors += [
        f'visual[{i}].path: {v.path} must stay under the preview root - e.g. "/settings"'
        for i, v in enumerate(brief.visual)
        if v.path.startswith("//") or ".." in PurePosixPath(v.path.split("?")[0]).parts
    ]
    person = any(p.visual for p in brief.person_checks)
    if evidence.need(ui=brief.ui, states=bool(brief.visual), person=person) == "unmet" and not owner_look.chosen(
        brief.decisions
    ):
        errors.append(
            'visual: empty for a UI Change - add a state, e.g. {"name": "home", "path": "/", "expect": "..."}, '
            "or a person-only check with visual: true; an OwlBear owner may explicitly choose the after-release look"
        )
    known = [f"AC-{i}" for i in range(1, len(brief.criteria) + 1)]
    errors += [
        f"specified[{i}]: {s} names no criterion of this brief - use one of {', '.join(known) or 'AC-1'}"
        for i, s in enumerate(brief.specified)
        if s not in known
    ]
    errors += [
        f"person_checks[{i}].covers: {k} names no criterion of this brief - use one of {', '.join(known) or 'AC-1'}"
        for i, p in enumerate(brief.person_checks)
        for k in p.covers
        if k not in known
    ]
    return errors + _steps(brief) + _recipe(brief)


def _recipe(brief: BriefDraft) -> list[str]:
    """A UI brief with states has its render recipe: a local URL with `{port}`, run inside the repository."""
    r = brief.recipe
    if r is None:
        needs = brief.ui and brief.visual and not owner_look.chosen(brief.decisions)
        example = (
            '{"command": "npm run dev -- --port {port}", "directory": ".", "ready_url": "http://127.0.0.1:{port}/"}'
        )
        return [f"recipe: empty for a UI brief with states - give {RECIPE}, e.g. {example}"] if needs else []
    errors = [] if relative(r.directory) else [f'recipe.directory: {r.directory} is not repository-relative - e.g. "."']
    if not LOCAL_URL.fullmatch(r.ready_url):
        errors.append('recipe.ready_url: must be local with the `{port}` placeholder, e.g. "http://127.0.0.1:{port}/"')
    if "{port}" not in r.command:  # TD-40: the capture gets no PORT variable; without it the server answers elsewhere
        errors.append('recipe.command: no `{port}` - pass the port Delivery picks, e.g. "npm run dev -- --port {port}"')
    return errors
