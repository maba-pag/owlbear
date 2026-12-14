"""OwlBear's versions on this machine (self-update build §3, §4, §5.1; TD-239, TD-300, TD-354, TD-369).

Every fetch goes through ``~/.owlbear/repo.git``, a bare clone of OwlBear's repository. A version is an annotated
tag ``vMAJOR.MINOR`` or ``vMAJOR``, installed beside the others as a detached worktree ``~/.owlbear/versions/<tag>``
with its own environment, never moved. The machine takes the newest version of its channel above the highest one
ever active whose commit descends from the active one: never backwards. Preparing a version installs it, runs
its own ``selfcheck`` and installs its own Impeccable with its own interpreter: only then is it ready. Nothing here
switches the runtime.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from owlbear_delivery_next.git.command_failure import failed, failure
from owlbear_delivery_next.local_system import codebase, data_place, data_repo, leases, local_home
from owlbear_delivery_next.state_store import machine_settings, registry

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    type Descends = Callable[[str, str], bool]  # (older, newer): whether newer descends from older
    type Report = Callable[[str, str, str], None]  # (step, state, line): an update's progress

REPO = "repo.git"
TAG = re.compile(r"v(\d+)(?:\.(\d+))?")
FREE = 2 * 1024**3  # bytes an install needs free (§3)
FETCH, SYNC, CHECK, PACK = 120, 900, 300, 300  # seconds a fetch, an environment, a selfcheck and a pack may take
MANIFEST = "serve/delivery-next/src/owlbear_delivery_next/impeccable.json"  # the pack a version pins, in its tree
OLD_MANIFEST = "serve/delivery-next/src/owlbear_delivery_next/design_pack.json"  # its name before the Impeccable rename
FIRST_MAJOR = "v0.1"  # a major-only machine's version until v1.0 exists (TD-369)
ACTIVATED = ".activated"  # in a version's folder once the alias named it
type Number = tuple[int, int]


_log = logging.getLogger(__name__)


def _quiet(_step: str, _state: str, _line: str) -> None:
    """No one follows the install's steps."""


class VersionError(Exception):
    """A version that cannot be fetched, chosen, installed or checked; the text says why."""


class PackInstallError(VersionError):
    """A version built and checked whose Impeccable could not be installed: it is kept, only its pack is retried."""


@dataclass(frozen=True)
class Choice:
    """The version to take, or why none is taken."""

    tag: str
    commit: str
    notes: tuple[str, ...] = ()


def number(tag: str) -> Number | None:
    """A version tag's number, ``vN`` as ``(N, 0)``; None for any other name."""
    found = TAG.fullmatch(tag)
    return (int(found[1]), int(found[2] or 0)) if found else None


def versions(tags: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """The version tags among *tags* (name to commit), and what was left out: ``vN`` and ``vN.0`` must agree."""
    found = {t: c for t, c in tags.items() if number(t) is not None}
    notes = []
    for tag in [t for t in found if "." not in t]:
        twin = f"{tag}.0"
        if twin in found and found[twin] != found[tag]:
            notes.append(f"{tag} and {twin} name different commits; neither is taken")
            found.pop(tag)
            found.pop(twin)
    return found, notes


def candidates(tags: Mapping[str, str], channel: Literal["minor", "major"]) -> dict[str, str]:
    """The versions a machine on *channel* may take: every one, or the major ones (``v0.1`` until ``v1``)."""
    if channel == "minor":
        return dict(tags)
    majors = {t: c for t, c in tags.items() if "." not in t}
    return majors or {t: c for t, c in tags.items() if t == FIRST_MAJOR}


def choose(
    tags: Mapping[str, str], channel: Literal["minor", "major"], mark: Number | None, active: str, descends: Descends
) -> Choice | None:
    """The newest version to take, never backwards: above *mark* and descending from the *active* commit.

    A runtime ahead of the newest version waits for a later one.
    """
    found, notes = versions(tags)
    allowed = candidates(found, channel)
    newest = max(allowed, key=lambda t: number(t) or (0, 0), default="")
    if not newest or (mark is not None and (number(newest) or (0, 0)) <= mark):
        return Choice("", "", tuple(notes)) if notes else None
    if active and not descends(active, allowed[newest]):
        notes.append(f"{newest} does not descend from the running commit {active[:12]}; a later version is taken")
        return Choice("", "", tuple(notes))
    return Choice(newest, allowed[newest], tuple(notes))


def _git(*args: str, cwd: Path | None = None, timeout: float = FETCH) -> str:
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    verb = args[2] if args[0] == "-C" else args[1] if args[0].startswith("--git-dir=") else args[0]
    try:
        done = subprocess.run(  # noqa: S603 - a fixed git argument vector
            [shutil.which("git") or "git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True,
            timeout=timeout,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"git {verb} failed: {failure(exc)}"
        raise VersionError(msg) from exc
    return done.stdout.strip()


def _bare(path: Path) -> str:
    """Name the bare clone by ``--git-dir``: ``safe.bareRepository=explicit`` refuses one found from its folder."""
    return f"--git-dir={path}"


def repo() -> Path:
    """``~/.owlbear/repo.git``, cloned from OwlBear's repository the first time."""
    path = local_home.root() / REPO
    if not (path / "HEAD").is_file():
        keep_data(path)
        shutil.rmtree(path, ignore_errors=True)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _git("clone", "--bare", "--quiet", codebase.URL, str(path), timeout=FETCH * 5)
    return path


def fetch(path: Path) -> dict[str, str]:
    """Fetch ``main`` and every tag; each annotated version tag's name and the commit it peels to."""
    _git(_bare(path), "fetch", "--quiet", "--force", "--tags", "origin", "+refs/heads/main:refs/heads/main")
    listed = _git(_bare(path), "for-each-ref", "refs/tags", "--format=%(refname:short) %(objecttype)")
    named = [p[0] for p in (line.split() for line in listed.splitlines()) if p[1:] == ["tag"] and number(p[0])]
    found = {}
    for tag in named:  # peeled through every tag level; one naming no commit is no version
        with contextlib.suppress(VersionError):
            found[tag] = _git(_bare(path), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    return found


def descends(path: Path) -> Descends:
    """Whether a commit descends from another, in *path*."""

    def check(older: str, newer: str) -> bool:
        try:
            _git(_bare(path), "merge-base", "--is-ancestor", older, newer)
        except VersionError:
            return False
        return True

    return check


def active() -> tuple[str, str]:
    """The active version's tag (empty for a runtime that is no installed version) and commit; none without one.

    Raises:
        VersionError: A runtime is there but its commit cannot be read: nothing may be taken then.
    """
    runtime = local_home.root() / local_home.RUNTIME
    if not runtime.exists():
        return "", ""
    target = runtime.resolve()
    folder = local_home.root() / local_home.VERSIONS
    tag = target.name if runtime.is_symlink() and target.parent == folder.resolve() else ""
    return tag, _git("-C", str(runtime), "rev-parse", "HEAD")


def mark(tag: str) -> Number | None:
    """The highest version ever active: the alias's and ``machine.json``'s record of it, whichever is higher."""
    known = [n for n in (number(tag), number(registry.load().active)) if n is not None]
    return max(known) if known else None


def update_channel() -> Literal["minor", "major"]:
    """The machine's update channel, or the read failure that leaves it unknown."""
    settings = machine_settings.current()
    if settings.channel is None:
        raise VersionError(settings.notice)
    return settings.channel


def target(channel: Literal["minor", "major"] | None = None) -> Choice | None:
    """Fetch, then the version this machine would take now on *channel*, its own unless given; None when up to date."""
    channel = update_channel() if channel is None else channel
    path = repo()
    tags = fetch(path)
    tag, commit = active()
    return choose(tags, channel, mark(tag), commit, descends(path))


def install(choice: Choice, report: Report = _quiet) -> Path:
    """Install *choice* beside the others with its own environment, check it and install its pack; its folder.

    A failure removes what it made, except a failed pack: the version stays so only its pack is tried again.
    *report* hears each step's state and its line (an update's progress); a failed step's line is its whole failure,
    a tool's output included.

    Raises:
        VersionError: Too little free disk, or its worktree, environment or selfcheck failed.
        PackInstallError: Its Impeccable could not be installed; the version is not ready.
    """
    home = local_home.root()
    folder = home / local_home.VERSIONS / choice.tag
    if _installed(folder, choice.commit):
        report("getting", "done", f"{choice.tag} was fetched before")
        report("building", "done", "its environment was built before")
        if _checked(choice, folder, report, keep=True):  # installed and checked before: ready once its pack is too
            _packed(choice, folder, report)
            return folder
    report("getting", "running", f"fetching {choice.tag} at {choice.commit[:12]}")
    remove(folder)  # a partial or other install first, so it never holds the disk an install needs
    if shutil.disk_usage(home).free < FREE:
        msg = f"an update needs {FREE // 1024**3} GB free on {home}; it waits until there is"
        report("getting", "failed", msg)
        raise VersionError(msg)
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        _build(choice, folder, report)
    except PackInstallError:
        raise
    except VersionError as exc:
        try:
            remove(folder)
        except (OSError, VersionError) as cleanup:
            exc.add_note(f"removing the failed install also failed: {failure(cleanup)}")
        raise
    return folder


def _installed(folder: Path, commit: str) -> bool:
    """Whether *folder* is a worktree of ``repo.git`` at *commit* with its environment."""
    if not (folder / ".venv").is_dir():
        return False
    try:
        listed = _git(_bare(local_home.root() / REPO), "worktree", "list", "--porcelain")
        head = _git("-C", str(folder), "rev-parse", "HEAD")
    except VersionError:
        return False
    return head == commit and f"worktree {folder.resolve()}" in listed.splitlines()


def _build(choice: Choice, folder: Path, report: Report) -> None:
    try:
        _git(_bare(repo()), "worktree", "add", "--quiet", "--detach", str(folder), choice.commit)
    except VersionError as exc:
        report("getting", "failed", failure(exc))
        raise
    report("getting", "done", f"{choice.tag} at {choice.commit[:12]}")
    report("building", "running", "uv sync --locked")
    try:
        _sync(folder)
    except VersionError as exc:
        report("building", "failed", failure(exc))
        raise
    report("building", "done", "its environment is in place")
    _checked(choice, folder, report)
    _packed(choice, folder, report)


def _checked(choice: Choice, folder: Path, report: Report, *, keep: bool = False) -> bool:
    """Run its selfcheck, reported; whether it passed. A failure raises, unless *keep* (an install made before).

    Raises:
        VersionError: The selfcheck failed and *keep* is not set.
    """
    report("selfcheck", "running", f"{choice.tag} checks itself")
    if said := selfcheck(folder):
        report("selfcheck", "failed", said)
        if keep:
            return False
        msg = f"{choice.tag} failed its selfcheck: {said}"
        raise VersionError(msg)
    report("selfcheck", "done", "it passed")
    return True


def _packed(choice: Choice, folder: Path, report: Report) -> None:
    report("impeccable", "running", f"installing the Impeccable {choice.tag} pins")
    if said := pack(folder):
        report("impeccable", "failed", said)
        msg = f"{choice.tag}'s Impeccable could not be installed: {said}"
        raise PackInstallError(msg)
    report("impeccable", "done", "its Impeccable is in place")


def _sync(folder: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        msg = "uv is not on this machine's PATH"
        raise VersionError(msg)
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}}
    command = [uv, "sync", "--locked", "--quiet"]  # every workspace member, as the runtime is deployed
    try:
        subprocess.run(  # noqa: S603 - uv and fixed arguments
            command, cwd=folder, env=env, capture_output=True, text=True, check=True, timeout=SYNC
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"its environment could not be made: {failure(exc)}"
        raise VersionError(msg) from exc


def selfcheck(folder: Path) -> str:
    """Run the version's own ``selfcheck`` with its own interpreter; empty when it passed, else its whole failure."""
    python = folder / ".venv" / "bin" / "python"
    try:
        done = subprocess.run(  # noqa: S603 - the version's own interpreter and a fixed module
            [str(python), "-m", "owlbear_delivery_next", "selfcheck"], cwd=folder, capture_output=True, text=True,
            check=False, timeout=CHECK,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"it could not run: {failure(exc)}"
    return "" if done.returncode == 0 else failed(done)


def pack(folder: Path) -> str:
    """Install the version's own Impeccable with its own interpreter, from its own manifest; empty when in place."""
    python = folder / ".venv" / "bin" / "python"
    try:
        done = subprocess.run(  # noqa: S603 - the version's own interpreter and a fixed module
            [str(python), "-m", "owlbear_delivery_next", _command(folder), "--install"], cwd=folder,
            capture_output=True, text=True, check=False, timeout=PACK,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"it could not run: {failure(exc)}"
    return "" if done.returncode == 0 else failed(done)


def pins(commit: str) -> dict[str, Any]:
    """Impeccable the version at *commit* pins: its ``design_pack.json`` read from ``repo.git``, never installed.

    Raises:
        VersionError: The commit or its manifest is missing, or the manifest names no pack.
    """
    name, text = _manifest(commit)
    try:
        found = json.loads(text)
    except ValueError as exc:
        msg = f"{name} at {commit[:12]} is no JSON: {failure(exc)}"
        raise VersionError(msg) from exc
    if not isinstance(found, dict) or not isinstance(found.get("pack"), str):
        msg = f"{name} at {commit[:12]} names no Impeccable pack"
        raise VersionError(msg)
    return found


def _manifest(commit: str) -> tuple[str, str]:
    """The manifest's path and text at *commit*; a version from before the Impeccable rename has the old path."""
    bare = _bare(local_home.root() / REPO)
    try:
        return MANIFEST, _git(bare, "show", f"{commit}:{MANIFEST}")
    except VersionError:
        with contextlib.suppress(VersionError):
            return OLD_MANIFEST, _git(bare, "show", f"{commit}:{OLD_MANIFEST}")
        raise


def _command(folder: Path) -> str:
    """The command that installs the pack in the version at *folder*: ``design-pack`` before the Impeccable rename."""
    return "impeccable" if (folder / MANIFEST).is_file() else "design-pack"


def _holds_data(path: Path) -> Path | None:
    """The shared data *path* is, holds or lies in, read from the pointer alone; an unreadable pointer refuses."""
    try:
        return data_place.holds_data(path)
    except data_repo.DataRepoError as exc:
        msg = f"nothing is removed while the shared data's pointer cannot be read: {failure(exc)}"
        raise VersionError(msg) from exc


def keep_data(path: Path) -> None:
    """Refuse to remove *path* when it is, holds or lies in the shared data."""
    if kept := _holds_data(path):
        msg = f"{path} is not removed: it holds the shared data at {kept}; move it out with `owlbear data --move`"
        raise VersionError(msg)


def remove(folder: Path) -> None:
    """Remove an installed version's worktree and folder, if there is one; never one holding the shared data."""
    keep_data(folder)
    try:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(folder)
        bare = local_home.root() / REPO
        try:
            (bare / "HEAD").stat()
        except FileNotFoundError:
            return
        _git(_bare(bare), "worktree", "prune")
    except OSError as exc:
        msg = f"removing {folder} failed: {failure(exc)}"
        raise VersionError(msg) from exc


def prune() -> list[str]:
    """Remove versions two newer ones were active after, unless leased or needed by an open update."""
    folder = local_home.root() / local_home.VERSIONS
    current = (local_home.root() / local_home.RUNTIME).resolve()
    installed = {p: n for p in folder.glob("v*") if p.is_dir() and (n := number(p.name)) is not None}
    active = [n for p, n in installed.items() if (p / ACTIVATED).exists()]
    try:
        checkouts = {current}
    except ValueError as exc:
        msg = f"cannot read the checkouts still needed by machine updates: {failure(exc)}"
        raise VersionError(msg) from exc
    removed = []
    for path, found in sorted(installed.items(), key=lambda item: item[1]):
        if path.resolve() in checkouts or sum(n > found for n in active) < 2 or leases.held(path):  # noqa: PLR2004
            continue
        if kept := _holds_data(path):
            _log.warning("kept %s: it holds the shared data at %s; move it out with `owlbear data --move`", path, kept)
            continue
        retired = path.with_name(f".{path.name}-removing")  # a process starting from it from now on finds nothing
        path.rename(retired)
        if leases.held(retired):  # a lease taken between the look and the rename keeps it
            retired.rename(path)
            continue
        remove(retired)
        removed.append(path.name)
    return removed


def legacy() -> list[Path]:
    """The runtime folders the first update put away; the owner removes them (§3)."""
    return sorted(p for p in (local_home.root() / local_home.VERSIONS).glob("legacy-*") if p.is_dir())


def running() -> str:
    """The installed version the alias names, without asking git; empty for a runtime that is no such version."""
    runtime = local_home.root() / local_home.RUNTIME
    return runtime.resolve().name if runtime.is_symlink() and number(runtime.resolve().name) else ""


def report(say: Callable[[str], None], *, prepare: bool = False) -> int:
    """``owlbear versions``: the running version and the next one; with *prepare*, that one installed and checked."""
    tag, commit = active()
    say(f"running: {tag or 'no installed version'} at {commit[:12] or 'an unknown commit'}")
    try:
        choice = target()
    except (VersionError, registry.RegistryError) as exc:
        say(f"the versions could not be read: {failure(exc)}")
        return 1
    for note in choice.notes if choice else ():
        say(f"  {note}")
    if choice is None:
        say("up to date: no newer version of this machine's channel")
        return 0
    if not choice.tag:
        say("no version to take now")
        return 0
    say(f"next: {choice.tag} at {choice.commit[:12]}")
    if not prepare:
        return 0
    try:
        folder = install(choice)
    except VersionError as exc:
        say(failure(exc))
        return 1
    say(f"{choice.tag} is installed and checked in {folder}; nothing switched to it")
    return 0
