# OwlBear Setup Guide

> From clone to a running OwlBear, one added project and one completed change.

This guide owns installation and first success. Day-to-day operation, updates, uninstall, and
customization live in [Operating OwlBear](operating-owlbear.md); teammate and multi-project
workflows live in the [sharing guide](sharing-guide.md).

## Prerequisites

OwlBear supports macOS only. Linux and Windows are not supported yet; the `owlbear` command stops
on them with `OwlBear runs on macOS only for now`.

Before running setup, ensure the following are installed on your Mac:

| Requirement | Why | How to get it |
| --- | --- | --- |
| Python 3.14.8 | OwlBear runtime; OwlBear supports the 3.14 series only | [python.org](https://www.python.org/downloads/) |
| [uv](https://docs.astral.sh/uv/) | Installs OwlBear's dependencies and launches its tool servers | [Installation guide](https://docs.astral.sh/uv/getting-started/installation/) |
| Git with configured hooks (`git hook list`), and `user.name` and `user.email` set | Clone, Change commits and read-only ref-write attribution | [git-scm.com](https://git-scm.com/) |
| [GitHub CLI](https://cli.github.com/), signed in (`gh auth login`) to every account that writes to a project | Pushes, pull requests and merges, made as the account the Settings page's GitHub account names (by default the repository owner's when `gh` has it, else `maba-pag`); that account needs push access, over an HTTPS `origin` with no token in its URL | [Installation guide](https://cli.github.com/manual/installation) |
| GitHub Copilot CLI | Runs OwlBear's agent sessions | `brew install --cask copilot-cli`, or set `COPILOT_CLI_PATH` to its absolute path. OwlBear runs this CLI without its self-update and needs version 1.0.113 or newer that way: `"$(brew --prefix)/bin/copilot" --no-auto-update --version` shows it for Homebrew's (plain `--version` can name a newer one), and `brew upgrade --cask --greedy copilot-cli` updates it; ask the file `COPILOT_CLI_PATH` names the same way. |
| VS Code | New Change's shaping chat opens there | [code.visualstudio.com](https://code.visualstudio.com/) |
| GitHub Copilot extension | Chat and agents | VS Code Extensions marketplace |

Install the Copilot CLI with Homebrew, not `npm install -g`: a Node version manager such as fnm or
nvm keeps global npm packages per Node version, so switching Node hides that copy. VS Code's
`copilot` launcher then answers on `PATH` and asks whether to install the CLI, which a background
session cannot answer; OwlBear skips it and reports the CLI as missing.

If your Git configuration signs commits, OwlBear checks that the signing key is usable before it
works on a project.

Read-only steps add a process-local `reference-transaction` hook without replacing existing Git hooks.
Unsupported or disabled hook registration refuses preparation before an agent session starts.

---

## Quick Start

This is the complete first-time path. OwlBear installs once per Mac into `~/.owlbear/runtime` and
serves every project you add; your projects stay where they are.

### 1. Clone OwlBear into its runtime folder

```shell
git clone https://github.com/maba-pag/owlbear.git ~/.owlbear/runtime
cd ~/.owlbear/runtime
uv sync --locked
```

**Expected result:** `~/.owlbear/runtime` holds the OwlBear checkout on `main`, its default branch,
with its environment in `~/.owlbear/runtime/.venv`.

### 2. Install the command

```shell
.venv/bin/owlbear install
```

It writes the zsh completion to `~/.owlbear/completion.zsh` and names the line to add to `~/.zshrc`
if you want it. Then it asks three separate questions:

1. Link `~/.local/bin/owlbear`, so `owlbear` runs in any shell.
2. Link the shaping agent and its skill into `~/.copilot`, so **New Change** finds them. Answer yes;
   New Change needs them.
3. Start OwlBear at login, paused until you press **Resume**.

**Expected result:** each answer is confirmed in one line, such as `linked ~/.local/bin/owlbear`.
If `~/.local/bin` is not on your `PATH`, the command says so. Until it is, use
`~/.owlbear/runtime/.venv/bin/owlbear` wherever this guide writes `owlbear`.

### 3. Start OwlBear

```shell
owlbear start
```

**Expected result:** `OwlBear started, running: http://127.0.0.1:<port>/#token=…`. Open that
address; `owlbear status` prints it again. OwlBear listens only on this Mac's loopback address, on a
free port it picks at start. If the login item already started it, it runs paused: the bar at the top
says **Delivery is paused**; press **Resume** so your Changes advance.

To share project and Global settings, agent memory and the backlog, set up a shared settings repository
before adding projects. If you skip this, you can still edit local project settings, but the seven
[machine settings](operating-owlbear.md#the-shared-settings-repository) use the recommendations and cannot be changed.

```shell
owlbear data https://github.com/OWNER/SETTINGS.git
owlbear restart
```

`owlbear data URL` clones into `~/.owlbear/data` or confirms a matching checkout. Run `owlbear restart`
after it succeeds. See
[The shared settings repository](operating-owlbear.md#the-shared-settings-repository).

### 4. Add your project

On the page, open **Add project** in the bar at the top, or **Add a project** on the Projects page, and choose
where you start:

- **A repository on GitHub:** OwlBear clones it into `~/Projects/<name>`, or the folder you name.
- **A folder on this Mac:** an existing clone, a folder with files but no Git, or a clone without commits. Leave
  **Put it on GitHub** ticked to publish it.
- **A new project:** OwlBear creates the folder and its first commit, and, when ticked, its GitHub repository.

OwlBear first looks at what exists and shows what is left to do. **Choices** then asks only what those steps need:

- visibility, with Private preselected;
- the repository's name and owner;
- a Git author, if Git has none for it;
- a CI workflow and branch protection;
- the default branch's existing rules, if it has any;
- the merge method, when the one it would use isn't allowed;
- Global's labels;
- the three chat-tool files.

A folder's files are committed as they are, after a warning to check them for secrets. **Check and continue**
checks the name, the GitHub account, commit signing and the network before anything is created. The confirmation
lists every change before you start it.

Adding a project here is the only way OwlBear starts serving it; opening the project in VS Code never starts or
changes OwlBear.

**Expected result:** the dialog ends with three facts, **Registered**, **Profile confirmed** and **Ready for
Delivery**, names the check command's result on its own line, and offers **New Change** when all three facts
hold. A run that stopped stays on the Projects page with
**Resume**; a project kept on this Mac only stays there with **Publish**.

### 5. Connect the project's chats

The dialog's chat-tool files connect them; reload the project's VS Code window once it ends. For a project added
earlier, the Projects page shows **Setup required** with **Finish setup**, which opens the same dialog on its
folder. In a terminal, for repairs, the command it names does the same, for example:

```shell
owlbear setup --repo ~/work/my-project
```

Setup checks readiness and stops at the first problem with a `Next:` line naming the fix. Then it
shows the detected project profile, asks for anything unknown except commands and asks you to confirm it. Then
it settles the project's check command, the command every task must pass: it runs the detected one once, or
lets an agent propose one and runs that, and asks you to confirm it with the result. Nothing is typed. If you
say no or nothing passes, the project's first Change sets one up. Last, it
asks before each of three local writes: the Delivery chat server in `.mcp.json`, the memory server
New Change's shaping chat recalls and saves memory with, also in `.mcp.json`, and
`chat.defaultToCopilotHarness` in `.vscode/settings.json`.

**Expected result:** `Profile vN confirmed and saved` and, if you use the proposed or detected check,
`Check command confirmed and saved.` Then one
`written: <project>/.mcp.json (kept out of git by .git/info/exclude)` line per server and the same
line for the settings file. Reload the project's VS Code window; the **Setup required** note
disappears.

After setup, [confirm the project's `lint` command](operating-owlbear.md#lint-before-submission) with
`owlbear profile --confirm lint=...` to use its own checks before builder submissions.

The shared profile also carries [project-wide merge-basis consent](operating-owlbear.md#delivery-workflow).
Fresh-clone detection reuses it only for the same repository, target and readable required check names.
Explicit names selected through setup or `owlbear profile --confirm ci:declared=...` remain additional gates
without revoking that consent. Withdrawing `ci:declared` revokes it; historical approvals cannot restore it.

The `.mcp.json` entries name OwlBear's Python through `${HOME}` and no project path: VS Code and the
Copilot CLI start them in the project folder, so they serve whichever project they sit in.

Setup never writes a file Git tracks. For a tracked `.mcp.json` it prints the Delivery server entry
to add instead, under `"servers"` with **MCP: Open User Configuration** or under `"mcpServers"` in Copilot's
shared `~/.copilot/mcp-config.json` (`$COPILOT_HOME/mcp-config.json` when that is set); that entry names the
project with `--repo`, because a user-level server has no project folder of its own. The page counts an entry in
either file only with exactly one `--repo PATH` or `--repo=PATH` naming the project; setup reads these files and
never writes them. An MCP file it can't read or parse is named on the project's line on the page, with the error,
and in the host log. The memory server has no such
fallback: without it the shaping chat works on without memory. Setup offers it only once a folder in the
shared data repository holds the project, because that folder is where the memory lives; without one it
prints `Memory server not registered:` and the reason.

## Verify the installation

1. Run `owlbear status`.

   **Expected result:** `OwlBear is running: <address>`, your project listed as `loaded` with its
   path, and the login item's state.
2. Run `owlbear doctor`.

   **Expected result:** `all checks passed`. Otherwise each line names a problem and its fix.
3. Open the project's Changes page.

   **Expected result:** no **Setup required** note, and **New Change** is available.

## First successful workflow

After verification, prove the installation with one small outcome on the Changes page:

1. Press **New Change** and describe the outcome in the shaping chat it opens in VS Code.

   **Expected result:** the chat asks what it needs and saves a brief for your approval.
2. Approve the brief on the Changes page.

   **Expected result:** OwlBear plans, builds, reviews and publishes the Change as a pull request;
   when it needs you, it asks on the Changes page.
3. When the Changes page asks you to approve the merge, review the pull request and approve it
   there, or merge it in GitHub. Once checks and branch rules pass, OwlBear merges on its own.

   **Expected result:** the Change shows as done.

See [Delivery Workflow](operating-owlbear.md#delivery-workflow) for daily operation.

---

## Troubleshooting

| Symptom | Likely cause | Resolution |
| --- | --- | --- |
| `owlbear: command not found` | The link was declined or `~/.local/bin` is not on `PATH` | Use `~/.owlbear/runtime/.venv/bin/owlbear`, or add `~/.local/bin` to `PATH` |
| `run this from the installed runtime` | `owlbear install` ran from another checkout | Run `~/.owlbear/runtime/.venv/bin/owlbear install` |
| `OwlBear ended at once` or `did not answer` after `owlbear start` | The host failed to start | Read `owlbear logs` (the end of `~/.owlbear/host.log`) |
| Setup prints a `FIX` line | A readiness check failed | Apply the fix on its `Next:` line, then run `owlbear setup --repo PATH` again |
| Setup's `first commit` check fails | The GitHub repository or the clone has no commits yet, for example after `git init` and `git remote add` alone | In the project's folder, run the git commands its `Next:` line names for that state (commit and push a first file, pull the repository's commits, or push the clone's), then run `owlbear setup --repo PATH` again |
| A project shows as failed on the page | Its folder or store could not be loaded | Read the reason shown beside it; `owlbear doctor` names each project's fix |
| **New Change** opens no shaping chat | The shaping agent is not linked into `~/.copilot` | Run `owlbear install` again and answer yes to the shaping agent |
| `owlbear install` says `not done, no terminal to answer` | It ran without a terminal, for example from an agent; nothing was linked or added | Run `owlbear install` yourself in a terminal |
| The Copilot runtime in VS Code 1.143 offers only Auto (and HydraFusion) | More than one GitHub account is signed in to VS Code, and the runtime uses the first one, which has no Copilot; the agent host's log says `Found 0 models` | Sign the other GitHub accounts out of VS Code (Accounts menu), then run **Restart Local Agent Host**; `gh` keeps its accounts |
| `not written: ... is tracked` from setup | The file is tracked in Git | Add the printed server entry with **MCP: Open User Configuration**, or under `"mcpServers"` in the shared file it names (`~/.copilot/mcp-config.json`, or under `$COPILOT_HOME`) |
| A project on the page says `... cannot be read: ...` | An MCP file setup checks isn't valid JSON or can't be opened | Fix or remove the named file; the line goes on the next refresh |
| MCP server fails to start | Its command, `~/.owlbear/runtime/.venv/bin/python`, is missing or lacks a package | Read the server's output (**MCP: List Servers** → the server → **Show Output**); check that interpreter exists, and for a missing module run `uv sync --locked --all-packages --all-groups` in `~/.owlbear/runtime` |

For deeper debugging, use **"Show Chat Debug View"** (Chat view ellipsis `…` menu) to inspect
raw LLM request/response payloads.

## Next

| You want to... | Go to |
| --- | --- |
| Know exactly what setup wrote, and how to undo it | [Operating OwlBear](operating-owlbear.md) |
| Update OwlBear | [Upgrading OwlBear](operating-owlbear.md#upgrading-owlbear) |
| Run Changes day to day | [Delivery Workflow](operating-owlbear.md#delivery-workflow) |
| Add project-local agents, instructions, or MCP servers | [Project-Specific Customization](operating-owlbear.md#project-specific-customization) |
| Set a teammate up on the same installation | [Sharing guide](sharing-guide.md) |
