"""Delivery settings resolve field by field: project, this machine, Global, then recommendations.

Only ``None`` inherits. False, zero and empty lists are explicit overrides.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args, overload

from owlbear_memory.recommended import CURATOR_THRESHOLD, OUTSTANDING_BOOST, PREFLIGHT_CAP
from pydantic import ConfigDict, Field, field_validator, model_validator

from owlbear_delivery_next.change_contracts.models import Context, Effort, Record, Role
from owlbear_delivery_next.change_contracts.preparation import DataPermissions, Preparation
from owlbear_delivery_next.change_contracts.profile_record import named
from owlbear_delivery_next.change_contracts.round_records import RoundPolicy
from owlbear_delivery_next.change_contracts.visual_records import (
    DesignFailures,  # noqa: TC001 - pydantic resolves it at runtime
)
from owlbear_delivery_next.github import account
from owlbear_delivery_next.github.provider import MergeMethod

CONFIG_FORMAT = 23  # 3 renamed the designer to design-judge (TD-169); 4 minutes; 5 PR labels; 6 subagents; 7 sessions;
# 8 the test reviewer and curator roles; 9 the watcher's role and switch; 10 no code defaults; 11 Global's machine part;
# 12 the watcher became the Spotter (role and settings), with the retro roles (2026-10-25);
# 13 the five unset-by-default preferences and their one-time import marker;
# 14 the Spotter's on/off switch and its four categories' actions replace its mode (2026-10-26);
# 15 no window runtime settings: its switches, visibility and tool categories go (2026-10-26);
# 16 credit limits per look and run replace the daily budgets, written into Global once (2026-10-27);
# 17 the user-config switches for Delivery steps (2026-10-27);
# 18 the machine's three update check intervals (D-01M63CCVRK8ZKFENY9F4A2K11A);
# 19 Copilot Memory in Delivery's sessions (D-01M69EBRBBW97001KZ43C0BJM1);
# 20 the shell guard's level (D-01M6DX04FRP680Z4GGHK5B9VRC);
# 21 the memory values Global holds: the ratings' points, the stale factor, the purge age and the recall limits;
# 22 the account a project's GitHub writes are made by (TD-402);
# 23 the shaper's wait before Delivery starts a missing brief challenge (D-01M6P1685N1R5W2PPV5SHKR2H0)
ROLES: tuple[Role, ...] = tuple(
    role
    for role in get_args(Role.__value__)
    if role
    not in {"repairer", "updater", "auditor", "project-auditor", "audit-verifier", "spotter", "retro", "retro-review"}
)
type SettingsRole = Literal[*ROLES]
type Source = Literal["default", "global", "machine", "project", "builder"]
type Channel = Literal["minor", "major"]  # every minor version, or major versions only (TD-300)
type Curate = Literal["off", "on", "paused"]  # an automatic curation trigger: off, on, or on even while paused
HOURS = 720  # the longest update check interval: 30 days
WIDTHS = (1280, 2400)  # the allowed screenshot width range (R7)
MINUTES = (1, 480)  # the allowed session time limit range (TD-286)
DAY = 1440  # the longest wait, in minutes, before Delivery starts a missing brief challenge
LABEL = 50  # GitHub's longest label name
PURGE_DAYS = 3650  # the longest wait before a deleted memory entry's files are purged: ten years
type Worth = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]  # what a memory rating is worth


class Agent(Record):
    """One agent's settings in a layer; ``None`` inherits."""

    model_config = ConfigDict(extra="forbid", strict=True)

    model: str | None = None
    effort: Effort | None = None
    context: Context | None = None
    max_rounds: int | None = None  # TD-209: the challenge loops of this role's work
    max_findings: int | None = None
    last_round_at: int | None = None
    ask_owner_at: int | None = None
    minutes: int | None = None  # TD-286: one session's total running time
    subagents: bool | None = None  # TD-374, TD-376: its sessions may start built-in subagents
    challenge_wait: int | None = Field(default=None, ge=1, le=DAY)  # the shaper's: minutes before a brief challenge

    @field_validator("model")
    @classmethod
    def _named(cls, v: str | None) -> str | None:
        return None if v is None else named(v)

    @field_validator("minutes")
    @classmethod
    def _minutes(cls, v: int | None) -> int | None:
        if v is not None and not MINUTES[0] <= v <= MINUTES[1]:
            raise ValueError(f"minutes must be {MINUTES[0]} to {MINUTES[1]}")  # noqa: EM102, TRY003
        return v


class FinalReview(Record):
    """The final review's round values in a layer; ``None`` inherits, down to the builder's (TD-211)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_rounds: int | None = None
    max_findings: int | None = None
    last_round_at: int | None = None
    ask_owner_at: int | None = None


class Prefs(Record):
    """The five merge, cleanup and polling preferences (R15); each layer may set any, none has a code default."""

    model_config = ConfigDict(extra="forbid", strict=True)

    merge_method: MergeMethod | None = Field(default=None, strict=False)  # the API sends the enum's value as text
    delete_remote_branch: bool | None = None
    ci_poll_seconds: int | None = None
    ci_start_window_seconds: int | None = None
    ask_before_merge: bool | None = None


PREF_KEYS: tuple[str, ...] = tuple(Prefs.model_fields)


class Layer(Record):
    """A project's overrides; also the base of the global layer."""

    model_config = ConfigDict(extra="forbid", strict=True)

    format: int = CONFIG_FORMAT
    prefs: Prefs | None = None  # R15: layered per field, project over machine over global; never a code default
    agents: dict[SettingsRole, Agent] = Field(default_factory=dict)
    widths: list[int] | None = None
    preparations: list[Preparation] | None = None  # TD-96: the project's test-copy options, owner-declared
    data: DataPermissions | None = None  # TD-96: the owner's standing permissions for those test copies
    design_failures: DesignFailures | None = None  # TD-78: a design judge's fail goes back, or to the owner
    final_review: FinalReview | None = None  # TD-211
    pr_labels: list[str] | None = None  # TD-308: on every PR OwlBear opens; a project's list replaces the global one
    pr_marker: bool | None = None  # TD-308: the "Opened by OwlBear Delivery" line, switched per project
    # D-01M5YE4P5317N1HWD0QN6N05E0: Delivery steps load the owner's own instructions and skills; no code default
    load_user_instructions: bool | None = None
    load_user_skills: bool | None = None
    load_user_memory: bool | None = None  # D-01M69EBRBBW97001KZ43C0BJM1: Copilot Memory in Delivery's sessions
    github_account: str | None = None  # TD-402: a login, or ``repository-owner``; the account of GitHub writes
    sessions: int | None = Field(default=None, ge=1)  # TD-336: agent sessions at once in a project, layered

    @field_validator("format")
    @classmethod
    def _current(cls, v: int) -> int:
        if v != CONFIG_FORMAT:
            raise ValueError(f"a layer is written in format {CONFIG_FORMAT}")  # noqa: EM102, TRY003
        return v

    @field_validator("pr_labels")
    @classmethod
    def _labels(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and (len(set(v)) < len(v) or any(not 0 < len(x) <= LABEL or x != x.strip() for x in v)):
            msg = f"labels must be distinct, each 1 to {LABEL} characters without outer spaces"
            raise ValueError(msg)
        return v

    @field_validator("github_account")
    @classmethod
    def _account(cls, v: str | None) -> str | None:
        if v is not None and v != account.REPOSITORY_OWNER and not account.LOGIN.fullmatch(v):
            msg = f"the GitHub account is a login or {account.REPOSITORY_OWNER}"
            raise ValueError(msg)
        return v

    @field_validator("widths")
    @classmethod
    def _widths(cls, v: list[int] | None) -> list[int] | None:
        if v is not None and (not v or any(not WIDTHS[0] <= w <= WIDTHS[1] for w in v)):
            raise ValueError(f"widths must be a non-empty list, each {WIDTHS[0]} to {WIDTHS[1]}")  # noqa: EM102, TRY003
        return v

    @field_validator("preparations")
    @classmethod
    def _distinct(cls, v: list[Preparation] | None) -> list[Preparation] | None:
        if v is not None and len({o.id for o in v}) < len(v):
            raise ValueError("preparation option ids must be distinct")  # noqa: EM101, TRY003
        return v


class WideLayer(Layer):
    """A layer above the project, global or this machine's: project-only settings are refused (TD-96, TD-308)."""

    @field_validator("preparations", "data")
    @classmethod
    def _project_only(cls, v: object) -> object:
        if v is not None:
            raise ValueError("test preparation is a project setting")  # noqa: EM101, TRY003
        return v


class MachineValues(Record):
    """Machine overrides stored in Global or in this machine's ``machine.json``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    channel: Channel | None = None
    update_when_idle: bool | None = None  # TD-288
    update_while_paused: bool | None = None
    curate_after_merge: Curate | None = None  # automatic memory curation per trigger (the owner, 2026-10-23)
    curate_when_idle: Curate | None = None
    sessions: int | None = Field(default=None, ge=1)  # TD-336: agent sessions at once on the machine, all projects
    update_check_hours_owlbear: int | None = Field(default=None, ge=1, le=HOURS)


class MemoryValues(Record):
    """Global-only settings for ranking, listing, reading and purging lessons.

    ``None`` inherits the recommendation. Recall reads the global file at each request.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    outstanding_boost: Worth | None = None  # what an "outstanding" rating adds to an entry's score
    purge_days: int | None = Field(default=None, ge=0, le=PURGE_DAYS)  # days a deleted entry waits before its files go
    preflight_cap: int | None = Field(default=None, ge=1)  # lessons a session is told to read at most
    preflight_budget: int | None = Field(default=None, ge=1)  # characters the first-message list may use


class GlobalLayer(WideLayer):
    """The global settings; the curator's threshold and the memory values are global only (TD-400)."""

    curator_threshold: int | None = Field(default=None, ge=50, le=100)  # percent: the curator decides alone at or above
    memory: MemoryValues | None = None
    machine: MachineValues | None = None  # every machine's settings, each machine may set its own


class MachineLayer(WideLayer):
    """This machine's preferences, local in ``~/.owlbear``, between the global and the project layer (TD-336)."""


class Effective(Record):
    """One agent's resolved settings, including any overrides for unused fields."""

    model: str
    effort: Effort
    context: Context
    max_rounds: int | None
    max_findings: int | None
    last_round_at: int | None
    ask_owner_at: int | None
    minutes: int
    subagents: bool
    challenge_wait: int | None

    @model_validator(mode="after")
    def _rounds(self) -> Effective:
        values = self.model_dump(include=set(RoundPolicy.model_fields))
        if None not in values.values():
            RoundPolicy.model_validate(values)
        return self


LOOPED: tuple[Role, ...] = ("shaper", "planner", "builder")
_AGENTS: dict[Role, tuple[str, Effort, int]] = {
    "planner": ("claude-opus-5.5", "high", 30),
    "builder": ("claude-opus-5.5", "medium", 40),
    "reviewer": ("gpt-6.1-sol", "xhigh", 20),
    "challenger": ("gpt-6.1-sol", "high", 20),
    "design-judge": ("claude-opus-5.5", "high", 20),
    "preparer": ("claude-haiku-5.5", "low", 30),
    "shaper": ("claude-opus-5.5", "medium", 40),
    "picker": ("gpt-6.1-sol", "medium", 10),
    "curator": ("gpt-6.1-sol", "high", 20),
    "quality-judge": ("gpt-6.1-sol", "high", 15),
}
_ROUNDS = RoundPolicy(max_rounds=3, max_findings=10, last_round_at=4, ask_owner_at=7)
RECOMMENDED = GlobalLayer(
    agents={
        role: Agent(
            model=model,
            effort=effort,
            context="long" if role in ("design-judge", "shaper") else "default",
            minutes=minutes,
            subagents=True,
            challenge_wait=15 if role == "shaper" else None,
            **(_ROUNDS.model_dump() if role in LOOPED else {}),
        )
        for role, (model, effort, minutes) in _AGENTS.items()
    },
    widths=[1280, 1920, 2400],
    design_failures="ask",
    pr_labels=[],
    pr_marker=True,
    load_user_instructions=False,
    load_user_skills=False,
    load_user_memory=False,
    github_account=account.REPOSITORY_OWNER,
    sessions=2,
    curator_threshold=CURATOR_THRESHOLD,
    memory=MemoryValues(
        outstanding_boost=OUTSTANDING_BOOST,
        purge_days=30,
        preflight_cap=PREFLIGHT_CAP,
        preflight_budget=8000,
    ),
    prefs=Prefs(
        merge_method=MergeMethod.SQUASH,
        delete_remote_branch=False,
        ci_poll_seconds=20,
        ci_start_window_seconds=300,
        ask_before_merge=False,
    ),
    machine=MachineValues(
        channel="minor",
        update_when_idle=True,
        update_while_paused=True,
        curate_after_merge="on",
        curate_when_idle="on",
        sessions=4,
        update_check_hours_owlbear=3,
    ),
)


class Settings(Record):
    """Effective settings with the source of each value."""

    agents: dict[Role, Effective]
    widths: list[int]
    preparations: list[Preparation] = Field(default_factory=list)
    data: DataPermissions = Field(default_factory=DataPermissions)
    design_failures: DesignFailures
    final_review: RoundPolicy
    pr_labels: list[str]
    pr_marker: bool
    load_user_instructions: bool
    load_user_skills: bool
    load_user_memory: bool
    github_account: str
    sessions: int
    prefs: Prefs
    curator_threshold: int
    memory: MemoryValues
    sources: dict[str, Source]

    def agent(self, role: Role) -> Effective:
        """The role's resolved settings."""
        return self.agents[role]


BASE: GlobalLayer | None = None  # a test layer between Global and the recommendations


@overload
def pref(settings: Settings, key: Literal["merge_method"]) -> MergeMethod: ...


@overload
def pref(settings: Settings, key: Literal["delete_remote_branch", "ask_before_merge"]) -> bool: ...


@overload
def pref(settings: Settings, key: Literal["ci_poll_seconds", "ci_start_window_seconds"]) -> int: ...


def pref(settings: Settings, key: str) -> MergeMethod | bool | int:
    """One effective preference."""
    return getattr(settings.prefs, key)


def _pick(key: str, sources: dict[str, Source], *values: tuple[Source, object]) -> object:
    """The first non-null value, recording its source."""
    for source, value in values:
        if value is not None:
            sources[key] = source
            return value
    return None


def resolve(glob: GlobalLayer | None, project: Layer, machine: MachineLayer | None = None) -> Settings:
    """Resolve each field from explicit overrides before taking the recommendation."""
    glob, sources = glob or GlobalLayer(), dict[str, Source]()
    here = machine or MachineLayer()
    layers: list[tuple[Source, Layer]] = [("project", project), ("machine", here), ("global", glob)]
    global_layers: list[tuple[Source, GlobalLayer]] = [("global", glob)]
    if BASE is not None:
        global_layers.append(("default", BASE))
    global_layers.append(("default", RECOMMENDED))
    layers.extend(global_layers[1:])
    roles = {
        role: {
            name: _pick(f"agents.{role}.{name}", sources, *((s, getattr(layer.agents.get(role) or Agent(), name))
                                                                for s, layer in layers))
            for name in Effective.model_fields
        }
        for role in ROLES
    }  # fmt: skip
    general = {
        key: _pick(key, sources, *((s, getattr(layer, key)) for s, layer in layers))
        for key in (
            "widths",
            "design_failures",
            "pr_labels",
            "pr_marker",
            "load_user_instructions",
            "load_user_skills",
            "load_user_memory",
            "github_account",
            "sessions",
        )
    }
    general["curator_threshold"] = _pick(
        "curator_threshold", sources, *((s, layer.curator_threshold) for s, layer in global_layers)
    )
    held = [(s, layer.memory or MemoryValues()) for s, layer in global_layers]
    memory = {
        name: _pick(f"memory.{name}", sources, *((s, getattr(values, name)) for s, values in held))
        for name in MemoryValues.model_fields
    }  # global only, like the curator's threshold
    prep = _pick("preparations", sources, ("project", project.preparations), ("default", []))
    data = _pick("data", sources, ("project", project.data), ("default", DataPermissions()))
    final = {
        name: _pick(
            f"final_review.{name}",
            sources,
            *((s, getattr(layer.final_review or FinalReview(), name)) for s, layer in layers),
            ("builder", roles["builder"][name]),
        )
        for name in RoundPolicy.model_fields
    }
    prefs = {
        key: _pick(f"prefs.{key}", sources, *((s, getattr(layer.prefs or Prefs(), key)) for s, layer in layers))
        for key in PREF_KEYS
    }
    return Settings(
        **general,
        memory=MemoryValues.model_validate(memory),
        prefs=Prefs.model_validate(prefs),
        agents={r: Effective.model_validate(v) for r, v in roles.items()},
        preparations=prep,
        data=data,
        final_review=RoundPolicy.model_validate(final),
        sources=sources,
    )
