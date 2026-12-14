"""Delivery's settings in the shared data repository (TD-57, TD-59, TD-64, TD-98, TD-128).

`data_place` locates the checkout. Global settings live at its root; each project claims a folder by repository
identity, keeping its chosen name across clones and machines. Saves commit and push under one repository-wide lock,
reporting every failure. Hosts pass their view through ``OWLBEAR_DATA``; runners find project folders by their claims.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from owlbear_delivery_next.git import command_failure
from owlbear_delivery_next.local_system import curation_apply, git_run

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

CONFIG, CLAIM, MEMORY = "config.json", "repository", "memory"
LOCK = "owlbear-delivery.lock"  # in the checkout's Git folder
VIEW = "OWLBEAR_DATA"  # the host's view for its runners: the repository's path, or empty for none
# Delivery's locks, temporary files, retained calibration screenshots and the backlog migration's journal
EXCLUDE = (".*.lock", ".tmp-*", "*/visual/*/*.png", ".backlog-migration.json")
# Git never combines two versions of one decision file, in any rebase of the checkout: such a rebase stops (TD-424)
ATTRIBUTES = ("**/decisions/*.md -merge",)
GIT_SECONDS, LOCK_SECONDS, SAVE_SECONDS, PENDING_SECONDS = 10, 20, 45, 4  # a save answers within the page's 60 s
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_log = logging.getLogger(__name__)
_HOLDING = threading.local()  # the lock files this thread holds through `DataRepo.locked`


_EXPLICIT = 2  # an explicit push: one remote and one source:destination
_UPSTREAM = "@{upstream}"


class _UnknownError(Exception):
    """Git could not determine the push destination."""


def _run(repo: DataRepo, until: float | None, *args: str) -> str:
    said = repo.git(*args, until=until)
    if said.returncode:
        raise _UnknownError(command_failure.failed(said))
    return said.stdout


def _lines(out: str, what: str) -> list[str]:
    """Git's newline-terminated values, each kept whole, spaces included; output Git did not terminate is unknown."""
    if not out.endswith("\n"):
        msg = f"git printed no complete {what}"
        raise _UnknownError(msg)
    return out[:-1].split("\n")


def _target(repo: DataRepo, push: Sequence[str], until: float | None) -> tuple[str, tuple[str, ...]]:
    """Check the push's one destination and return a non-forced push to it.

    Git resolves the destination of a plain push, which must be the upstream branch. An explicit push can name
    another branch, such as a decision publication's captured target. Both must push to the address fetched from.
    """
    branch = _run(repo, until, "symbolic-ref", "-q", "HEAD").strip()
    atoms = "%(upstream:remotename)%00%(upstream:remoteref)%00%(push:remotename)"
    said = _lines(_run(repo, until, "for-each-ref", f"--format={atoms}", branch), "branch")
    up_remote, up_ref, remote = [*said[0].split("\0"), "", "", ""][:3] if len(said) == 1 else ("", "", "")
    words = [a for a in push[1:] if a != "-q"]
    if words:  # an explicit push: exactly one remote and one source:destination, never forced, never a pattern
        if (
            len(words) != _EXPLICIT
            or words[0].startswith("-")
            or ":" not in words[1]
            or words[1].startswith(("-", "+"))
            or "*" in words[1]  # a pattern refspec sends every matching branch, not the one destination it names
        ):
            return f"its push ({' '.join(push)}) names no single remote and branch to check", ()
        remote, ref = words[0], words[1].split(":", 1)[1]
        lands = bool(ref)
    else:  # Git's own resolution of where this branch pushes, as a remote-tracking branch like its upstream
        ref = _run(repo, until, "rev-parse", "--symbolic-full-name", "@{push}").strip()
        lands = remote == up_remote and ref == _run(repo, until, "rev-parse", "--symbolic-full-name", _UPSTREAM).strip()
    if not (lands and (words or (up_remote and up_ref))):
        goes = f"{remote or 'no remote'} ({ref or 'no branch'})"
        return f"would be pushed to {goes}, not to its upstream {up_remote} {up_ref} where it was checked", ()
    fetched = _lines(_run(repo, until, "remote", "get-url", remote), "remote address")
    pushed = _lines(_run(repo, until, "remote", "get-url", "--push", "--all", remote), "push address")
    if len(fetched) != 1 or not fetched[0] or pushed != fetched:  # whole values, compared exactly: one address
        return f"the push address of {remote} is not exactly the one address its state was read from", ()
    return "", tuple(push) if words else ("push", "-q", up_remote, f"HEAD:{up_ref}")


def _pushing(repo: DataRepo, push: tuple[str, ...], until: float | None) -> tuple[str, tuple[str, ...]]:
    """The checked push to the upstream or the explicit destination; a cut-short curation apply prevents either."""
    if why := curation_apply.cut_short(repo, until):
        return f"nothing was pushed from {repo.root}: {why}", ()
    try:
        why, run = _target(repo, push, until)
    except _UnknownError as exc:
        why, run = f"its destination cannot be told: {exc}", ()
    return (f"nothing was pushed from {repo.root}: this push {why}", ()) if why else ("", run)


class DataRepoError(ValueError):
    """The pointer names no usable repository, or a project folder belongs to another repository."""


class DataRepoBusyError(DataRepoError):
    """Another save holds the repository-wide lock past this caller's wait."""


def _held(path: Path) -> str:
    """The identity a claim file holds; nothing when there is none."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        msg = f"the claim {path} cannot be read: {command_failure.failure(exc)}"
        raise DataRepoError(msg) from exc


def _git(cwd: Path, *args: str, until: float | None = None, lossless: bool = False) -> subprocess.CompletedProcess[str]:
    """One git command, ended by ``until`` (monotonic) at the latest; never started once it passed (`git_run.run`)."""
    return git_run.run(cwd, *args, until=until, cap=GIT_SECONDS, lossless=lossless)


def _top(root: Path, *, diagnose: bool = False) -> Path | None:
    out = _git(root, "rev-parse", "--show-toplevel") if root.is_dir() else None
    if diagnose and out and out.returncode:
        msg = f"{root} is not a git repository's top folder: {command_failure.failed(out)}"
        raise DataRepoError(msg)
    return Path(out.stdout.strip()).resolve() if out and out.returncode == 0 else None


@dataclass(frozen=True)
class DataRepo:
    """The shared repository's checkout on this machine."""

    root: Path

    @property
    def global_path(self) -> Path:
        """The global layer, at the repository's root."""
        return self.root / CONFIG

    def project_path(self, name: str) -> Path:
        """A project's layer, in the folder named after its repository."""
        return self.root / name / CONFIG

    def memory_path(self, name: str) -> Path:
        """A project's agent memory, beside its layer (TD-72); memory curation commits it."""
        return self.root / name / MEMORY

    def git(
        self,
        *args: str,
        until: float | None = None,
        lossless: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """One git command in the checkout; a timeout or a missing folder is a failed command.

        Pushes use one checked, non-forced refspec: the upstream, or an explicit captured destination.
        *lossless* preserves undecodable UTF-8 bytes for a caller's per-record validation.
        """
        run = args
        if args[:1] == ("push",):
            refusal, run = _pushing(self, args, until)
            if refusal:
                return subprocess.CompletedProcess(["git", *args], 1, "", refusal)
        return _git(self.root, *run, until=until, lossless=True) if lossless else _git(self.root, *run, until=until)

    def _lock_file(self, until: float | None = None) -> Path:
        found = _git(self.root, "rev-parse", "--absolute-git-dir", until=until)
        admin = Path(found.stdout.strip())
        if found.returncode or not admin.is_dir():
            why = command_failure.failed(found) if found.returncode else found.stderr.strip()
            msg = f"the git folder of {self.root} cannot be found: {why}"
            raise DataRepoError(msg)
        return admin / LOCK

    @contextlib.contextmanager
    def locked(self, wait: float | None = None) -> Iterator[None]:
        """Hold the repository-wide lock that serializes every write, commit, push and rebase; wait a bounded time."""
        wait = LOCK_SECONDS if wait is None else wait
        lock = self._lock_file()
        holding: set[Path] = _HOLDING.__dict__.setdefault("paths", set())
        with contextlib.ExitStack() as stack:
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            end = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        msg = "another settings save is still running; try again"
                        raise DataRepoBusyError(msg) from None
                    time.sleep(0.1)
            holding.add(lock)
            stack.callback(holding.discard, lock)
            self._exclude(lock.parent)
            yield

    @contextlib.contextmanager
    def quiet(self) -> Iterator[bool]:
        """Hold readers' lock: no writer, even the first, while True; this thread's own writer lock counts quiet."""
        lock = self._lock_file()
        if lock in getattr(_HOLDING, "paths", ()):
            yield True
            return
        fd = os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            held = True
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                held = False
            yield held
        finally:
            os.close(fd)

    def _exclude(self, admin: Path) -> None:
        for name, lines in (("exclude", EXCLUDE), ("attributes", ATTRIBUTES)):
            path = admin / "info" / name
            text = path.read_text() if path.exists() else ""
            if missing := [p for p in lines if p not in text.splitlines()]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(missing) + "\n")

    def claim(self, name: str, identity: str) -> bool:
        """Bind the folder to one repository, refusing a different identity; True when this call wrote the claim."""
        path = self.root / name / CLAIM
        held = _held(path)
        if held and held != identity:
            msg = f"the shared settings folder {name} belongs to {held}, not {identity}; run setup with --folder NAME"
            raise DataRepoError(msg)
        if held:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(identity + "\n")
        return True

    def claimed(self, identity: str) -> str | None:
        """The folder ``identity`` claims, under the name kept for the repository (TD-98); None before any claim."""
        found = sorted(p.parent.name for p in self.root.glob(f"*/{CLAIM}") if _held(p) == identity)
        if len(found) > 1:
            msg = f"the shared settings folders {', '.join(found)} all belong to {identity}; remove all but one"
            raise DataRepoError(msg)
        return found[0] if found else None

    def refusal(self, name: str, identity: str) -> str:
        """Why ``name`` cannot be the folder of ``identity``; nothing when it can."""
        if not _NAME.fullmatch(name) or name == CONFIG:
            return f"{name!r} is no folder name: up to 64 letters, digits, '.', '_' or '-', first a letter or digit"
        if (self.root / name).exists() and not (self.root / name).is_dir():
            return f"{name} is a file in {self.root}"
        held = _held(self.root / name / CLAIM)
        return f"the shared settings folder {name} belongs to {held}" if held and held != identity else ""

    def rename(self, old: str, new: str, until: float | None = None) -> str:
        """Move to ``new``, commit and push under ``locked``; uncommitted files stay so. Return publication notice."""
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        why = self.refusal(new, _held(self.root / old / CLAIM))
        if why or (self.root / new).exists():
            raise DataRepoError(why or f"{new} already exists in {self.root}")
        if _git(self.root, "diff", "--cached", "--quiet", until=until).returncode:
            msg = f"{self.root} has staged changes; commit or unstage them, then rename again"
            raise DataRepoError(msg)
        _git(self.root, "mv", "-k", "--", old, new, until=until)
        if (self.root / old).exists():  # nothing in it was ever committed, so git moved nothing
            (self.root / old).rename(self.root / new)
        if _git(self.root, "diff", "--cached", "--quiet", until=until).returncode:
            made = _git(self.root, "commit", "-q", "-m", f"settings: the folder {old} is now {new}", until=until)
            if made.returncode:
                said = f"renamed, but not committed: {command_failure.failed(made)}"
                _log.warning("renaming %s to %s in %s: %s", old, new, self.root, said)
                return said
        if said := self._push(until):
            _log.warning("renaming %s to %s in %s: %s", old, new, self.root, said)
        return said

    def publish(self, paths: Path | Sequence[Path], message: str, until: float | None = None) -> str:
        """Commit ``paths`` and push under ``locked``; return failures. An unchanged save retries earlier pushes."""
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        if said := self.commit(paths, message, until) or self._push(until):
            _log.warning("publishing %r in %s: %s", message, self.root, said)
        return said

    def commit(self, paths: Path | Sequence[Path], message: str, until: float | None = None) -> str:
        """Commit ``paths`` alone if they changed; why that failed, else nothing. The caller holds ``locked``."""
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        rels = [p.relative_to(self.root).as_posix() for p in ([paths] if isinstance(paths, Path) else paths)]
        why, rels = self._stage(rels, until)
        if why or not rels:
            return why
        made = _git(self.root, "commit", "-m", message, "--", *rels, until=until)
        return f"saved, but not committed: {command_failure.failed(made)}" if made.returncode else ""

    def _stage(self, rels: list[str], until: float) -> tuple[str, list[str]]:
        """Stage those of *rels* that exist or are tracked; why that failed, and those to commit, none if unchanged."""
        try:
            rels = [r for r in rels if (self.root / r).exists() or self._tracked(r, until)]
        except DataRepoError as exc:
            return f"saved, but not committed: {command_failure.failure(exc)}", []
        if not rels:
            return "", []  # removed before it was ever committed: nothing to commit
        if (added := _git(self.root, "add", "--", *rels, until=until)).returncode:
            return f"saved, but not committed: {command_failure.failed(added)}", []
        staged = _git(self.root, "diff", "--cached", "--quiet", "--", *rels, until=until)
        if staged.returncode not in (0, 1):
            return f"saved, but not committed: {command_failure.failed(staged)}", []
        return "", rels if staged.returncode == 1 else []

    def _tracked(self, rel: str, until: float) -> bool:
        """Whether the index holds ``rel``; a failed probe cannot establish absence."""
        probe = _git(self.root, "ls-files", "-z", "--", rel, until=until)
        if probe.returncode:
            msg = f"git cannot tell whether {rel} is tracked: {command_failure.failed(probe)}"
            raise DataRepoError(msg)
        return bool(probe.stdout)

    def _push(self, until: float) -> str:
        """Push; once rejected, rebase on the remote and push again."""
        refusal, run = _pushing(self, ("push", "-q"), until)
        if refusal:
            return f"saved and committed in {self.root}, but not pushed: {refusal}"
        first = _git(self.root, *run, until=until)
        if first.returncode == 0:
            return ""
        if pulled := self.pull(until):
            why = f"the push failed: {command_failure.failed(first)}; rebasing on the remote failed: {pulled}"
            return f"saved and committed in {self.root}, but not pushed: {why}"
        refusal, run = _pushing(self, ("push", "-q"), until)  # the remote may have moved since the rebase
        if refusal:
            return f"saved and committed in {self.root}, but not pushed: {refusal}"
        sent = _git(self.root, *run, until=until)
        if sent.returncode:
            return f"saved and committed in {self.root}, but the push failed: {command_failure.failed(sent)}"
        return ""

    def pull(self, until: float | None = None) -> str:
        """Fetch and rebase on the remote. Why it failed, else nothing."""
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        if why := self._rebase_refusal(until):
            return why
        pulled = _git(self.root, "-c", "rebase.autoStash=false", "pull", "-q", "--rebase", until=until, lossless=True)
        return self._settle(pulled, "git pull failed", until)

    def rebase(self, until: float | None = None) -> str:
        """Rebase on the upstream as last fetched. Why it failed, else nothing."""
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        if why := self._rebase_refusal(until):
            return why
        done = _git(
            self.root, "-c", "rebase.autoStash=false", "rebase", "-q", "@{upstream}", until=until, lossless=True
        )
        return self._settle(done, "git rebase failed", until)

    def _rebase_refusal(self, until: float) -> str:
        try:
            if self.rebasing(until):
                return f"not rebased on the remote: a rebase is in progress in {self.root}; finish or abort it first"
        except DataRepoError as exc:
            return f"not rebased on the remote: {command_failure.failure(exc)}"
        return ""

    def rebasing(self, until: float | None = None) -> bool:
        """Whether Git has a rebase in progress in this checkout, whoever started it; never aborted here.

        Raises `DataRepoError` when Git cannot name its admin directory: that is unknown, never "no rebase".
        """
        until = time.monotonic() + SAVE_SECONDS if until is None else until
        probe = _git(self.root, "rev-parse", "--absolute-git-dir", until=until)
        if probe.returncode or not probe.stdout.strip():
            why = command_failure.failed(probe) if probe.returncode else "git named no git directory"
            msg = f"cannot tell whether a rebase is in progress in {self.root}: {why}"
            raise DataRepoError(msg)
        admin = Path(probe.stdout.strip())
        return any((admin / d).exists() for d in ("rebase-merge", "rebase-apply"))

    def _settle(self, done: subprocess.CompletedProcess[str], failed: str, until: float) -> str:
        """Report a failed rebase and undo it if this call left it stopped."""
        if done.returncode == 0:
            return ""
        why = f"{failed}: {command_failure.failed(done)}".encode("utf-8", "backslashreplace").decode("utf-8")
        until = max(until, time.monotonic() + GIT_SECONDS)
        try:
            rebasing = self.rebasing(until)
        except DataRepoError as exc:
            return f"{why}; {command_failure.failure(exc)}, so it was left as it is for the owner to check"
        if rebasing:
            undone = _git(self.root, "rebase", "--abort", until=until)
            if undone.returncode:
                return f"{why}; cannot undo the rebase in {self.root}: {command_failure.failed(undone)}"
            return (
                f"{why}; the rebase was undone and the clone at {self.root} is as it was. To settle it, run "
                "`git pull --rebase` there and resolve the conflict as Git says; the next save pushes the result"
            )
        return why

    def pending(self) -> str:
        """What in the shared checkout is not yet committed or pushed, as a notice; nothing when all is published."""
        until = time.monotonic() + PENDING_SECONDS
        status = _git(self.root, "status", "--porcelain", "--", ".", f":(exclude)*/{MEMORY}/*", until=until)
        unpushed, why = (0, command_failure.failed(status)) if status.returncode else self._unpushed(until)
        if why:
            said = f"the shared settings repository {self.root} cannot be read: {why}"
            _log.warning("%s", said)
            return said
        files = status.stdout.splitlines()
        parts = [f"{len(files)} file(s) not committed"] if files else []
        if unpushed:
            parts.append(f"{unpushed} commit(s) not pushed")
        return f"unpublished in {self.root}: {', '.join(parts)}; the next save retries" if parts else ""

    def _unpushed(self, until: float) -> tuple[int, str]:
        """Count commits no remote has, distinguishing an unborn checkout from a failed probe."""
        head = _git(self.root, "rev-parse", "--verify", "--quiet", "HEAD", until=until)
        if head.returncode == 1:
            return 0, ""
        if head.returncode:
            return 0, command_failure.failed(head)
        counted = _git(self.root, "rev-list", "--count", "HEAD", "--not", "--remotes", until=until)
        raw = counted.stdout.strip()
        if counted.returncode:
            return 0, command_failure.failed(counted)
        if not (raw.isascii() and raw.isdecimal()):
            return 0, f"git printed no valid commit count: {raw!r}"
        return int(raw), ""


def locate() -> DataRepo | None:
    """The shared repository this process uses, or None (`data_place.locate`)."""
    from owlbear_delivery_next.local_system import data_place  # noqa: PLC0415 - it builds on this module

    return data_place.locate()


def remote_identity(url: str) -> str:
    """A remote's URL without scheme, user and ``.git``: ``github.com/owner/name``."""
    bare = re.sub(r"^[^/@]*@", "", re.sub(r"^[a-z+]+://", "", url)).replace(":", "/", 1)  # user-info only
    return bare.removesuffix("/").removesuffix(".git")


def identity(repo: Path) -> str:
    """Who a project is: its origin remote without scheme, user and ``.git``, else its main checkout's path."""
    origin = _git(repo, "config", "--get", "remote.origin.url")
    if origin.returncode not in {0, 1}:
        msg = f"the origin of {repo} cannot be read: {command_failure.failed(origin)}"
        raise DataRepoError(msg)
    if url := origin.stdout.strip():
        return remote_identity(url)
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode:
        msg = f"the Git directory of {repo} cannot be read: {command_failure.failed(common)}"
        raise DataRepoError(msg)
    top = common.stdout.strip()
    return str(Path(top).parent) if top else str(repo.resolve())


def project_name(repo: Path) -> str:
    """The project's repository name (TD-64): the last part of its identity, made safe for a folder name."""
    safe = _UNSAFE.sub("-", identity(repo).rsplit("/", 1)[-1]).strip(".-")
    return safe or "project"


def folder(shared: DataRepo, repo: Path) -> str:
    """The project's folder in ``shared``: the one its repository claims, else one named after the repository."""
    return shared.claimed(identity(repo)) or project_name(repo)
