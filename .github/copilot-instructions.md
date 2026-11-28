# OwlBear — Copilot Workspace Instructions

## 1. Project Identity

OwlBear is a laptop-resident AI development system built around VS Code and GitHub Copilot agents. It plans and executes work through Delivery workflows and shared workspace artifacts. VS Code is the IDE; the filesystem is the integration point.

## 2. Repository Branches

| Branch | Role | Contents |
| --- | --- | --- |
| `main` | The only long-lived branch and GitHub's default | Full workspace: `share/`, `serve/`, `setup/`, `.owlbear/`, `store/`, `tests/`, `pyproject.toml` |

Uncoordinated repository maintenance reaches `main` through a pull request: its required `CI` check must pass on a
branch that is up to date with `main`, and it merges with a merge commit (TD-278). Changes come from Delivery or from
chats run by hand; the Copilot cloud agent doesn't work on this repository (D-01M5ZEKEK1AKGQ726K7KVAC3C9). A pull
request a chat opens by hand merges after green CI and a Copilot review of its latest commit. Fix a finding only if
the failure was observed or its trigger occurs in normal use, and its consequence matters: the requested behaviour
is not delivered, data is lost, something is published or merged wrongly, or a secret is exposed. Close any other
finding with one line that says why. No pull request requests or waits for a CodeRabbit review
(D-01M7919Z20SC94TVE353NWQ2Y5). A chat-authored pull request that changes runtime code gets `release:minor`, one that
changes only docs or tests none, and `release:major` only on the owner's word (TD-314). Target delivery uses the
branch, worktree, and integration target in its per-change coordination record; never substitute `main` by
convention. Consumers clone the same branch ("clone = install"); versions will be git tags. There is no generated
consumer branch and no sync workflow (TD-203).

When authorized to handle a pull request by hand, fix in-scope CI failures and address feedback without waiting for
direction. Reply and resolve fixed threads; ask the owner about an upheld rejection, feedback that contradicts
the approved brief, or CI that still fails after repair retries.
Reply to every human comment, whether or not it mentions OwlBear. Act on bot findings that pass that test and record
"no action needed" for the others and for bot notices.
For Delivery shell guard findings, fix regressions, incorrect denials and issues a worker could plausibly hit
after a hook fails. For exotic shell constructs, point to the limits in issue #864.

In each dependency round, merge waiting Renovate updates without asking once CI is green. Ask the owner
first for major bumps. Fix new lint findings in code without relaxing rules or configuration.

### Plan and Status

[The pinned tracker issue](https://github.com/maba-pag/owlbear/issues/713) holds where OwlBear stands, the order of the remaining work, as its
sub-issues, and where the code differs from the decisions. Read it and your item's issue
with its parent when you start or resume work and after a context compaction; a pull request that finishes or changes
an item updates its issue, and the tracker's gap row when it closes or changes a gap. The plan file's
[last version](https://github.com/maba-pag/owlbear/blob/4461a7972278a44a530f92b9c8908564d9a49622/.owlbear/research/owlbear-plan.md) is history. The
old Delivery redesign programme and
[its execution plan](https://github.com/maba-pag/owlbear-data/blob/main/owlbear/research/delivery-redesign-execution-plan.md) are superseded history (TD-202).
The decisions live only in owlbear-data, copied into no repository (D-01M5ZE13N37HZAGJ69VWW69X23); the old decision
record is Git history (TD-466). Look decisions up with `find_decisions` or
`lookup_decisions` and change them only with the decision tools or the Decisions page.

On the public tracker and its sub-issues, you may cite a decision for this repository by ID and say what it
requires in at most one line. Do not copy a record or include another project's decisions or private metadata.

### Asking the Owner

When the owner decides or re-decides anything consequential, including a read-back or a recorded
decision under review, ask one decision per question in his format (TD-41..43, TD-156), written out in
the [shaping skill's Read-Back](../serve/delivery-next/src/owlbear_delivery_next/skills/owlbear-change-shaping/SKILL.md#read-back).
Before asking, challenge the proposal against his intent: what it lacks and what it overdoes, not only
what is wrong (TD-150). In OwlBear also:

- Record with `record_decision` only owner intent that code, tests and instruction files cannot hold (direction,
  priorities, rules that cut across areas): his confirmed intent, never his words (TD-449); a changed decision
  names the one it replaces. A choice about behaviour that gets built ends there: the code is its record. A rule
  about how agents work goes into the instruction or skill file that governs that work.
  State the intent of an in-force decision in at most two lines; leave implementation details in code, tests
  and pull request descriptions.
- A pick of "Autonomous (…)" leaves the choice to you: it is yours and is not recorded. Neither are your other
  choices or choices about tests.
- Where he wants to be asked before a built behaviour changes again, state it at the code as a comment line
  starting `OWNER:`: the behaviour, at most one fresh line of reason, no decision ID and no history. Ask him before
  changing behaviour under such a line.
- Before recording, distinguish new owner intent from implementation/work evidence; do not record an unchanged rule
  again merely because it was used. Keep a finite instruction's explicit bound in its confirmed binding statement,
  not just its rationale. Preserve continuing intent and the owner's scope; implementation or merge implies no expiry.
  Keep mixed intent whole unless the owner confirms its separation; do not mechanically split every instruction.
  If the whole binding cannot fit the statement's limit, ask for faithful wording rather than truncating, hiding
  obligations in rationale or inventing an end condition.
- End the session with one check of everything you record (TD-448). At work completion, use that same check to
  consider only decisions recorded or materially relied on in this work, not the whole inventory.
  For a wholly finite OwlBear project instruction, verify its explicit end condition and every binding clause are
  fulfilled with no continuing intent lost, then use `complete_decision` with the current revision, exact condition
  quote and evidence. Retain history, verify the published receipt and report the completion; do not ask the owner
  to verify historical engineering facts. Investigate uncertain facts and leave unresolved intent active.
  Continuing or mixed rules are not administrative completions. Explain the effect of any proposed intent change:
  `retire_decision` or a replacement through `record_decision` still needs the owner's specific confirmation, and
  a `decided` rule his re-decision. Preserve continuing intent; ambiguity leaves the rule unchanged.
  Do not fake those flags when the completion tool is unavailable: update the installed runtime first.
  If no eligible completion or genuine intent question remains, add no closeout question or extra gate.

### Challenges Run by Hand

PR reviewers get no decisions; the plan and implementation challenges check them (D-01M5ZE13N37HZAGJ69VWW69X23). So a
plan or implementation challenge a chat runs by hand in this repository states the applicable decisions
(D-01M5ZE1JHR9T1VCC9AZ80VATB5); Delivery's own challenges get theirs from Delivery.

- Before the first round, the chat asks `lookup_decisions` which decisions govern the plan or change, in a question
  that names it and what it touches. The picker reads the complete list; a `find_decisions` search, which returns at
  most 20, is never the source.
- The challenger gets the whole answer, untrimmed, checks the work against it and names the decisions the work
  touches or breaks.
- Before a later round, the chat asks again when a round changed the work materially or a governing decision changed.
- Without the tool, the chat asks the host through the installed runtime: `~/.owlbear/runtime/.venv/bin/python`
  calling `agent_reply(workspace(Path("<this checkout>")).lookup_decisions(question))`, with `workspace` from
  `owlbear_delivery_next.commands.chat_client` and `agent_reply` from `owlbear_delivery_next.workflow_steps.lookup`.
  The lead and challengers use this returned agent-facing reply whole; the raw host reply stays unchanged.
  If that fails too, or the answer says `failed`, the challenge says the decisions are unavailable and why, never that
  none apply.
- The list stays in the chat: none of it goes into a commit, pull request or comment on this repository.

## Directory Structure

| Directory | Purpose |
| --- | --- |
| `serve/` | Python workspace packages; source under `serve/*/src/`, package tests under `serve/*/tests/` |
| `share/agents/` | Agent definitions (`.agent.md`) |
| `share/skills/` | Agent skills (`SKILL.md` — `w-`, `r-`, `h-` prefixed) |
| `share/instructions/` | Instruction stubs (`.instructions.md` — pointers to skills) |
| `.owlbear/` | Project ops data: Delivery authority, scratch, scripts; research, designs of unbuilt work and the sources log live in [owlbear-data](https://github.com/maba-pag/owlbear-data/tree/main/owlbear) (D-01M5ZMXT7H851MZZFJA2P9X179) |
| `store/` | Reference-only knowledge corpus manifest and placeholder directories |
| `setup/` | Setup guide, operating guide, sharing guide |
| `tests/` | Workspace regression and integration tests |

### Delivery Runtime and Agent Files

Keep Delivery steps on the SDK. If a Change needs a step to run in a VS Code window, design that route from scratch.

Give each Delivery role its own agent file unless a recorded owner decision permits sharing.
Put substantial or shared Delivery procedures in skills and short procedures for a single role in its agent file.
Enforce contracts in the engine.
Keep upstream names for unmodified vendored skills. Use `owlbear-` for Delivery-authored skills.
Do not cap the length of agent instructions. Use precise specialist terms and complete sentences without filler
or explanations the role does not need.

Keep workspace agents, skills and instructions in `share/` and `.owlbear/`, loaded through VS Code's location
settings. Decline any offer from VS Code to move them to `.github/` and dismiss the notice.
After moving the shaper, use its next real shaping chat to verify that the runtime selects it, preloads its skill,
grants working tools and restores the owner's settings. You may remove the old copies first; fix any problems
in that run.

Keep generated code and document indexes and architecture diagrams out of OwlBear, along with their
generators, tests and CI wiring. If documentation needs a diagram, choose the tool for that need.

## 3. Web Frontend

The Delivery engine's pages in `serve/delivery-next/src/owlbear_delivery_next/web/` are the only web frontend:
plain HTML, CSS and JavaScript the machine host serves, with no build step. Their tests are the package's pytest
suite, including its `browser`-marked Playwright tests. The root `package.json` holds only Node tooling (Biome, on
the Node version pinned in `.nvmrc`); every `serve/` package is Python, so use `uv run`.

Keep the New Change dialog. Use a bare confirmation only as an exception. For a low-cost, reversible action,
tell the owner what happened after the action instead of asking first.
For a consequential action, explain what will happen and how to continue if the owner declines. Include any cost
or disruption and label each button with the action it takes.
Keep hints at normal text size when they guide input or the choice to act, or state a lasting rule. Move the
consequences of a single action into its dialog and remove only hints that repeat what the page already says.

Show unexpected errors in full on the page where their effects appear: what happened, where and the details.
Keep the full diagnostic in any existing log entry for the failure; do not build around unrealistic failures.
When restoring the full text of an error the page already shows, verify it on that page. Do not add a log
entry if none existed.
When restoring the full text of an error no page shows, add it to an existing line or list on the affected page
and verify it with one browser look at that page.

## 4. Test Domain Mapping

### GitHub-Hosted Reviews

Copilot code review follows the [code-review](instructions/code-review.instructions.md) instructions.
Required external CI gates remain unchanged.

### Local Development and CI

- Use default size and complexity guidance from comparable analysis tools to decide what to split or
  rework, never as a hard gate. Do not use SonarQube.
- Run a full test audit at least quarterly and when the on-demand census shows that more than
  2% of test jobs for pushes to `main` in the past seven days failed on a first attempt that ran tests.
  Count only jobs whose first attempt ran tests. The procedure is the owner's `ah-test-audit` user skill,
  which lives outside this repository; without it, ask the owner how to run the audit.
- Publish test audit reports, methods and census tools in the project's research folder in the shared
  data repository, under `test-audit-<year>-<month>/`. Leave out cached API data and the working clone.
- For flaky-test audits, change only tests, fixtures and test helpers. Leave product code, test
  selection and CI workflows, including worker counts, job splits and shard collection, unchanged.
- When rebuilding the suite by hand, simplify tests and cut low-value, duplicate, overlapping,
  outdated or trivial cases without weakening required coverage. Investigate runtime only when
  there is a concrete observed problem; otherwise skip timing work.

This table maps source paths to their regression scope for local/CI tooling, including
quality-runner `mode=full` with `changed_paths`.

| Source prefix | Test scope | Toolchain |
| --- | --- | --- |
| `serve/*/src/`, `serve/*/tests/`, `tests/` | `uv run test --changed` | manifest- and import-aware pytest scope plus invariant tests |
| (known root tooling config or CI workflow filename) | config-consuming tests plus invariant tests | unioned with source/page scopes |
| `share/` `.owlbear/` | skip (docs/config only, except executable hooks/scripts) | — |
| (unsafe or unknown path) | full Python suite fallback | pytest |

`uv run test` remains the complete Python suite. Use `uv run test --changed` for the agent inner loop;
it includes direct consumer tests discovered from workspace manifests and imports, plus cross-cutting invariants.
For changed Python sources of `serve/delivery-next`, pytest-testmon picks the package's tests that executed the
changed code (its data stays in `.owlbear/scratch/`; the first run records it over the whole package), and tests
that start the package in a child process always run. A change to a page (`.mjs`, `.html` or `.css` under its
`web/`) runs the tests that load pages, the package's and its consumers'; other changes there (skills, fixtures)
run the whole package. Unknown or unsafe Git scope falls back to the full Python suite.
Known tooling configs and workflow filenames add their actual test consumers; root Python-wide configs
and unrecognised paths keep full-suite coverage. No filename-extension rule skips config tests.

Only `--changed` disables pytest's aggregate session timer, including coverage and full fallback; individual-test
timeouts and failures stay enforced. Ordinary full-suite and explicit-path runs keep their configured limits.
See the [tools guide](../serve/tools/README.md#test-selection-and-limits) for selection and timeout details.

For local development, prefer `uv run test` for the complete Python suite and
`uv run test [PATH ...]` to apply this routing table to explicit paths. Direct pytest commands remain valid
when runner-specific flags or diagnostics are needed.
