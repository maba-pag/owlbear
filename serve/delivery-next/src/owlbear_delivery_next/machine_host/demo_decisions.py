"""The demo's example decisions: Global's and OwlBear's own, recorded over the past eight weeks.

``seed`` writes them into the demo's shared data checkout, each dated some days before the demo's start, with every
origin and the states in force, draft and retired, and publishes them; the example projects get none. Without them
the Decisions page's Global and OwlBear views could not be read, since OwlBear's folder would not exist.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, write
from owlbear_delivery_next.project_host.decision_routes import OWLBEAR

if TYPE_CHECKING:
    from pathlib import Path

    from owlbear_delivery_next.local_system.data_repo import DataRepo

D, P, A = Origin.DECIDED, Origin.APPROVED, Origin.AUTONOMOUS
type Example = tuple[int, Origin, State, str, str]
# (days before the start, origin, state, title, statement); at most 48 days, so all stay in the page's eight weeks.
# A replaced decision is replaced by the one that follows it.
GLOBAL: tuple[Example, ...] = (
    (0, D, State.IN_FORCE, "Answer in plain words", "Answers to the owner use plain words, no logs or test names."),
    (2, A, State.DRAFT, "Keep changelogs short", "A changelog entry says what changed for the user in one line."),
    (5, P, State.IN_FORCE, "One question at a time", "Ask the owner one decision per question."),
    (9, A, State.IN_FORCE, "Prefer standard controls", "Pages use the design system's own controls."),
    (12, D, State.WITHDRAWN, "Weekly status mail", "Send the owner a status mail every Friday."),
    (16, P, State.IN_FORCE, "Tests beside the code", "Each package keeps its tests in its own tests folder."),
    (23, A, State.SPENT, "Rename the main branch", "Rename every repository's default branch to main."),
    (30, D, State.REPLACED, "Releases on Mondays", "Release only on Mondays."),
    (29, D, State.IN_FORCE, "Releases any weekday", "Release on any weekday once CI is green."),
    (44, P, State.IN_FORCE, "No secrets in files", "Credentials live in the keychain, never in a file."),
)
OWNED: tuple[Example, ...] = (
    (1, A, State.IN_FORCE, "Lint once", "Lint runs once per commit, in CI and in the hook."),
    (3, D, State.IN_FORCE, "Pages need no build", "The pages stay plain HTML, CSS and JavaScript."),
    (8, P, State.DRAFT, "Show build dates", "The footer shows the build date of the running version."),
    (15, A, State.WITHDRAWN, "Cache answers for a day", "Cache model answers for a day."),
    (20, D, State.IN_FORCE, "Data stays in files", "Shared data stays in plain files under Git."),
    (27, P, State.IN_FORCE, "Retry a step twice", "A failed step is retried twice before it stops."),
    (36, A, State.SPENT, "Move tests to the new runner", "Move every test to the new runner."),
    (48, D, State.IN_FORCE, "Work in worktrees", "Each Change is built in a worktree of its own."),
)


def seed(shared: DataRepo, start: datetime) -> None:
    """Write Global's and OwlBear's example decisions, dated back from *start*, and publish them."""
    _write(shared.root, GLOBAL, start, Scope.GLOBAL, "")
    _write(shared.root / OWLBEAR, OWNED, start, Scope.PROJECT, OWLBEAR)
    if why := shared.publish([shared.root / "decisions", shared.root / OWLBEAR], "decisions: the demo's examples"):
        msg = f"the demo's example decisions could not be published: {why}"
        raise RuntimeError(msg)


def _write(folder: Path, examples: tuple[Example, ...], start: datetime, scope: Scope, project: str) -> None:
    replaced = ""
    for days, origin, state, title, statement in examples:
        at = start - timedelta(days=days)
        links = (Link(type=LinkType.REPLACES, target=replaced),) if replaced and state is State.IN_FORCE else ()
        d = Decision(
            id=new_id(at, seed=f"{project}/{title}"), title=title, statement=statement, scope=scope, project=project,
            origin=origin, actor="owner" if origin is D else "shaper", state=state, links=links, created_at=at,
        )  # fmt: skip
        write(d, folder)
        replaced = d.id if state is State.REPLACED else ""
