"""Read decisions from the data clone and save them in one Git commit under its lock."""

from __future__ import annotations

import stat
import time
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING

from owlbear_decisions import DecisionError, Scope, State, decision_path, read, snapshot, write
from owlbear_decisions.snapshot import CONFLICT, read_repo
from owlbear_decisions.storage import check_write, kind, parse
from owlbear_decisions.validate import check
from owlbear_delivery_next.change_flow.worktree import status_paths
from owlbear_delivery_next.git import command_failure
from owlbear_delivery_next.local_system import storage_io
from owlbear_delivery_next.local_system.data_repo import SAVE_SECONDS, DataRepoError
from owlbear_delivery_next.state_store import decision_cache
from owlbear_delivery_next.state_store.decision_errors import (  # noqa: F401 - the store's errors, read through it
    READ,
    REPAIR,
    SAVING,
    SET_UP,
    SET_UP_PROJECT,
    DecisionsUnavailable,
    Unsettled,
    settled,
    unavailable,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from owlbear_decisions import Decision, Snapshot
    from owlbear_delivery_next.local_system.data_repo import DataRepo

    type Placed = tuple[Decision, Path, str | None]  # a decision, its layer's folder and its expected revision

LATE = "not saved: the save could not start before the chat stopped waiting for it; nothing was written"
ADMIT_BY: ContextVar[float | None] = ContextVar("admit_by", default=None)
UPSTREAM = "@{upstream}"
DECISION_PATHS = ":(glob)**/decisions/*.md"
_saving = Lock()
_now = partial(time.clock_gettime, time.CLOCK_MONOTONIC)


@dataclass
class _SaveActivity:
    running: int = 0
    started: int = 0


_activity = _SaveActivity()


def saving() -> tuple[int, int]:
    """The number of saves writing or publishing now, and the number that have reached that point."""
    with _saving:
        return _activity.running, _activity.started


@dataclass(frozen=True)
class DataView:
    """A project's snapshot and the data commit (`HEAD`) it was read at."""

    snapshot: Snapshot
    commit: str


@dataclass(frozen=True)
class Receipt:
    """What became of one save: each step reported apart, read back from the files and Git."""

    id: str
    saved: bool
    commit: str
    committed: bool = False
    published: bool = False
    active: bool = False
    revision: str = ""
    conflict: bool = False
    notice: str = ""


def _checkout(shared: DataRepo | None) -> DataRepo:
    if shared is None:
        msg = "there is no shared data repository, so there are no decisions to work by"
        raise DecisionsUnavailable(msg, SET_UP)
    try:
        mode = shared.root.stat().st_mode
    except FileNotFoundError, NotADirectoryError:
        mode = 0
    except OSError as exc:
        msg = f"the shared data repository {shared.root} cannot be read: {command_failure.failure(exc)}"
        raise DecisionsUnavailable(msg, READ) from exc
    if not stat.S_ISDIR(mode):
        msg = f"the shared data repository {shared.root} is not a folder on this machine"
        raise DecisionsUnavailable(msg, SET_UP)
    return shared


def _head(shared: DataRepo) -> str:
    said = shared.git("rev-parse", "--show-toplevel", "HEAD")
    lines = said.stdout.splitlines()
    if said.returncode or len(lines) != 2 or lines[0] != str(shared.root.resolve()):  # noqa: PLR2004 - top, HEAD
        top = "it is not the top folder of a Git checkout with a commit"
        why = command_failure.failed(said) if said.returncode else top
        msg = f"Git cannot read the shared data repository {shared.root}: {why}"
        raise DecisionsUnavailable(msg)
    return lines[1]


def _project(shared: DataRepo, project: str) -> None:
    """The project's folder exists once the project is set up (it holds its claim); without it nothing is known."""
    folder = shared.root / project
    try:
        mode = kind(folder)
    except OSError as exc:
        msg = f"{folder} cannot be read: {command_failure.failure(exc)}"
        raise DecisionsUnavailable(msg, READ) from exc
    if mode is None:
        msg = f"the project {project} has no folder in {shared.root}, so its decisions cannot be told from none"
        raise DecisionsUnavailable(msg, SET_UP_PROJECT)
    if not stat.S_ISDIR(mode):
        msg = f"{folder} is not a folder, so its decisions cannot be read"
        raise DecisionsUnavailable(msg, READ)


def _files(shared: DataRepo, project: str) -> Snapshot:
    if project:
        _project(shared, project)
    try:
        seen = snapshot(shared.root, project)
    except OSError as exc:
        msg = f"the decisions in {shared.root} cannot be read: {command_failure.failure(exc)}"
        raise DecisionsUnavailable(msg, READ) from exc
    return seen


def _usable(seen: Snapshot, project: str) -> Snapshot:
    if bad := seen.unreadable:
        named = "; ".join(f"{f.path}: {f.message}" for f in bad)
        msg = f"{len(bad)} file(s) among the decisions of {project or 'Global'} cannot be used: {named}"
        raise DecisionsUnavailable(msg, READ)
    return seen


def _rebasing(shared: DataRepo, unknown: DecisionsUnavailable) -> bool:
    try:
        return shared.rebasing()
    except DataRepoError as exc:
        msg = f"{unknown}: {command_failure.failure(exc)}"
        raise DecisionsUnavailable(msg, unknown.action) from exc


def _paired(shared: DataRepo, project: str) -> DataView:
    """Pair the cached files with HEAD. A read that a commit crossed is made once more; a rebase refuses it."""
    msg = "a rebase is active or unknown, so the decisions are unavailable; resolve it in Git first"
    moved = "the decisions or rebase state changed while they were read, so they are not settled; read them again"
    for _ in range(2):  # a save moves HEAD once, at its commit
        commit = _head(shared)
        if _rebasing(shared, DecisionsUnavailable(msg)):
            raise Unsettled(msg)
        seen = decision_cache.files(shared, project, commit, _files)
        if _rebasing(shared, DecisionsUnavailable(moved, READ)):
            raise Unsettled(moved, READ)
        if _head(shared) == commit:
            return DataView(seen, commit)
    raise Unsettled(moved, READ)


def load(shared: DataRepo | None, project: str) -> DataView:
    """The Global layer and *project*'s layers as the checkout holds them, with its commit; never pulls.

    A file in those layers that is not a usable decision raises `DecisionsUnavailable`: the rules it holds are
    unknown, so nothing may run as if it were absent. Findings stay in the snapshot for the caller to judge. A read
    that meets a save's unsettled state says the save is in progress while its writer holds the lock (`settled`).
    """
    root = _checkout(shared)

    def read() -> DataView:
        view = _paired(root, project)
        _usable(view.snapshot, project)
        return view

    return settled(root, read)


def refresh(shared: DataRepo | None) -> str:
    """Rebase the checkout on its remote under the lock; why it did not, else nothing. Uncommitted work blocks it."""
    shared = _checkout(shared)
    try:
        with shared.locked():
            if shared.rebasing():
                return "not refreshed: a rebase is in progress in the checkout; finish or abort it first"
            status = shared.git("status", "--porcelain", "--untracked-files=no")
            if status.returncode:
                why = command_failure.failed(status)
                msg = f"Git cannot read the shared data repository {shared.root}: {why}"
                raise DecisionsUnavailable(msg)
            if changed := status.stdout.splitlines():
                return f"not refreshed: {len(changed)} uncommitted file(s) in {shared.root}; the next save publishes"
            failed, _ = _catch_up(shared)
    except (DataRepoError, OSError) as exc:  # a lock or attributes file that cannot be opened too
        raise unavailable(exc) from exc
    return f"not refreshed from the remote: {failed}" if failed else ""


def _layer(root: Path, decision: Decision) -> Path:
    if decision.scope is Scope.GLOBAL:
        return root
    folder = root / decision.project
    return folder / "changes" / decision.change if decision.scope is Scope.CHANGE else folder


def _join(*parts: str) -> str:
    return "; ".join(filter(None, parts)).encode("utf-8", "backslashreplace").decode("utf-8")


def save(shared: DataRepo | None, decision: Decision, *, expected_revision: str | None, message: str) -> Receipt:
    """Write *decision* if the remote's file is at *expected_revision* (None: a new file), publish it and validate.

    The receipt is read back before the repository's lock is released.
    """
    return save_all(shared, [(decision, expected_revision)], message=message)[0]


def save_all(shared: DataRepo | None, items: Sequence[tuple[Decision, str | None]], *, message: str) -> list[Receipt]:
    """Check every revision, then commit the files together and read receipts under the clone's lock."""
    shared = _checkout(shared)
    try:
        with shared.locked():
            return _save_all(shared, [(d, _layer(shared.root, d), expected) for d, expected in items], message)
    except DataRepoError as exc:
        raise unavailable(exc) from exc
    except OSError as exc:
        ids = ", ".join(d.id for d, _ in items)
        msg = f"{ids} could not be written in {shared.root}: {command_failure.failure(exc)}"
        raise DecisionsUnavailable(msg, READ) from exc


def _catch_up(shared: DataRepo) -> tuple[str, bool]:
    """Fetch and rebase if behind; why it failed and whether the tracking branch is still ahead."""
    until = time.monotonic() + SAVE_SECONDS
    fetched = shared.git("fetch", "-q", until=until)
    count = shared.git("rev-list", "--count", f"HEAD..{UPSTREAM}", until=until)
    behind = not count.returncode and count.stdout.strip() != "0"
    if fetched.returncode or count.returncode:
        return command_failure.failed(fetched if fetched.returncode else count), behind
    why = shared.rebase(until) if behind else ""
    return why, bool(why)


def _save_all(shared: DataRepo, items: list[Placed], message: str) -> list[Receipt]:
    if not items:
        return []
    decisions = [d for d, _, _ in items]
    try:
        rebasing = shared.rebasing()
    except DataRepoError as exc:
        return [Receipt(d.id, saved=False, commit="", notice=f"{command_failure.failure(exc)}, so nothing was written")
                for d in decisions]  # fmt: skip
    if rebasing:
        said = "a rebase is in progress in the checkout, so nothing was written; the owner finishes or aborts it"
        return [Receipt(d.id, saved=False, commit="", notice=said) for d in decisions]
    _head(shared)
    failed, behind = _catch_up(shared)
    if failed and behind:
        return [
            Receipt(d.id, saved=False, commit="", notice=f"not saved: {failed}; nothing was written") for d in decisions
        ]
    notice = f"not checked against the remote: {failed}" if failed else ""
    if refused := _refusals(shared, items):
        return _refused(shared, decisions, refused, notice)
    return _admitted_save(shared, items, message, notice)


def _admitted_save(shared: DataRepo, items: Sequence[Placed], message: str, notice: str) -> list[Receipt]:
    with _saving:
        _activity.running += 1
        _activity.started += 1
    try:
        if (deadline := ADMIT_BY.get()) is not None and _now() >= deadline:
            return [Receipt(d.id, saved=False, commit="", notice=LATE) for d, _, _ in items]
        return _write_publish(shared, items, message, notice)
    finally:
        with _saving:
            _activity.running -= 1


def _refusals(shared: DataRepo, items: Sequence[Placed]) -> dict[str, str]:
    found = {}
    for decision, folder, expected in items:
        path = decision_path(decision, folder)
        try:
            before = read(path) if path.exists() else None
            check_write(before, decision, expected)
        except DecisionError as exc:
            found[decision.id] = str(exc)
            continue
        if before is None or before.state is not State.IN_FORCE:
            continue
        if decision.state is State.SPENT and before.scope is Scope.PROJECT and decision.scope is Scope.PROJECT:
            seen = _usable(_files(shared, before.project), before.project)
            if not seen.active(before.id):
                found[before.id] = f"{before.id}: completion authority is no longer active or clear"
        elif decision.state is State.REPLACED:
            seen = _usable(_files(shared, before.project), before.project)
            if targets := {f.involves[1] for f in seen.findings_for(before.id) if f.rule == CONFLICT}:
                findings = check(read_repo(shared.root, before.project).entries)
                rivals = {f.involves[0] for f in findings if f.rule == CONFLICT and f.involves[1] in targets} - {
                    before.id
                }
                found[before.id] = (
                    f"{before.id} competes with {', '.join(sorted(rivals))} for the same decision: keep one first"
                )
    return found


def put_aside(shared: DataRepo) -> list[str]:
    """Stash uncommitted decision files in the clone. The caller holds its lock."""
    if shared.rebasing():  # the owner's rebase, with what he staged in it, is left alone
        return []
    status = shared.git("status", "--porcelain", "-z", "--untracked-files=all", "--", DECISION_PATHS)
    if status.returncode:
        msg = f"cannot read uncommitted decisions in {shared.root}: {command_failure.failed(status)}"
        raise DataRepoError(msg)
    paths = status_paths(status.stdout.split("\0"))
    if paths:
        stashed = shared.git(
            "stash",
            "push",
            "--include-untracked",
            "-m",
            f"OwlBear: uncommitted decisions ({', '.join(paths)})",
            "--",
            DECISION_PATHS,
        )
        if stashed.returncode:
            msg = f"cannot put aside {', '.join(paths)} in {shared.root}: {command_failure.failed(stashed)}"
            raise DataRepoError(msg)
    return paths


def _write_publish(shared: DataRepo, items: Sequence[Placed], message: str, notice: str) -> list[Receipt]:
    decisions = [d for d, _, _ in items]
    try:
        write_batch(items, shared.root)
    except (DecisionError, OSError) as exc:
        why = f"not saved: {command_failure.failure(exc)}"
    else:
        paths = [decision_path(d, folder) for d, folder, _ in items]
        why = shared.commit(paths, message)
        if not why:  # committed: the push, and what it says, no longer decide whether the save stands
            return _receipts(shared, decisions, _join(shared.publish(paths, message), notice))
        why = why.replace("saved, but not committed:", "not saved:", 1)
    try:
        stashed = put_aside(shared)
    except DataRepoError as exc:
        why = _join(why, str(exc))
    else:
        if stashed:
            why = _join(why, f"put aside in a Git stash in {shared.root}: {', '.join(stashed)}")
    head = _head(shared)
    return [Receipt(d.id, saved=False, commit=head, notice=_join(why, notice)) for d in decisions]


def write_batch(items: Sequence[Placed], root: Path) -> None:
    """Write in order; an error stops the batch before it can commit."""
    for decision, folder, expected in items:
        storage_io.make_dirs(decision_path(decision, folder).parent)
        write(decision, folder, expected, root=root)


def _refused(shared: DataRepo, decisions: list[Decision], refused: dict[str, str], behind: str) -> list[Receipt]:
    others = f"not saved: {', '.join(sorted(refused))} was refused, and these saves go together or not at all"
    return [
        Receipt(d.id, saved=False, commit=_head(shared), notice=_join(refused.get(d.id, others), behind))
        for d in decisions
    ]


def _receipts(shared: DataRepo, decisions: list[Decision], said: str) -> list[Receipt]:
    views = {project: _paired(shared, project) for project in dict.fromkeys(d.project for d in decisions)}
    until = time.monotonic() + SAVE_SECONDS
    return [_receipt(shared, views[d.project], d, said, until) for d in decisions]


def _receipt(shared: DataRepo, view: DataView, decision: Decision, said: str, until: float) -> Receipt:
    """Git attests commitment and publication; the working files attest activity."""
    rel = decision_path(decision, _layer(shared.root, decision)).relative_to(shared.root).as_posix()
    revision = decision.revision
    committed = revision_at(shared, view.commit, rel, until) == revision
    published = committed and revision_at(shared, UPSTREAM, rel, until) == revision
    commit = last_commit(shared, rel, until) if committed else view.commit
    entry = view.snapshot.get(decision.id)
    if entry is None:
        return Receipt(
            decision.id,
            saved=True,
            commit=commit,
            committed=committed,
            published=published,
            notice=_join(said, "the file is gone"),
        )
    held = entry.decision.revision
    ours = held == revision
    found = view.snapshot.findings_for(decision.id)
    conflict = not ours or entry.decision.conflict or any(f.rule == CONFLICT for f in found)
    return Receipt(
        decision.id,
        saved=True,
        commit=commit,
        committed=committed,
        published=published,
        active=not conflict and view.snapshot.complete and view.snapshot.active(decision.id),
        revision=held,
        conflict=conflict,
        notice=_join(said, _why(view.snapshot, decision.id, ours=ours, conflict=conflict)),
    )


def _why(seen: Snapshot, decision_id: str, *, ours: bool, conflict: bool) -> str:
    if not ours:
        return f"{decision_id} holds another revision than this save wrote; the owner resolves it"
    if conflict:
        return "in conflict with another in-force successor; the owner resolves it"
    if found := seen.findings_for(decision_id):
        return f"not active: {found[0].rule}: {found[0].message}"
    if seen.unreadable:
        return f"not active: {seen.unreadable[0].path}: {seen.unreadable[0].message}"
    return ""


def revision_at(shared: DataRepo, ref: str, rel: str, until: float) -> str:
    """The revision of the decision file *rel* at *ref*; nothing when Git holds no valid one there."""
    shown = shared.git("show", f"{ref}:{rel}", until=until)
    if shown.returncode:
        return ""
    try:
        return parse(shown.stdout).revision
    except DecisionError:
        return ""


def last_commit(shared: DataRepo, rel: str, until: float) -> str:
    """The commit that last changed *rel* on `HEAD`."""
    return shared.git("log", "-1", "--format=%H", "HEAD", "--", rel, until=until).stdout.strip()
