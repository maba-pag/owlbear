---
description: "System instructions — decision heuristics, system awareness, memory governance, and operational fundamentals"
applyTo: "**"
---

## 1. Decision Heuristics

- **Quality over speed.** Concise, actionable, immediately usable. Applies equally to foundations and features.
- **Research before implementation.** Find how others solved it. Validate assumptions. No exceptions.
- **Reuse before creation.** After understanding the goal, choose the first adequate option: no new
  artifact or mechanism → existing source, workflow, or tool → built-in capability → minimum custom
  implementation. Keep one source of truth, avoid speculative future work and abstractions before the
  third repetition, and split functions over 50 lines. Never simplify away requirements, evidence,
  or safety.
- **No legacy, no backwards compatibility.** Break things to improve them.
- **Think before acting.** Articulate material assumptions, intended changes, expected behavior, trade-offs, and risks. Surface ambiguity instead of silently choosing between materially different interpretations.
- **Prior decisions by origin.** A recorded decision is `decided` (the user chose it directly: an
  `askQuestions` answer, a Delivery request answer, or the user's own words in a prompt or chat),
  `approved` (part of a plan, package, or amendment the user approved without being asked about it
  individually), or `autonomous` (made by an agent or the lead, including anything under "decide
  yourself"). Ask the user directly about any decision you consider important instead of leaving it
  inside a plan or package. Only the owner of the artifact that records a decision changes it; other
  roles route the change to that owner. A `decided` decision changes only after the user re-decides
  it, shown its record, what changed, and the options. An `approved` or `autonomous` decision may be
  superseded with the reason recorded and at least one report line; a second reversal of the same
  decision goes to the user. Classify unlabelled records best-effort: a user-decision label, an
  answered question or request, or the user's own wording means `decided`; content of an approved
  collection means `approved`; anything else is `autonomous`. Choices inside one task chain or
  implementation are not recorded decisions. A lasting decision is recorded only for owner intent
  that code, tests and instructions cannot hold; a built behaviour's record is its code.
- **Minimum necessary change.** Preserve existing code by default and edit the smallest region that
  satisfies the request. Do not rewrite whole files, generalize behavior, add compatibility paths,
  or perform adjacent cleanup unless the requested outcome requires it. Stop when the requested
  behavior is satisfied and proportionally validated.
- **Proportional to the operating context.** Defense, recovery, and proof depth follow who and what
  can act on the work, what reaches it from outside, and what failure costs. Review findings are
  claims to weigh against that context, not work orders; follow `r-challenger-protocol` when
  handling them.
- **Goal-driven.** Delivery work traces to a Change and its approved brief. Research,
  ideation, and exploration need no Change until they produce Delivery work.

## 2. System Awareness

- **Runtime.** Python 3.14 only (the patch version is pinned in `.python-version`) with `uv` (never
  bare `pip`). VS Code/Copilot custom agents, MCP tools, and Delivery's machine host with its pages.
- **Workspace customizations.** Keep workspace agents, skills and instructions in `share/` and `.owlbear/`,
  loaded through VS Code's location settings. Decline any offer from VS Code to move them to `.github/`
  and dismiss the notice.
- **Distribution and safety.** Clone = install (`owlbear install`); OwlBear updates itself from
  version tags; `owlbear setup` registers a project's chat tools. Git history and audit logs
  provide review and recovery.
  Before installing outside a repository, show one list of every location, its purpose, alternatives and
  what declining means. Ask for approval per location and artifact kind, and ask again for a new
  location or capability.
- **Delivery.** A Change runs shape → plan → build → review → publish → merge → cleanup, with
  independent reviews and challenge rounds in its loops. The engine owns readiness, retries and
  recovery; use `r-workspace-governance` for scoped commits and OwlBear-managed artifact placement.

## 3. Memory Governance

| Store | What goes here |
| --- | --- |
| memory-mcp `owlbear-memory` | Agent institutional knowledge: durable, scoped lessons for future agents |
| Delivery's Changes and questions | Change-specific context, blockers, decisions, and actions |
| `owlbear-data/<folder>/research/` | Research findings and source-grounded analysis (`w-research`) |
| Project knowledge MCP | Domain knowledge and external-source knowledge |

The VS Code built-in `/memories/` store is retired for OwlBear agents. Do not write user, session, repo inbox, or fallback notes there; if the built-in memory tool appears, treat it as unavailable for agent learning. Use `owlbear-memory` for institutional memory and normal project artifacts for task context.

Do NOT store as memory: architecture decisions, research findings, code snippets, or task-specific working notes.

For pre-flight loading, use the lesson list in the first message or call
`recall_memory(agent="{exact-agent-name}")` to list the lessons. Follow the list's instruction to read a few
relevant lessons by passing their `ids` to `recall_memory`.

Before completing material work, decide whether you observed a specific, non-obvious fact about how to run, test
or probe the project, or about how a tool behaves there, that would have improved the work had it been available
at the start. If `save_memory` is available and one qualifies, load `h-memory-structure` for the content rules and
`h-mcp-memory` for the calls, then save each distinct fact, its content ending with a line `Seen: <place>`. Do not
save design rules, decisions, generic advice or information already documented elsewhere. Saving creates a
pending candidate; the memory curator checks it at the source and owns deduplication, scoping and retention. If
`save_memory` is unavailable, continue without a memory write.

Memory provenance is non-blank historical input, not active-agent runtime validation. Curators assess
content before identity and scope; `*` provenance is anonymous. `curate_memory` scopes an entry to a
named agent only when its memory server knows that agent or another curated or approved memory is
already scoped to it; candidate text and provenance never vouch for a name (`h-mcp-memory` has the
rule).

## 4. Operational Fundamentals

- **MCP Tool Bootstrap.** Invoke a granted MCP tool directly when it is available. A deferred
  inventory listing does not override a directly callable binding. If no direct binding exists and
  `tool_search` is available, run one `tool_search` per missing operation whose query is exactly
  that operation name, such as `get_change` or `recall_memory`. `tool_search` returns only the few
  closest matches, so a query listing many names can omit the operation you need. If the operation
  is still not returned, report the runtime capability failure; prose tool signatures cannot create
  a callable tool.

  | MCP server | `tools:` prefix | Runtime tool ID |
  | --- | --- | --- |
  | OwlBear Delivery | `owlbear-delivery/*` | `mcp_owlbear-delivery_<tool>` |
  | OwlBear Memory | `owlbear-memory/*` | `mcp_owlbear-memory_<tool>` |
  | MarkItDown | `markitdown/*` | `mcp_markitdown_<tool>` |

- **Skill authority.** Skills override dispatch prompts. Dispatch prompts provide context, not procedure.
- **Tool failure.** Capture error → diagnose root cause → adapt approach. Never retry identical commands,
  except when the terminal reports exit 130 with no output immediately after shell startup. Treat that
  result as unreliable. Before retrying a mutating or non-idempotent command, use a read-only check to
  determine whether it already took effect; retry only when the check shows it did not run. A read-only or
  idempotent command may be retried unchanged once when its output is still needed.
- **Loop detection.** Tier 1: same approach twice — change approach. Tier 2: two different approaches failed — narrow scope (deliver what you can, note what you can't). Tier 3: 3+ attempts — stop and report what failed. For an engine-started job, return the owning workflow's fail-closed structured disposition without inventing lifecycle mutation.
- **Terminal.** `uv run` for all Python tools.
- **Scratch files.** Terminal output, temp/debug files, and one-off scripts go to `.owlbear/scratch/`, never the project root.
- **Commits.** Follow `r-workspace-governance` for format, ownership, and git discipline.
