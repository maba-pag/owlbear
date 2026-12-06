"""Find and prove a candidate check; only setup's owner can save it."""

from __future__ import annotations

import logging
import subprocess
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_contracts import check_proposal, permissions, tools
from owlbear_delivery_next.change_contracts.models import StepKind
from owlbear_delivery_next.change_flow import worktree
from owlbear_delivery_next.commands import setup_profile
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.runtimes import loop_owner, sdk_adapter
from owlbear_delivery_next.settings import profile, roles
from owlbear_delivery_next.settings.config import SettingsUnset
from owlbear_delivery_next.state_store import spend_ledger
from owlbear_delivery_next.workflow_steps import exceptions, project_checks, sessions

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.check_proof import Proof
    from owlbear_delivery_next.change_contracts.profile_record import Profile
    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.state_store.store import Store

JOB = "check-proposal"
ROOT = project_checks.ROOT
NEXT_CHANGE = "The project's first Change sets one up in its first task and asks you with the result."
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    """The commands and evidence setup shows and can save on a yes."""

    source: str
    proofs: tuple[Proof, ...]

    def view(self) -> dict[str, Any]:
        """The passing proof shown before consent."""
        commands: list[str] = []
        for proof in self.proofs:
            commands.extend(f"install: {trial.line()}" for trial in proof.installs)
            commands.append(f"check: {proof.last.line()}")
        output = "\n".join(p.last.output for p in self.proofs if p.last.output)
        return {
            "commit": self.proofs[0].commit,
            "source": self.source,
            "commands": commands,
            "output": "\n".join(output.splitlines()[-20:]),
        }


class RefusedError(RuntimeError):
    """The shell guard refused a proposed check before anything ran."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"The shell guard refused the check finder's proposal: {reason}")


def uncovered(prof: Profile) -> list[str]:
    """The packages for which setup has to find a check."""
    return project_checks.uncovered(prof, [])


def _detected(prof: Profile, packages: list[str]) -> dict[str, str]:
    known = dict(worktree.checks(prof))
    if ROOT in known:
        return {ROOT: known[ROOT]}
    return {p: known[p] for p in packages} if all(p in known for p in packages) else {}


def _find(
    store: Store, repo: Path, commit: str, packages: list[str], settings: Settings
) -> check_proposal.CheckProposal:
    role = roles.chosen(settings, JOB)
    message = (
        f"Find the command that runs this project's existing tests. The repository is in `repo/` at commit {commit} "
        f"(a detached copy; nothing you do there is kept). Packages without a confirmed check command: "
        f"{', '.join(f'`{p}`' for p in packages)}. Submit one command for the repository root."
    )
    with project_checks.detached(repo, commit) as copy:
        folder = copy.parent
        cfg = sdk_adapter.Session(
            kind=StepKind.CHECK,
            worktree=folder,
            session_id=f"{JOB}-{uuid.uuid4().hex}",
            message=message,
            fresh=message,
            resume=False,
            policy=permissions.Policy(folder, write=False),
            observe=lambda: tools.Worktree("", ""),
            checks=(),
            submit=check_proposal.SUBMIT,
            model=role.model,
            effort=role.effort,
            context=role.context,
            limit=roles.limit(settings, JOB),
            subagents=roles.subagents(settings, JOB),
            user=roles.user_config(settings),
            role=roles.SESSIONS[JOB],
            job=JOB,
            judging=True,
        )
        sessions.granted(JOB)
        with spend_ledger.at(spend_ledger.Where.of(store, repo, job=JOB)):
            done = loop_owner.run(sdk_adapter.run(cfg))
        return exceptions.received(done, check_proposal.CheckProposal, "check finder")


def _admit(command: str, level: permissions.Level, at: Path) -> None:
    given = permissions.Request("shell", commands=(command,), text=command)
    verdict = permissions.judge(permissions.Policy(at, write=True), given, level=level)
    if verdict is not None and verdict.refuse:
        raise RefusedError(verdict.reason)


def discover(
    store: Store, repo: Path, prof: Profile, *, announce: Callable[[str], object] = lambda _text: None
) -> Candidate | str:
    """Prove the detected commands or one guarded proposal, returning the full reason when none passes."""
    packages, commit = uncovered(prof), worktree.head(repo)
    commands = _detected(prof, packages)
    admit = None
    if commands:
        evidence = ", ".join(prof.entries[f"check:{p}"].evidence for p in commands)
        source = f"Detected in {evidence}"
        announce(f"Check command: detected in {evidence}. OwlBear runs it once in a clean copy of {commit}.")
    else:
        settings = store.settings()
        try:
            role = roles.chosen(settings, JOB)
            announce(
                f"Check command: none detected. One agent session (the check finder, {role.model}) reads the project "
                f"and proposes one; it uses AI credits. OwlBear then runs the proposal once in a clean copy "
                f"of {commit}."
            )
            found = _find(store, repo, commit, packages, settings)
        except (RuntimeError, SettingsUnset, sessions.SessionGrantError) as exc:
            return failure(exc)
        if not found.check:
            return found.reason
        commands = {ROOT: found.check}
        source = f"Proposed by the check finder ({role.model}): {found.reason}"
        admit = partial(_admit, found.check, roles.user_config(settings).guard)

    proofs = []
    for package, command in commands.items():
        try:
            proof = project_checks.prove(repo, commit, (package, command), LOG.info, admit=admit)
        except RefusedError as exc:
            return str(exc)
        if not proof.passed:
            return f"{proof.last.line()} in a clean copy of {commit}.\n{proof.output()}".rstrip()
        proofs.append(proof)
    return Candidate(source, tuple(proofs))


def save(store: Store, prof: Profile, candidate: Candidate, say: Callable[[str], object]) -> bool:
    """Confirm exactly the commands shown, bound to the setup profile's observation."""
    confirmed, now = prof, datetime.now(UTC)
    for proof in candidate.proofs:
        confirmed = profile.confirm(confirmed, f"check:{proof.last.package}", proof.command, now)
    return setup_profile.keep(store, confirmed, (prof, False, "", ""), say)


def terminal(
    store: Store, repo: Path, prof: Profile, ask: setup_profile.Ask | None, say: Callable[[str], object]
) -> bool:
    """Offer the proven check once; with no owner to answer, run nothing."""
    if not uncovered(prof):
        return True
    if ask is None:
        say(
            "Check command: not settled, because nobody is here to answer. Run `owlbear setup` in a terminal, "
            "or let the project's first Change set one up."
        )
        return True
    try:
        result = discover(store, repo, prof, announce=say)
    except (OSError, subprocess.SubprocessError) as exc:
        say(f"Check command: {failure(exc)}")
        return False
    if isinstance(result, str):
        punctuated = result if result.endswith((".", "!", "?")) else result + "."
        why = result + "\n" if "\n" in result else punctuated + " "
        say(f"Check command: none confirmed. {why}{NEXT_CHANGE} Run `owlbear setup` again to try here.")
        return True
    shown = result.view()
    for line in shown["commands"]:
        say(f"  {line}")
    say("  end of its output:")
    if shown["output"]:
        say(shown["output"])
    say(
        "With a yes, every task of every Change of this project runs it and waits for it to pass. With a no, nothing "
        "is saved, and the project's first Change sets one up in its first task and asks you with the result."
    )
    if ask("Use this check command? [y/N] ").lower().startswith("y"):
        if not save(store, prof, result, say):
            return False
        say("Check command confirmed and saved.")
    else:
        say("Not saved.")
    return True
