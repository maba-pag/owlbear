"""Setup: profile confirmation and consented untracked local writes, after readiness (D4 §3.2, DR1, DR2, DR14)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from owlbear_delivery_next.commands import setup_checks
from owlbear_delivery_next.commands.setup_profile import (
    Ask,
    confirm,
    detect,
    keep,
    publish_repair,
    recommendations,
    render,
    saved,
)
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.impeccable import pack_files
from owlbear_delivery_next.local_system import data_repo, git_files, local_home, preload, text_files
from owlbear_delivery_next.runtimes import readiness, window_files
from owlbear_delivery_next.settings import ci_consent, roles
from owlbear_delivery_next.state_store import github_writer, profile_repair
from owlbear_delivery_next.state_store.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable

    from owlbear_delivery_next.change_contracts.profile_record import Profile


type Choice = Literal["yes", "no", "ask"]
TASK = "OwlBear Delivery host"
SERVER = "owlbear-delivery"
ASKS = 3  # folder names setup asks for before it stops


def without_task(data: dict[str, Any]) -> dict[str, Any]:
    """tasks.json without the folder-open host task an earlier setup wrote (TD-281)."""
    return {**data, "tasks": [t for t in data.get("tasks", []) if not (isinstance(t, dict) and t.get("label") == TASK)]}


def has_task(path: Path) -> bool:
    """Whether *path* holds the earlier folder-open host task."""
    try:
        data = json.loads(path.read_text())
    except OSError, ValueError:
        return False
    return isinstance(data, dict) and any(isinstance(t, dict) and t.get("label") == TASK for t in data.get("tasks", []))


def portable(python: str) -> str:
    """*python* as ``${HOME}/...`` when it lies under the home folder: every client expands it."""
    path, home = Path(python), Path.home()
    return f"${{HOME}}/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else python


def with_server(data: dict[str, Any], python: str, repo: Path | None = None) -> dict[str, Any]:
    """.mcp.json with the chat server entry; it serves the folder it starts in unless *repo* names one."""
    server = {
        "type": "stdio",
        "command": python,
        "args": ["-m", "owlbear_delivery_next", "mcp", *(["--repo", str(repo)] if repo else [])],
        "tools": ["*"],
    }
    return {**data, "mcpServers": {**data.get("mcpServers", {}), SERVER: server}}


def with_memory(data: dict[str, Any], python: str) -> dict[str, Any]:
    """.mcp.json with the memory server the shaper names; it finds the project's memory from its working folder."""
    server = {"type": "stdio", "command": python, "args": ["-m", "owlbear_delivery_next", "serve", "memory"]}
    return {**data, "mcpServers": {**data.get("mcpServers", {}), preload.MEMORY: server}}


def user_mcp(home: Path) -> Path:
    """The user's VS Code MCP configuration."""
    base = home / ("Library/Application Support" if sys.platform == "darwin" else ".config")
    return base / "Code" / "User" / "mcp.json"


def shared_mcp() -> Path:
    """Copilot's shared MCP configuration, which VS Code's MCP setup offers as Copilot Global."""
    return preload.copilot_home() / "mcp-config.json"


def _loose_json(text: str) -> object:
    """JSON as VS Code writes its own files: line comments, block comments and trailing commas allowed.

    What is dropped turns into blanks, newlines kept, so an error names the file's own line and column.
    """
    out: list[str] = []
    i, comma = 0, None  # comma: where in ``out`` the last comma outside a string went, until something follows it
    while i < len(text):
        c = text[i]
        if c == '"':
            end = i + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[i : end + 1])
            i, comma = end + 1, None
        elif text.startswith("//", i):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            out.append(" " * (end - i))
            i = end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated block comment")  # noqa: EM101, TRY003
            out.append("".join(ch if ch == "\n" else " " for ch in text[i : end + 2]))
            i = end + 2
        else:
            if c in "}]" and comma is not None:
                out[comma] = " "
            if not c.isspace():
                comma = len(out) if c == "," else None
            out.append(c)
            i += 1
    return json.loads("".join(out))


def _serves(servers: object, repo: Path, *, own: bool) -> bool:
    """Whether one of *servers* is Delivery's chat server for *repo*; one naming no folder serves only its own.

    Only one exact ``--repo`` binding counts; an abbreviated or repeated one never does.
    """

    def serves(args: list[object]) -> bool:
        named: list[object] = []
        for i, a in enumerate(args):
            flag, eq, value = a.partition("=") if isinstance(a, str) else ("", "", "")
            if flag in {"--r", "--re", "--rep"}:
                return False  # the server's argparse takes an abbreviation as --repo
            if flag == "--repo":
                named.append(value if eq else args[i + 1] if i + 1 < len(args) else None)
        return named == [str(repo)] or (own and not named)

    entries = servers.values() if isinstance(servers, dict) else []
    return any(
        isinstance(e, dict) and isinstance(args := e.get("args"), list)
        and "owlbear_delivery_next" in args and "mcp" in args and serves(args)
        for e in entries
    )  # fmt: skip


def registration(repo: Path) -> tuple[bool, list[str]]:
    """Whether the chat server of *repo* is registered, and the MCP files that could not be read.

    It looks in the project's ``.mcp.json``, VS Code's user configuration and Copilot's shared one, always all three;
    a missing file is no problem.
    """
    found, problems = False, []
    for path, key, own in (
        (repo / ".mcp.json", "mcpServers", True),
        (user_mcp(Path.home()), "servers", False),
        (shared_mcp(), "mcpServers", False),
    ):
        try:
            data = _loose_json(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            problems.append(f"{path} cannot be read: {failure(exc)}")
            continue
        found = found or (isinstance(data, dict) and _serves(data.get(key), repo, own=own))
    return found, problems


def registered(repo: Path) -> bool:
    """Whether the chat server of *repo* is registered in a file that could be read."""
    return registration(repo)[0]


def memory_missing(repo: Path) -> str | None:
    """Why the memory server would find no store: it keeps memory only in the project's shared folder."""
    try:
        shared = data_repo.locate()
        if shared and shared.claimed(data_repo.identity(repo)):
            return None
    except data_repo.DataRepoError as exc:
        return failure(exc)
    if shared is None:
        return (
            "no shared repository is set up, so agents keep no memory; run `owlbear data URL`, then `owlbear restart`"
        )
    return "no folder in the shared repository holds this project; run setup again to claim one"


def consent(  # noqa: PLR0913 - the file, its merge and the owner's answer
    repo: Path, path: Path, merge: Callable[[dict[str, Any]], dict[str, Any]], question: str, ask: Ask, *, yes: bool
) -> str:
    """Write the untracked file *path* only with the owner's consent and exclude it locally; never a tracked one."""
    if why := refused(repo, path):
        return why
    if not (yes or ask(f"{question} [y/N] ").strip().lower().startswith("y")):
        return f"not written (no consent): {path}"
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError) as exc:
        return f"not written: {path} cannot be read: {failure(exc)}"
    if not isinstance(data, dict):
        return f"not written: {path} is not plain JSON; add the entry by hand"
    path.parent.mkdir(exist_ok=True)
    if why := refused(repo, path):  # it may have been added or linked while the owner answered
        return why
    text_files.replace_text(path, json.dumps(merge(data), indent=2) + "\n")
    git_files.exclude(repo, path)
    return f"written: {path} (kept out of git by .git/info/exclude)"


def refused(repo: Path, path: Path) -> str | None:
    """Why *path* must not be written: a symbolic link on its way inside *repo*, or tracked."""
    if linked := text_files.linked_part(repo, path):
        return f"not written: {linked} is a symbolic link; add the entry by hand"
    try:
        untracked = git_files.untracked(repo, path)
    except git_files.GitInspectionError as exc:
        return f"not written: {failure(exc)}"
    if not untracked:
        return f"not written: {path} is tracked, and Delivery commits nothing into the project"
    return None


def ask_tty(question: str) -> str:
    """Ask on a terminal; without one, every answer is no."""
    if not sys.stdin.isatty():
        return ""
    try:
        return input(question)
    except EOFError:
        return ""


def project_folder(repo: Path, chosen: str, ask: Ask, say: Callable[[str], object]) -> bool:
    """Claim the project's folder in the shared repository; on a collision the owner names it (TD-98).

    The repository's name is the default; ``chosen`` (``--folder``) replaces it and is never asked again. False when
    no usable name was given; a folder the repository already claims is kept.
    """
    ident = data_repo.identity(repo)
    try:
        shared = data_repo.locate()
        held = shared.claimed(ident) if shared else None
    except data_repo.DataRepoError:
        return True  # opening the store reports it
    if shared is None or held:
        if held and chosen and chosen != held:
            say(
                f"This project's shared settings folder is {held}. Setup keeps that name. "
                "Use --folder only for the first claim."
            )
        return True
    name, asked = chosen or data_repo.project_name(repo), 0
    while True:
        if not (why := shared.refusal(name, ident)):
            notice = ""
            with shared.locked():
                if shared.claim(name, ident):
                    notice = shared.publish(
                        shared.root / name / data_repo.CLAIM, f"settings: the folder {name} is {ident}"
                    )
            say(f"Shared settings folder: {shared.root / name}" + (f"\n{notice}" if notice else ""))
            return True
        say(f"{why}.")
        if chosen or asked == ASKS or not (name := ask("Folder name for this project in the shared settings: ")):
            break
        name, asked = name.strip(), asked + 1
    say("Run setup again with --folder NAME, a folder name no other repository uses.")
    return False


def run(
    repo: Path,
    confirms: list[tuple[str, str]],
    *,
    yes: bool,
    local_files: Choice = "ask",
    ask: Ask = ask_tty,
) -> int:
    """Readiness, profile, consented writes; print each result and the start action.

    ``yes`` confirms the profile only (TD-11): the local files need their own answer, given by flag or asked;
    without a terminal an unasked answer is no. The command line claims the project's shared folder first
    (``project_folder``).
    """
    store, python, say = (
        Store.open(repo),
        str(local_home.stable(Path(sys.executable))),
        lambda t: sys.stdout.write(t + "\n"),
    )

    check_ask = ask if _check_interactive(yes=yes) else None
    project_files = _project_files(repo, python, local_files, ask, say)
    finish = partial(
        _settle, store, say, project_files, partial(setup_checks.terminal, store, repo, ask=check_ask, say=say)
    )

    if receipt := profile_repair.pending(store):  # an owner-confirmed replacement that was not yet published
        if not publish_repair(store, receipt, say, resumed=True):
            return 1
        return finish(receipt.profile)
    found = saved(store, say)
    prev = found[0]
    writer = github_writer.of(store, repo)
    checks = readiness.check(repo, prev, writer)
    say("Readiness")
    say("\n".join(f"  {'ok ' if c.ok else 'FIX'} {c.name}: {c.detail}" for c in checks))
    if failed := [c for c in checks if not c.ok]:
        where = "" if repo == Path.cwd().resolve() else f" (in {repo})"  # git commands act on the folder they run in
        say(f"Next{where}: {failed[0].fix}")
        return 1
    prof = detect(repo, prev, writer)
    for key, value in confirms:
        prof = ci_consent.confirm_explicit(prof, key, value, datetime.now(UTC))
    say(render(prof))
    say(roles.table(store.settings()))
    say(pack_files.status())
    for tip in recommendations(prof):
        say(f"TIP {tip}")
    prof, unknown = confirm(prof, ask, yes=yes)
    if unknown:
        hint = "Confirm with --confirm KEY=VALUE; unknown rules keep merging human-assisted"
        say(f"Left unknown: {', '.join(sorted(unknown))}. {hint}")
    if prof.confirmed_at is None:
        say("Profile not confirmed; nothing was saved. Run setup again to confirm it.")
        return 1
    if not keep(store, prof, found, say):
        return 1
    return finish(prof)


def _project_files(
    repo: Path, python: str, local_files: Choice, ask: Ask, say: Callable[[str], object]
) -> Callable[[], None]:
    given, local_ask = local_files == "yes", ask if local_files == "ask" else lambda _q: ""
    return partial(write_project_files, repo, python, local_ask, say, given=given)


def _check_interactive(*, yes: bool) -> bool:
    return not yes and sys.stdin.isatty()


def _settle(
    store: Store,
    say: Callable[[str], object],
    project_files: Callable[[], None],
    check_command: Callable[[Profile], bool],
    prof: Profile,
) -> int:
    say(f"Profile v{prof.version} confirmed and saved in {store.root}")
    if not check_command(prof):
        return 1
    say("Delivery runs in OwlBear: run `owlbear start`, then add this project on its page.")
    project_files()
    if not readiness.shaper_path(Path.home()).exists():
        say("New Change needs the shaper in ~/.copilot: run `owlbear install` and let it link the shaper (TD-335).")
    return 0


def write_project_files(  # noqa: PLR0913 - the CLI's questions or the dialog's ticks
    repo: Path,
    python: str,
    ask: Ask,
    say: Callable[[str], object],
    *,
    given: bool,
    agreed: dict[str, bool] | None = None,
) -> None:
    """The chat server, the memory server and the harness key, each written only with its own consent.

    *agreed* holds the dialog's answer for each file by key (``task``, ``server``, ``memory``, ``harness``); without
    it each is asked, or given by *given*.

    The memory server is offered only once a shared folder holds the project: it keeps memory nowhere else.

    An earlier host task goes, also only with consent.

    Opening a window never starts Delivery (TD-281): OwlBear runs once per machine and serves the projects
    added on its page.
    """
    tasks = repo / ".vscode" / "tasks.json"
    if has_task(tasks):
        question = f"Remove the folder-open task '{TASK}' an earlier setup wrote into .vscode/tasks.json?"
        say(
            consent(repo, tasks, without_task, question, _asker(ask, agreed, "task"), yes=given).replace(
                "written", "rewritten", 1
            )
        )
    question = "Register the Delivery chat server in .mcp.json (kept out of git)?"
    local = portable(python)  # each client starts a project server in its repository
    server = consent(
        repo, repo / ".mcp.json", lambda d: with_server(d, local), question, _asker(ask, agreed, "server"), yes=given
    )
    say(server)
    if not server.startswith("written"):
        snippet = json.dumps(with_server({}, python, repo)["mcpServers"])
        say(
            'Add this under "servers" in your VS Code user MCP configuration (MCP: Open User Configuration)'
            f' or under "mcpServers" in Copilot\'s shared one ({shared_mcp()}): {snippet}'
        )
    if why := memory_missing(repo):
        say(f"Memory server not registered: {why}")
    else:
        question = "Register the memory server in .mcp.json for New Change's shaper (kept out of git)?"
        memory = _asker(ask, agreed, "memory")
        say(consent(repo, repo / ".mcp.json", lambda d: with_memory(d, local), question, memory, yes=given))
    question = f"Set {window_files.HARNESS} in .vscode/settings.json for New Change's Copilot chat (kept out of git)?"
    settings = repo / window_files.SETTINGS  # the window reads the key only when it starts (TD-275)
    harness = _asker(ask, agreed, "harness")
    say(consent(repo, settings, lambda d: {**d, window_files.HARNESS: True}, question, harness, yes=given))


def _asker(ask: Ask, agreed: dict[str, bool] | None, key: str) -> Ask:
    """The CLI's *ask*, or the dialog's answer for *key* given as one."""
    return ask if agreed is None else lambda _q: "y" if agreed.get(key) else ""
