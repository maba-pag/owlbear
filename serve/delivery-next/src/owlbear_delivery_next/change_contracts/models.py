"""Delivery-next state records for one Change (D3 §3.1 to §3.3)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from owlbear_delivery_next.change_contracts.amendment_records import Amending, Amendment
from owlbear_delivery_next.change_contracts.brief_review import BriefRead
from owlbear_delivery_next.change_contracts.decision_records import (
    BriefDecision,
    Decision,
    DecisionBaseline,
    Published,
)
from owlbear_delivery_next.change_contracts.env_records import Environment, HandOver, Recipe
from owlbear_delivery_next.change_contracts.held_records import HeldRecord, PendingChild
from owlbear_delivery_next.change_contracts.merge_records import CiBasis, Episode, Pullback, QueueClaim, ReleaseLook
from owlbear_delivery_next.change_contracts.option_records import Inputs, OptionAction, OptionProof, PendingQuestion
from owlbear_delivery_next.change_contracts.round_records import Dispute, LeftOpen, ReviewNote, RoundLoop
from owlbear_delivery_next.change_contracts.spend import Spend
from owlbear_delivery_next.change_contracts.tool_use import ToolUse
from owlbear_delivery_next.change_contracts.visual_records import (
    OwnerCriterion,
    ShapingCapture,
    VisualResult,
    VisualRound,
    VisualStep,
)

FORMAT = 10
DETAIL = 60000  # one review batch: up to 20 new and 20 owner-decided findings of about 1,300 characters

type Actor = Literal["you", "delivery", "github"]
type Channel = Literal["status-view", "chat"]
# Includes historical role names for stored profiles: repairer, updater and auditor.
type Role = Literal[
    "planner", "builder", "reviewer", "challenger", "design-judge", "preparer", "shaper", "updater",
    "picker", "curator", "spotter", "retro", "retro-review", "auditor", "project-auditor",
    "audit-verifier", "quality-judge", "repairer",
]  # fmt: skip
type Effort = Literal["low", "medium", "high", "xhigh", "max"]
type Context = Literal["default", "long"]  # the model's default context tier, or its long-context tier
type Move = Literal["done", "pause", "abandon", "retry", "accept", "repair", "reconsider", "another", "rebuild",
                    "amend"]  # fmt: skip
type AnswerKind = Literal["event", "clarification", "brief_change"]  # its relayer's class of a worker's answer


class StepKind(StrEnum):
    """The steps of a Change."""

    SHAPE = "shape"
    PLAN = "plan"
    BUILD = "build"
    REVIEW = "review"
    PUBLISH = "publish"
    FOLLOW = "follow"
    CHECK = "check"
    MERGE = "merge"
    CLEANUP = "cleanup"


class Exit(StrEnum):
    """The five exits, plus pending on a named external condition."""

    DONE = "done"
    RETRY = "retry"
    ASK = "ask"
    BACK = "back"
    STOP = "stop"
    PENDING = "pending"


class ErrorKind(StrEnum):
    """The fifteen error kinds; every cause key starts with one."""

    AUTH = "auth"
    POLICY = "policy"
    TOOLING = "tooling"
    NETWORK = "network"
    CAPACITY = "capacity"
    PROJECT_ENV = "project-env"
    CHECKS = "checks"
    COMMIT_POLICY = "commit-policy"
    RESULT = "result"
    LIVENESS = "liveness"
    SCOPE = "scope"
    CONFLICT = "conflict"
    REVIEW = "review"
    GATE = "gate"
    STATE = "state"


class Waiting(StrEnum):
    """Pending conditions; none consumes budget."""

    CHAT = "chat"
    CI = "ci"
    CHECK_START = "check-start"
    REVIEWER = "reviewer"
    OWNER_ACTION = "owner-action"
    PERSON_CHECK = "person-check"
    GITHUB = "github"
    NETWORK = "network"


class Record(BaseModel):
    """Strict base: unknown fields are a format error, not silently dropped."""

    model_config = ConfigDict(extra="forbid")


class Criterion(Record):
    """One acceptance criterion; its version is a review and check input."""

    id: str
    text: str
    version: int = 1


VISUAL = "visual"  # the reserved check-step task id of the engine's visual check


class VisualState(Record):
    """One page state the visual check renders: a path under the preview root, steps, and what it must show."""

    name: str
    path: str
    expect: str
    steps: list[VisualStep] = Field(default_factory=list)
    version: int = 1


class BriefRecipe(Record):
    """How shaping and the visual check start the target's preview: the command, where, and the URL that answers.

    ``command`` passes ``{port}`` to its server and ``ready_url`` holds ``{port}``: Delivery picks it per launch.
    """

    command: str
    directory: str
    ready_url: str


class Brief(Record):
    """The user's brief: the current draft, the approved version, and each approved version's content."""

    version: int = 0
    approved_version: int | None = None
    approved_at: datetime | None = None
    challenged: int | None = None  # the version of the last clean read
    requested: int | None = None  # the version being read
    approve_if_clean: int | None = None  # the version the owner approves once its challenge raises nothing (#986)
    title: str = ""
    outcome: str = ""
    problem: str = ""  # the problem the owner brought, as the shaper summarised it and he confirmed
    scope: list[str] = Field(default_factory=list)
    non_goals: list[str] = Field(default_factory=list)
    decisions: list[BriefDecision] = Field(default_factory=list)
    criteria: list[Criterion] = Field(default_factory=list)
    ui: bool = False
    visual: list[VisualState] = Field(default_factory=list)
    recipe: BriefRecipe | None = None  # how the target's pages render, established in shaping
    preparation: str = ""  # the declared test preparation option the shaping capture runs on
    specified: list[str] = Field(default_factory=list)  # criteria, states and checks the owner stated (TD-179)
    approved: list[Brief] = Field(default_factory=list)
    checks: list[PersonCheck] = Field(default_factory=list)  # an approved version's person checks (TD-185)
    reference: int | None = None  # the version weakening is judged from; None: the first approved one (TD-185)


class Intent(Record):
    """The user's words and the flags read at every step boundary."""

    words: str = ""
    paused_at: datetime | None = None
    pause_reason: str = ""
    abandoned_at: datetime | None = None
    hold: bool = False


class PersonCheck(Record):
    """One person-only check declared in the brief."""

    id: str
    criteria: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    expect: str = ""
    visual: bool = False  # the person judges how the UI looks
    served: bool = True  # False: done in the owner's editor, terminal or desktop app, with no served app
    paths: list[str] = Field(default_factory=list)
    procedure: int = 1
    environment: list[str] = Field(default_factory=list)
    answer: Answer | None = None


def _unset(value: object) -> bool:
    return not value


class Option(Record):
    """One answer option; ``next`` names the step it leads to, or ``done``, ``pause``, ``abandon`` or ``retry``.

    ``label`` is its whole wording, which answers and the answer console read; ``short`` names the pick and
    ``effect`` says what picking it does, both unset on an option saved before them.
    """

    id: str
    label: str
    next: StepKind | Move | None = None
    action: OptionAction | None = None
    proof: OptionProof | None = None
    short: str = Field(default="", exclude_if=_unset)
    effect: str = Field(default="", exclude_if=_unset)


HEADLINE = 300  # the most characters a question's headline holds
PARTS = 4  # the most labelled parts a question holds


class Part(Record):
    """One labelled fact the owner needs to decide a question."""

    label: str
    text: str


class Answer(Record):
    """How and when a question or person-only check was answered; a check also records pass and inputs."""

    option: str | None = None
    text: str = ""
    channel: Channel = "status-view"
    at: datetime
    passed: bool | None = None
    inputs: Inputs | None = None
    tasks: list[str] = Field(default_factory=list)  # the plan tasks a final retry rebuilds (TD-217)
    kind: AnswerKind | None = None  # TD-461: set on a worker question's answer only
    statement: str = ""  # a clarification's confirmed intent: a Change decision once checked within the brief
    superseded_at: datetime | None = None  # a later owner request retired this unchecked intent, not its history


class Question(Record):
    """A durable question; its answer is delivered to a session, and its cause clears once the effect is observed.

    ``text`` is its whole wording. A question asked from this format on also reads as a ``headline`` (what is to be
    decided and why now), labelled ``parts`` with the facts needed, and complete ``details``; one saved before them
    has none, and saving it again keeps exactly its saved fields.
    """

    id: str = ""
    step: StepKind
    kind: Literal["decision"] = "decision"
    text: str
    headline: str = Field(default="", exclude_if=_unset)
    parts: list[Part] = Field(default_factory=list, exclude_if=_unset)
    details: str = Field(default="", exclude_if=_unset)
    options: list[Option] = Field(default_factory=list)
    cause: str | None = None
    repair: list[Task] = Field(default_factory=list)  # a review round gate's pending repair, built only on its Fix
    answer: Answer | None = None
    delivered_at: datetime | None = None
    effect_observed_at: datetime | None = None
    shaping_version: int | None = None
    recommended: str | None = None
    subject: Literal["product", "reserved", "internal"] | None = None  # after approval: #1062 (change_flow.asking)
    follows: str = ""  # the question whose cause a worker's re-ask or a repair's proposal asks about again (#1064)
    ci_basis: CiBasis | None = None

    @property
    def awaiting_answer(self) -> bool:
        """A settled question takes no further answer, even when settled without an answer record."""
        return self.answer is None and self.effect_observed_at is None

    def unshaped(self) -> list[str]:
        """What keeps this question from being created as a new one; empty when its headline and parts hold.

        Never checked on load: a question saved before headlines stays as it is.
        """
        errors = []
        if not self.headline.strip():
            errors.append("headline: empty - say what is to be decided and why now")
        elif len(self.headline) > HEADLINE:
            errors.append(f"headline: {len(self.headline)} characters - at most {HEADLINE}")
        if not 1 <= len(self.parts) <= PARTS:
            errors.append(f"parts: {len(self.parts)} - one to {PARTS} labelled parts")
        errors += [f"parts[{i}]: a part needs a label and a text" for i, p in enumerate(self.parts)
                   if not (p.label.strip() and p.text.strip())]  # fmt: skip
        return errors


class ItemRef(Record):
    """The pull-request conversation item a task answers, at the version of its human comments it was opened for."""

    id: str
    kind: Literal["comment", "review", "thread"]
    version: str
    task: str  # the conversation task; its review repairs carry the same reference
    url: str = ""
    bot: bool = False  # written by a GitHub App account

    @property
    def notice(self) -> bool:
        """A bot's comment or review: the only item a builder may leave without a reply (TD-30)."""
        return self.bot and self.kind != "thread"


class Response(Record):
    """How the Builder handled a conversation task; ``commit`` is the worktree HEAD of its accepted result."""

    how: Literal["fixed", "answered", "no-action"]
    text: str = Field(max_length=3000)
    commit: str | None = None


class Handling(Record):
    """One conversation item handled at ``version``, recorded once its reply was observed."""

    item: str
    kind: Literal["comment", "review", "thread"]
    url: str = ""
    version: str
    how: Literal["fixed", "answered", "no-action"]
    text: str = ""
    commit: str | None = None
    task: str
    reply_id: str | None = None
    resolved: bool = False
    reposts: int = 0
    at: datetime


class Task(Record):
    """One plan task; fix tasks are appended without a new plan version."""

    id: str
    title: str
    scope: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    origin: Literal["plan", "review", "ci", "pr-feedback", "person-check", "integration"] = "plan"
    detail: str = Field(default="", max_length=DETAIL)  # a review batch's findings, CI log tail, thread, instruction
    done: bool = False
    fixes: str | None = None  # the task whose review findings this fix task resolves
    base: str | None = None  # HEAD when the task's build first started; its changes are measured from here
    spans: list[str] = Field(default_factory=list)  # each build session's `start..end`: its own commits (TD-210)
    item: ItemRef | None = None  # the conversation item a pr-feedback task answers
    response: Response | None = None  # the Builder's handling of that item
    built_by: str = ""  # the session whose build Delivery accepted last (TD-123)
    resume: str = ""  # a review repair's producing session, given its one repair chance; "" starts fresh
    earlier: str = Field(default="", max_length=2000)  # that session's accepted work, for a fresh fallback (TD-175)
    disputes: list[Dispute] = Field(default_factory=list)  # findings of this repair task its builder rejected


class Plan(Record):
    """Ordered tasks of one plan version."""

    version: int = 1
    tasks: list[Task] = Field(default_factory=list)


def free_id(tasks: list[Task], offset: int = 0) -> str:
    """A task id none of *tasks* holds: after the highest numbered one, *offset* further on; ids can be sparse."""
    numbers = [int(t.id[1:]) for t in tasks if t.id[:1] == "t" and t.id[1:].isdigit()]
    return f"t{max(numbers, default=0) + 1 + offset}"


class Report(Record):
    """A builder's or reviewer's wrong-premise report, whole: its stage, reason, every evidence entry and case."""

    role: Literal["builder", "reviewer"]
    stage: str
    reason: str
    evidence: list[str] = Field(default_factory=list)
    case: str = ""  # a reviewer's: what the report rests on


class Return(Record):
    """A return to planning that concerns one plan task: the plan as it stood and what sent it back.

    ``task`` is the replanned plan task (``moves.subject_of`` of the stopped step's task). The source is a builder's or
    reviewer's ``report``, or the id of the owner-approved ``amendment`` the planner reads from ``Change.amendments``.
    ``version`` is the version of that ``plan``. A ``whole`` record plans the whole plan again: the planner's marks
    are ignored. ``changed`` (changed and new ids) and ``removed`` are the marks of its last targeted plan.
    """

    task: str
    plan: list[Task] = Field(default_factory=list)
    report: Report | None = None
    amendment: str = ""
    version: int = 0
    whole: bool = False
    changed: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)


class Review(Record):
    """One review verdict and its recorded inputs; ``task`` is None for the final review."""

    task: str | None = None
    commit: str
    inputs: Inputs
    verdict: Literal["pass", "fix"]
    tree: str  # the reviewed tree; ``inputs.paths`` hold the engine-computed covered blobs
    findings: list[str] = Field(default_factory=list)  # every accepted finding, complete
    brief: int  # the brief version it judged; a final review stands for that version only (TD-185)


class Step(Record):
    """The one current step; ``mode`` qualifies it, such as ``final`` for a final review or ``abandon`` for cleanup."""

    kind: StepKind
    task: str | None = None
    mode: str | None = None
    attempt: int = 1
    started_at: datetime | None = None
    session: str | None = None
    resumed: str = ""  # the planner session that had its repair chance after a plan challenge (TD-123)
    repair: str = ""  # the planner session whose repair chance is in flight until its plan is accepted
    question_errors: list[str] = Field(default_factory=list)


class Outcome(Record):
    """Exactly one exit or pending condition per step attempt."""

    exit: Exit
    cause: str | None = None
    reason: str = ""
    who: Actor = "delivery"
    waiting: Waiting | None = None
    wake_at: datetime | None = None
    question: str | None = None
    denial: str | None = None
    challenged: bool = False  # the plan challenge's findings sent the plan back (TD-188)
    evidence_apart: bool = Field(default=False, exclude_if=_unset)  # a usage gate whose question holds it in details
    at: datetime


class Score(Record):
    """How far one work failure got: failing checks or findings, satisfied criteria, finding identities."""

    failing: int = 0
    satisfied: int = 0
    findings: list[str] = Field(default_factory=list)


class Budget(Record):
    """Count of one cause and the premise it was counted under; environment causes keep an episode instead."""

    count: int = 0
    premise: str = ""
    task: str | None = None
    at: datetime | None = None
    signature: str = ""  # the last failure's stable signature
    counts: dict[str, int] = Field(default_factory=dict)  # work failures per normalised signature
    progress: Score | None = None  # the best score of the current streak
    alternative: bool = False  # the one different approach was tried for this cause
    since: datetime | None = None  # start of an environment episode
    attempts: int = 0  # attempts in that episode; never budget


class Budgets(Record):
    """Per-cause retries, review rounds per subject and re-plans per Change."""

    causes: dict[str, Budget] = Field(default_factory=dict)
    rounds: dict[str, int] = Field(default_factory=dict)
    loops: dict[str, int] = Field(default_factory=dict)  # every round ever, never reset: the progress display (TD-97)
    replans: int = 0


class MergeConsent(Record):
    """Consent to merge one exact head; void when the PR head differs."""

    head: str
    at: datetime
    channel: Channel = "status-view"
    delta: str = ""


class Stop(Record):
    """One action, its actor and the condition that resumes the step.

    ``reason`` is its whole text. A stop recorded from this format on also holds it apart: the ``explanation``, the
    sentence that says why Delivery stopped, and the ``evidence`` behind it, empty where there is none. One recorded
    before has no explanation; its reason is never split. ``logged`` holds the texts its step logged whole apart
    from its reason, each one the explanation and evidence show (`asking.shows`). ``first`` is what the owner must do
    before its ``action``, where the stop names it apart.
    """

    kind: ErrorKind
    reason: str
    explanation: str = Field(default="", exclude_if=_unset)
    evidence: str = Field(default="", exclude_if=_unset)
    logged: list[str] = Field(default_factory=list, exclude_if=_unset)
    first: str = Field(default="", exclude_if=_unset)
    action: str
    actor: Actor = "you"
    resume: str
    at: datetime


class Names(Record):
    """Names only; heads always come from git."""

    branch: str = ""
    target: str = ""
    worktree: str = ""
    pr: int | None = None  # kept to find a merged or closed PR; its state is always read from GitHub
    labelled: int | None = None  # the PR the project's labels were added to, once (TD-308)
    preserved: list[str] = Field(default_factory=list)


class Overlap(Record):
    """Paths this Change's plan shares with another Change's scope: information, never a question (D7)."""

    other: str
    paths: list[str] = Field(default_factory=list)


class Change(Record):
    """The whole durable record of one Change."""

    format: int = FORMAT
    slug: str = Field(pattern=r"^[^.]+$")  # a dot could name another Change's read-only worktree
    handle: str = ""  # host-issued short handle for chat tools (T2), e.g. c3
    profile_version: int = 0
    intent: Intent = Field(default_factory=Intent)
    brief: Brief = Field(default_factory=Brief)
    checks: list[PersonCheck] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    plan: Plan | None = None
    returned: Return | None = Field(default=None, exclude_if=_unset)  # while it plans after a one-task return
    overlaps: list[Overlap] = Field(default_factory=list)  # recorded with each plan kept: accepted or challenged
    reviews: list[Review] = Field(default_factory=list)
    step: Step = Field(default_factory=lambda: Step(kind=StepKind.SHAPE))
    outcome: Outcome | None = None
    accepted_holds: list[str] = Field(default_factory=list)  # held results recorded with this Change's result (RUN-04)
    counted_holds: list[str] = Field(default_factory=list)  # held results whose usage and tool calls the Change counts
    held_fallback: HeldRecord | None = None  # a held result the held file could not keep, with its gate (RUN-04)
    pending_child: PendingChild | None = None  # a paid challenge of a durable parent step, until it settles (RUN-04)
    counted_children: list[str] = Field(default_factory=list)  # paid child sessions counted with their settlement
    budgets: Budgets = Field(default_factory=Budgets)
    consent: MergeConsent | None = None
    queue: QueueClaim | None = None  # TD-226: Delivery's open enqueue attempt
    queue_seen: str = ""  # the last merge-queue removal event Delivery handled
    missing: Episode | None = None
    lag: Episode | None = None  # GitHub's PR head behind a pushed branch head
    stop: Stop | None = None
    blocked: Stop | None = None  # host-owned: a process survives in the worktree, so no writer starts
    env: Environment | None = None
    recipe: Recipe | None = None
    handover: HandOver | None = None  # a not-served check's hand-over: the commit the owner checks it at
    visual: VisualResult | None = None
    before: VisualResult | None = None  # the states at the merge-base, captured by each visual check; never gates
    shaped: ShapingCapture | None = None  # the current draft's pages, captured in shaping; approval waits for it
    reference: ShapingCapture | None = None  # the approved version's shaping pictures: the design reference
    visual_rounds: list[VisualRound] = Field(default_factory=list)  # TD-78: two judges per round
    owner_criteria: list[OwnerCriterion] = Field(default_factory=list)  # TD-79: checked by every later round
    waived: dict[str, str] = Field(default_factory=dict)  # TD-341: criteria the owner accepted unmet, by their text
    amendments: list[Amendment] = Field(default_factory=list)  # TD-185: every amendment and how it ended
    amending: Amending | None = None  # the amendment running before the stopped step
    loops: dict[str, RoundLoop] = Field(default_factory=dict)  # TD-208: each subject's challenge loop
    brief_read: BriefRead | None = None
    left: list[LeftOpen] = Field(default_factory=list)  # every finding left open after approval, as it happened
    review_notes: list[ReviewNote] = Field(default_factory=list)
    names: Names = Field(default_factory=Names)
    spend: Spend = Field(default_factory=Spend)
    tool_use: ToolUse = Field(default_factory=ToolUse)  # C-28 T8: how agents' Delivery tool calls went
    finished_at: datetime | None = None
    release_look: ReleaseLook | None = None
    pullback: Pullback | None = None
    pull_requested: datetime | None = None  # the owner asked to pull the target again
    handled: list[Handling] = Field(default_factory=list)  # pull-request conversation items, oldest first
    tests: None = None  # Stored records hold tests: null; test curation is parked, see PARKED.md.
    pending_question: PendingQuestion | None = None
    decisions_baseline: DecisionBaseline | None = None  # pinned at brief approval (TD-419 slice 4)
    decisions_unpinned_at: datetime | None = None  # approved while unreadable: the owner confirms the set to pin
    decisions_published: list[Published] = Field(default_factory=list)  # the brief's project ones (TD-453)
