"""Worker tools: one fixed schema each, and validators whose errors name the field (D4 §3.3, T3-T5)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field, StringConstraints

from owlbear_delivery_next.change_contracts import (
    approval_tools,
    brief_review,
    build_tools,
    check_hint,
    option_records,
    question_tools,
    tool_types,
)

JUDGES = frozenset({"challenger", "design-judge", "picker", "curator", "quality-judge"})
LOOKERS = frozenset({"planner", "builder", "reviewer", "preparer"})
Args = tool_types.Args
Spec = tool_types.Spec
bounded = tool_types.bounded
OptionAction = option_records.OptionAction
_f = bounded
check_build = build_tools.check_build
check_question = question_tools.check_question
_few = build_tools.few

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import ItemRef

    Pairs = Sequence[tuple[str, str]]  # the profile's (package, check) pairs

INVALID_LIMIT = 3
LOCAL_URL = re.compile(r"http://(127\.0\.0\.1|localhost):\{port\}(/\S*)?")  # Delivery picks the port (TD-40)
EXAMPLE_CHECK = "cd ./packages/app && {\nnpm test\n}"
STAGES = ("Which document is wrong; target when the task needs a commit or API on the target branch but not in this "
          "one yet; setup when something outside the brief and plan is missing or broken (a PR not merged, a profile "
          "entry or setting, a tool, a check that cannot end); brief only if what the owner gets changes")  # fmt: skip


class CheckRun(Args):
    """One check command the agent ran and its exit code."""

    command: str = _f(16000, "Complete issued command, including its task context", EXAMPLE_CHECK)
    exit_code: int = Field(description="Its exit code; 0 means it passed", examples=[0])


class Response(Args):
    """How a pull-request conversation task was handled and the text Delivery posts for it."""

    how: Literal["fixed", "answered", "no-action"] = Field(
        description="fixed: your commit changes the code; answered: a reply without a code change; "
        "no-action: nothing to do (not for review threads)",
        examples=["answered"],
    )
    text: str = _f(3000, "The reply Delivery posts, or the reason no action is needed", "greet() trims the name.")


class Rejection(Args):
    """A finding of a review repair task you judge wrong, by its key, with your reason (TD-124)."""

    finding: str = _f(10, "The finding's key as the task lists it", "F2")
    reason: str = _f(1000, "Why it does not hold, with evidence", "src/greet.ts:4 already trims; greet.test.ts:12")


class BuildResult(Args):
    """``submit_result`` for the build step."""

    summary: str = _f(
        2000,
        "What you changed and why, the real run that showed it and what stays unproven, in a few sentences",
        "Added greet(name); ran greet('Ada'): 'Hallo, Ada!'. Unproven: non-ASCII names.",
    )
    checks: list[CheckRun] = _f(
        100, "Every task check you ran on your final commit", [{"command": EXAMPLE_CHECK, "exit_code": 0}], least=0
    )
    response: Response | None = Field(
        default=None,
        description="Only for a pull-request conversation task: how you handled it and the text to post",
        examples=[{"how": "answered", "text": "greet() trims the name."}],
    )
    rejected: list[Rejection] = Field(
        default_factory=list,
        max_length=20,
        description="Only where the task offers it: findings you judge wrong; the next round's reviewer judges each",
        examples=[[{"finding": "F2", "reason": "src/greet.ts:4 already trims; greet.test.ts:12 proves it"}]],
    )


class MergeReport(Args):
    """Whether combining this Change with the merged-in work left a behaviour only one side can have."""

    this: str = Field(max_length=300, examples=["On a day without values, the Metrics page shows an empty chart."],
        description="Empty when no difference is left for the owner: both sides' behaviour is kept whole, or his "
        "answers in this task settled it. Else one situation where both cannot hold: what the product does there "
        "with this Change's side, a full sentence in plain words, no file or code names. Keep this side for now; he "
        "decides, never you. Ask about each further situation with ask_question before you submit")  # fmt: skip
    other: str = Field(max_length=300, examples=["On a day without values, the Metrics page hides the chart."],
        description="Empty when this is empty. Else what the product does in that same situation with the "
        "merged-in side, a full sentence in plain words")  # fmt: skip


class MergedResult(BuildResult):
    """``submit_result`` for a task that merges another branch in."""

    merge: MergeReport = Field(description="What combining the two sides did to behaviour a person can notice",
                               examples=[{"this": "", "other": ""}])  # fmt: skip


class AskOption(Args):
    """One answer, its exact promise and the existing engine action that carries it."""

    label: str = _f(200, "The answer as the owner picks it", "German")
    effect: str = _f(300, "The exact consequence, subject to existing brief approval and checks", "Use German")
    action: OptionAction | None = Field(
        default=None,
        description="Required for new questions: continue with this product choice, retry this whole step, "
        "pause or abandon. No action waives a failed check or opens a separate PR.",
        examples=["continue"],
    )
    check: str = Field(
        default="",
        max_length=1000,
        description="For a check-related recommendation: the exact declared check to trial before offering it; "
        "empty otherwise. Never a new command or a claimed result.",
        examples=[EXAMPLE_CHECK],
    )


class AskQuestion(Args):
    """``ask_question`` submits a proposal; Delivery checks it before asking the owner."""

    question: str = _f(500, "One question", "Which language should greet() use?")
    why: str = _f(500, "Why you cannot decide it yourself", "The brief reserves the language for the owner.")
    options: list[AskOption] = _f(
        5,
        "Two to five distinct answers mapped to existing actions",
        [
            {"label": "German", "effect": "Use German", "action": "continue"},
            {"label": "English", "effect": "Use English", "action": "continue"},
        ],
        least=2,
    )
    recommended: int | None = Field(
        default=None,
        ge=0,
        description="The zero-based index of the option you would take yourself, if any; shown to the owner as "
        "Autonomous and checked before it is offered; only one that needs no change of the brief, and none on a "
        "reserved proposal",
        examples=[0],
    )


class Amend(Args):
    """A change you need to one brief item (TD-185): the shaper words it, a challenger and the owner judge it."""

    field: Literal["criterion", "ui", "visual", "check", "scope", "decision"] = Field(examples=["criterion"],
        description="The brief field: a criterion, the UI flag, a visual state, a person check, a scope line "
        "(constraint) or a brief decision (assumption)")  # fmt: skip
    key: str = Field(default="", max_length=300, examples=["AC-2"], description="The item as the brief names it: a "
        "criterion id, a state's name, a check's id, a scope line, a decision id; empty to add; for ui")  # fmt: skip
    text: str = Field(default="", max_length=1000, description="What it should say; empty with remove", examples=["x"])
    remove: bool = Field(default=False, description="true to remove the item")
    why: str = _f(500, "Why the approved wording is wrong and what the change keeps", "Tabs are not names")


class WrongPremise(Args):
    """``report_wrong_premise``: the brief or plan cannot be built as written, or the target has what is missing."""

    stage: Literal["brief", "plan", "target", "setup"] = Field(description=STAGES, examples=["plan"])
    reason: str = _f(1000, "What is wrong", "greet() already exists with another signature.")
    evidence: list[str] = _f(10, "Paths, lines or command output that show it", ["src/greet.ts:3 exports greet(a, b)"])
    amendment: list[Amend] = Field(default_factory=list, max_length=5, description="Only for stage brief, optional: "
        "the brief items to change; the shaper words them, a challenger judges, the owner decides most")  # fmt: skip


CASE = (
    "What it rests on: a source ID from your message, a colon and an exact quote from that source; or `check:` and "
    "the name of a deleted, skipped or weakened test, assertion or check"
)
CASE_EXAMPLE = "AC-1: the greeting is German"


class CasePremise(WrongPremise):
    """``report_wrong_premise`` in a code review or a plan challenge."""

    case: str = Field(
        default="", max_length=700, examples=[CASE_EXAMPLE], description=f"For brief, plan and target reports. {CASE}"
    )


class MissingTool(Args):
    """``report_missing_tool``: a tool, command or capability the step needs is missing or keeps failing."""

    tool: str = _f(100, "The tool, command or capability, by the name you tried", "docker")
    need: str = _f(300, "What you need it for", "Run the integration tests the task's checks name")
    error: str = _f(1000, "The exact error, or what happened when you tried", "zsh: command not found: docker")


class Finding(Args):
    """One problem the change must fix."""

    place: str = _f(300, "File and line or area", "src/greet.ts:4")
    problem: str = _f(500, "What is wrong, naming the criterion", "AC-1: English")
    fix: str = _f(500, "The change that resolves it", "Use Hallo")
    tasks: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="Final review only: the plan tasks it belongs to",
        examples=[["t2"]],
    )
    no_task: str = Field(default="", max_length=300, description="Final review only, when no plan task fits: why")


class Recheck(Args):
    """Your independent judgement of one finding a worker rejected (TD-176, TD-208)."""

    finding: str = _f(10, "The finding's key as your message lists it", "F2")
    upheld: bool | None = Field(
        default=None, description="true if the rejection is not acceptable (the finding still holds); false if it is"
    )
    reason: str = _f(1000, "Why, with evidence", "src/greet.ts:4 trims the name")


class ReviewResult(Args):
    """``submit_result`` for the review step."""

    verdict: Literal["pass", "fix"] = Field(
        description="pass when every criterion holds and nothing must change, else fix", examples=["pass"]
    )
    findings: list[Finding] = Field(
        default_factory=list,
        max_length=20,
        description="Each problem that must be fixed; empty for pass",
        examples=[[{"place": "src/greet.ts:4", "problem": "AC-1: English", "fix": "Use Hallo"}]],
    )
    covered_paths: list[str] = Field(
        default_factory=list,
        max_length=200,
        description="Paths you read, as reading evidence; for a visual review every screenshot file name",
        examples=[["packages/app/src/greet.ts"]],
    )
    rechecked: list[Recheck] = Field(
        default_factory=list,
        max_length=20,
        description="Only when your message lists rejected findings to judge: your verdict on each one listed",
        examples=[[{"finding": "F2", "upheld": False, "reason": "src/greet.ts:4 trims the name"}]],
    )


class Blocker(Finding):
    """One blocker of a code review or a plan challenge."""

    case: str = _f(700, CASE, CASE_EXAMPLE)


class CaseReviewResult(ReviewResult):
    """``submit_result`` for a code review or a plan challenge: blockers, and notes that never become work."""

    findings: list[Blocker] = Field(
        default_factory=list,
        max_length=20,
        description="Blockers only, each with its case; empty for pass",
        examples=[[{"place": "src/greet.ts:4", "problem": "AC-1: English", "fix": "Use Hallo", "case": CASE_EXAMPLE}]],
    )
    notes: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]] = Field(
        default_factory=list,
        max_length=20,
        description="Concerns that are no blockers: what you observed and why it matters, a sentence or two each, "
        "with no requested fix and nothing private; listed in the pull request. Not a report of what you checked",
        examples=[["The helper repeats a check its caller already makes."]],
    )


class Doubt(Args):
    """One screenshot the reviewer cannot judge, and what only the owner can decide about it."""

    place: str = _f(300, "The screenshot file name", "home-1280.png")
    question: str = _f(500, "What you cannot decide from the brief", "Is the greeting meant to wrap at 1280px?")


class VisualReviewResult(ReviewResult):
    """``submit_result`` for the visual review: a reviewer who cannot decide says so (N6)."""

    verdict: Literal["pass", "fix", "unsure"] = Field(  # type: ignore[assignment]
        description="pass, fix for a definite problem, or unsure when only the owner can decide", examples=["pass"]
    )
    doubts: list[Doubt] = Field(
        default_factory=list,
        max_length=10,
        description="For unsure: each screenshot you cannot judge and why; empty otherwise",
        examples=[[{"place": "home-1280.png", "question": "Is the greeting meant to wrap at 1280px?"}]],
    )


class CheckRecipe(Args):
    """``submit_result`` for check preparation: how the host starts the environment the owner checks."""

    command: str = _f(
        200, "The command that starts it, passing `{port}` to its server", "npm run preview -- --port {port}"
    )
    directory: str = _f(300, "Repository-relative directory to run it in", "packages/app")
    ready_url: str = _f(300, "Local URL that answers once it is ready, with `{port}`", "http://127.0.0.1:{port}/")
    summary: str = _f(1000, "How you verified it", "Ran it, fetched the page, stopped it")
    preparation: str = Field(
        default="",
        max_length=40,
        description="The id of the project's declared preparation option the check runs on",
        examples=["live-copy"],
    )
    reason: str = Field(
        default="",
        max_length=500,
        description="Why that option gives the check the data it needs",
        examples=["The empty cart state needs no live orders, so test data only"],
    )


class PlanTask(Args):
    """One ordered task of the plan."""

    title: str = _f(200, "What the task delivers", "Add farewell(name)")
    goal: str = _f(6000, "The criteria it meets and how the Builder knows it is done", "AC-1: farewell('Ada')")
    scope: list[str] = _f(20, "Repository-relative paths or directories where its work is expected", ["packages/app"])
    checks: list[str] = _f(100, "Package checks with literal test targets of the confirmed runner", [EXAMPLE_CHECK], 0)
    keeps: str = Field(
        default="",
        max_length=10,
        description="Only when your message names a replanned task: the earlier id of an unfinished task you repeat "
        "unchanged; empty otherwise",
        examples=["t4"],
    )
    changes: str = Field(
        default="",
        max_length=10,
        description="Only when your message names a replanned task: the earlier id of the task this one replaces; "
        "empty otherwise",
        examples=["t3"],
    )


class PlanResult(Args):
    """``submit_result`` for the plan step."""

    tasks: list[PlanTask] = _f(
        8,
        "Ordered tasks, each small enough for one Builder session",
        [{"title": "Add farewell", "goal": "AC-1", "scope": ["packages/app"], "checks": [EXAMPLE_CHECK]}],
        0,
    )
    removed: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Only when your message names a replanned task: the earlier ids of unfinished tasks you drop",
        examples=[["t5"]],
    )
    rejected: list[Rejection] = Field(
        default_factory=list,
        max_length=20,
        description="Only when your message lists challenger findings: those you judge wrong; the next challenger "
        "judges each",
        examples=[[{"finding": "F2", "reason": "t1's check npm test already covers AC-2: greet.test.ts:12"}]],
    )


def relative(path: str) -> bool:
    """Whether *path* is repository-relative and stays inside the repository."""
    p = PurePosixPath(path)
    return bool(path.strip()) and not p.is_absolute() and ".." not in p.parts and not path.startswith("~")


def within(path: str, scope: Sequence[str]) -> bool:
    """Whether *path* is one of the *scope* paths or lies under one; an empty or root scope holds every path."""
    parts = PurePosixPath(path).parts
    return not scope or any(parts[: len(s := PurePosixPath(p).parts)] == s for p in scope)


def check_plan(
    plan: PlanResult, tree: Worktree, checks: Sequence[str], scope: Sequence[str] = (), _packages: Pairs = ()
) -> list[str]:
    """Return field errors: checks the profile doesn't offer, a task naming none of them, scopes outside the brief."""
    errors = [f"changes: uncommitted files ({_few(tree.dirty)}); planning changes nothing"] if tree.dirty else []
    if not plan.tasks and not plan.removed:
        errors.append("tasks: empty - name at least one task, or list in `removed` the tasks a targeted plan drops")
    listed = ", ".join(f'"{c}"' for c in checks) or "none - the owner confirmed no check command for this package"
    brief = ", ".join(scope)
    for i, task in enumerate(plan.tasks):
        if checks and not task.checks:  # none offered: only a Change that creates the project plans so (#1275)
            errors.append(f"tasks[{i}].checks: name at least one check of the project profile - one of {listed}")
        errors += [
            f'tasks[{i}].checks: "{c}" is not a check of the project profile - ' + f"use one of {listed}"
            for c in task.checks
            if not check_hint.offered(c, checks)
        ]
        errors += [f"tasks[{i}].scope: {p} is not repository-relative" for p in task.scope if not relative(p)]
        errors += [
            f"tasks[{i}].scope: {p} is outside the approved brief scope {brief}; keep to the brief or "
            "report_wrong_premise to widen it"
            for p in task.scope
            if relative(p) and not within(p, scope)
        ]
    return errors


SUBMIT = Spec(
    "submit_result",
    "Submit this step's result once: after committing your work and running every task check on that commit. "
    "Delivery reads the commit from the worktree HEAD. A result that only rejects every finding needs neither.",
    BuildResult,
    "result",
)
MERGED = Spec("submit_result", f"{SUBMIT.description} This task merges another branch in: commit the merge only "
              "with this result, and say in `merge` what it did to behaviour.", MergedResult, "result")  # fmt: skip
ASK = Spec(
    "ask_question",
    "Propose one owner question with exact executable actions: a product choice (what he gets), or one proposal "
    "a decision reserves for him (lint, CI or hook configuration, security, project setup, a change of behaviour an "
    "`OWNER:` line states) as yes or no, in plain "
    "words. Delivery admits it before asking; a refusal returns field errors to you, and a question about getting a "
    "tool or check working stops the step instead. Mark the index of the option you would take yourself; "
    "a check recommendation "
    "names its exact declared check for a measured trial. Your step ends; it resumes with the refusal or answer.",
    AskQuestion,
    "ask",
)
PREMISE = Spec(
    "report_wrong_premise",
    "Report that the brief or plan is wrong, or that the task needs target-branch work this branch lacks, with "
    "evidence. Your step ends.",
    WrongPremise,
    "premise",
)
CASE_PREMISE = Spec(PREMISE.name, PREMISE.description, CasePremise, PREMISE.ending)
MISSING = Spec(
    "report_missing_tool",
    "Report a tool, command or capability you need that is missing or keeps failing, with the exact error. "
    "Delivery retries it, asks the owner to set it up, or plans without it. Your step ends.",
    MissingTool,
    "missing-tool",
)
SPECS = (SUBMIT, ASK, PREMISE, MISSING)
FIRST_LOOK = "submit_first_look"  # the design judge's own verdict, before the detector's findings reach it
SCAN_DESIGN = "scan_design"  # the builder's design detector on a UI Change (slice 7)
LOOKUP = "lookup_decisions"  # which decisions govern a question, answered by the picker (TD-456, TD-459)
PICKER = "picker"  # an SDK-only session whose one tool is its result (TD-459)
CURATOR = "curator"  # automatic memory curation: its memory tools, then its report as its result (item 5 slice 4)
# Sessions that judge with a verdict whatever their role, such as the reviewer's screenshot judgement (TD-108)
VERDICTS = frozenset({
    "visual-review", "design-review", "plan-challenge", "brief-challenge", "amendment-challenge",
    "amendment-prepare", "amendment-revise",  # the shaper's candidate: never asks, the owner is asked after it
})  # fmt: skip


def asks(role: str, *, judging: bool = False) -> bool:
    """Whether a session may ask; judges leave questions to Delivery."""
    return role not in JUDGES and not judging


def results(role: str, *, ui: bool = False, judging: bool = False) -> list[str]:
    """Delivery's tools a role's agent is offered: every step's own, the first look, the UI scan, the lookup."""
    if role in {PICKER, CURATOR, "quality-judge"}:
        return [SUBMIT.name]
    extra = [FIRST_LOOK] if role == "design-judge" else [SCAN_DESIGN] if role == "builder" and ui else []
    extra += [LOOKUP] if role in LOOKERS and not judging else []
    extra += [approval_tools.REQUEST.name, "judge_exceptions"] if approval_tools.offered(role, judging=judging) else []
    return [*(s.name for s in SPECS if s is not ASK or asks(role, judging=judging)), *extra]


REVIEW = Spec("submit_result", "Submit your review verdict once, after reading the diff.", ReviewResult, "result")
CASE_REVIEW = Spec(REVIEW.name, REVIEW.description, CaseReviewResult, REVIEW.ending)
BRIEF_REVIEW = brief_review.SUBMIT
VISUAL_REVIEW = Spec(
    "submit_result", "Submit your verdict once, after looking at each screenshot.", VisualReviewResult, "result"
)
RECIPE = Spec(
    "submit_result",
    "Submit the launch recipe and its preparation option once, after you stopped everything you started; leave "
    "your setup-file edits uncommitted.",
    CheckRecipe,
    "result",
)
PLAN = Spec("submit_result", "Submit the ordered plan once, after reading the code it touches.", PlanResult, "result")


@dataclass(frozen=True)
class Worktree:
    """What git shows in the worktree when a result arrives."""

    head: str
    base: str
    dirty: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()


def check_review(review: ReviewResult, tree: Worktree, *, visual: bool = False) -> list[str]:
    """Return field errors for a verdict that does not match its findings or, visual, skips a screenshot.

    A code review's coverage is the engine's own diff; its ``covered_paths`` is only logged evidence.
    """
    errors = []
    if review.verdict == "fix" and not review.findings:
        errors.append("findings: empty - a fix verdict names each problem with place, problem and fix")
    if review.verdict == "pass" and review.findings:
        errors.append("verdict: pass with findings - use fix, or drop findings that need no change")
    if review.verdict == "unsure" and not getattr(review, "doubts", None):
        errors.append("doubts: empty - an unsure verdict names each screenshot and what you cannot decide")
    if visual and (missing := sorted(set(tree.changed) - set(review.covered_paths))):
        errors.append(f"covered_paths: missing {_few(missing)} - look at every screenshot and list it")
    places = [f.place for f in review.findings] + [d.place for d in getattr(review, "doubts", [])]
    if visual and (unknown := sorted({p for p in places if p not in tree.changed})):
        errors.append(f"place: {_few(unknown)} is not a screenshot - name the screenshot file it is seen in")
    return errors


def check_recipe(recipe: CheckRecipe, tree: Worktree, root: Path, setup: Sequence[str] = ()) -> list[str]:
    """Return field errors for a recipe the host could not run: edits beyond *setup* globs, outside, not local."""
    if edits := [p for p in tree.dirty if not any(PurePosixPath(p).full_match(g) for g in setup)]:
        allowed = f"only the setup files {', '.join(setup)}" if setup else "nothing without a preparation option"
        errors = [f"changes: {_few(edits)} edited; you may edit {allowed} and no Change code - revert them"]
    else:
        errors = []
    where = (root / recipe.directory).resolve()
    if not (where.is_relative_to(root.resolve()) and where.is_dir()):
        errors.append(f'directory: {recipe.directory} is not a directory in the worktree - e.g. "packages/app"')
    if not LOCAL_URL.fullmatch(recipe.ready_url):
        errors.append('ready_url: must be local with the `{port}` placeholder, e.g. "http://127.0.0.1:{port}/"')
    return errors


def check_result(  # noqa: PLR0913, PLR0917 - the result, its worktree and four bounds
    args: Args,
    tree: Worktree,
    checks: Sequence[str],
    root: Path,
    scope: Sequence[str] = (),
    item: ItemRef | None = None,
    *,
    visual: bool = False,
    packages: Pairs = (),
) -> list[str]:
    """Return the field errors of one ``submit_result`` against the worktree the runner observed and the brief scope."""
    match args:
        case BuildResult():
            return check_build(args, tree, checks, item)
        case ReviewResult():
            return check_review(args, tree, visual=visual)
        case CheckRecipe():
            return check_recipe(args, tree, root)
        case PlanResult():
            return check_plan(args, tree, checks, scope, packages)
    return []
