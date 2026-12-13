---
name: h-memory-structure
description: "Handbook: Memory entry structure — tiers, entry shape, and content-quality bar"
user-invocable: false
---

# Memory Entry Structure

> **Audience:** Agents writing post-task reflections and Delivery's memory curator. **When:** Before calling `save_memory` (entry shape and quality checks) and during curation sessions. **Why:** Ensures entries meet the structural and quality bar for long-lived agent knowledge.

Structural standards for project memory entries in MCP (`owlbear-memory`) storage. Covers entry shape, tier selection, deduplication, and quality enforcement.

For tool syntax, see `h-mcp-memory`. Delivery's `owlbear-curator` role owns the curation workflow.

## Entry Shape

Memory entries use markdown body + YAML frontmatter. Core fields:

| Field | Type | Constraint |
| --- | --- | --- |
| `id` | str | Stable identifier (UUID recommended) |
| `title` | str | Required, non-empty |
| `categories` | list[str] | One or more values from the 9-value enum |
| `confidence` | float | Inclusive `[0.7, 1.0]` |
| `state` | str | One of: `pending`, `curated`, `approved`, `contested`, `disputed`, `stale`, `deleted` |
| `content` | str | Markdown body |
| `scope_agents` | list[str] | Scope list (empty list allowed); supplied members must be nonblank strings; `*` means all agents |
| `source_agent` | str | Required; immutable historical provenance marker |
| `recommended` | `project` or `global` | Optional: the saver's recommended scope (TD-293); omitted when unset |
| `origin` | str | Optional, on a Global entry: the project folder it was made global from (TD-292); it moves back only there; omitted when unset |
| `created_at` | str | UTC timestamp |
| `updated_at` | str | UTC timestamp |
| `approved_at` | str \| null | Approval timestamp (set on approve, cleared on downgrade/delete) |

Enumerations and ranges used by the schema:

- `categories` values: `domain-knowledge`, `behaviour`, `pitfall`, `process`, `tool-usage`, `goal`, `personality`, `preference`, `env-context`
- `state` values: `pending`, `curated`, `approved`, `contested`, `disputed`, `stale`, `deleted`
- `confidence` range: inclusive `[0.7, 1.0]`

This schema is validated by `MemoryEntry` in the `owlbear-memory` package; `memory-mcp` owns MCP-boundary validation and projections.

## Tier-Content Fit

Per `owlbear-system.instructions.md` § Memory Governance (single source of truth):

| Content type | Tier | Store |
| --- | --- | --- |
| Agent institutional knowledge (queryable) | MCP canonical | `owlbear-memory` |
| Job-specific context and working state | Native artifacts | Change/job records or `.owlbear/scratch/` |
| Architecture decisions | Not memory | Native change decisions and requests |
| Research findings | Not memory | `owlbear-data/<folder>/research/` (`w-research`) |
| Code snippets, task-specific context | Not memory | Do not record |

The VS Code built-in `/memories/` store is retired for OwlBear agents. Do not use it for user preferences, session notes, repo inbox notes, or fallback agent learnings.

## MCP Relationship

MCP memory is canonical.

| Situation | Action |
| --- | --- |
| Standard post-task reflection | Write MCP via `save_memory` |
| MCP tool unavailable or errors | Proceed without memory write; do not use `/memories/` fallback |
| Curation pass | Check pending entries and selected stored lessons against their project's source |
| Pre-flight knowledge load | MCP only (`recall_memory(agent="{agent_name}")`); a Delivery step gets them in its first message instead |

The always-loaded `owlbear-system.instructions.md` Memory Governance section triggers post-work
reflection.

## State Model

Lifecycle transitions are controlled by the memory service. MCP tools expose ordinary curation,
approval, assessment, and deletion; the Delivery engine's Memory page is the human resolution surface
for exceptional states.

| From | To | Trigger | Tool |
| --- | --- | --- | --- |
| `pending` | `curated` | Curator assigns non-empty scope during curation | `curate_memory` |
| `curated` | `approved` | User approval | `approve_memory` |
| `approved` | `curated` | Any curation edit (auto-downgrade) | `curate_memory` |
| `curated` / `approved` | `contested` | First factually-wrong assessment | `assess_memories` |
| `contested` | `disputed` | A second task reports the entry factually wrong | `assess_memories` |
| `curated` / `approved` / `contested` | `stale` | Non-use exceeds the slot-efficiency threshold | `assess_memories` |
| `contested` / `disputed` / `stale` | `approved` | User resolves the exceptional state | Memory page (`MemoryEngine.resolve`) |
| `pending` | `deleted` | Prune noise/duplicates (hard delete from disk) | `delete_memory` |
| `curated` / `approved` / `contested` / `disputed` / `stale` | `deleted` | Retire guidance (soft delete) | `delete_memory` |

`contested` remains recallable at curated priority. `disputed` and `stale` are excluded from recall.
MCP curation edits are blocked for all three exceptional states until the user resolves them on the
Memory page. Tool responses include hints describing the transition or deletion branch applied.

## Revision-Bound Assessment Feedback

Each `recall_memory` block places `Revision: {revision}` immediately after
`Entry ID:`. An `assess_memories` batch has a `task_id` of 1-128 printable ASCII
characters without whitespace; each item has exactly `entry_id`, `revision`,
and `bucket`.

The engine stores one receipt with the entry for each task, entry, and current
revision. Repeating that tuple does not apply feedback again and returns
`already_applied: true` with the first `recorded_bucket`; a different task ID
is a distinct assessment. Receipts are current-revision-only and bounded to 20
entries and 8192 serialized bytes. Oldest receipts are evicted first as needed,
while retaining the newest; if the newest cannot fit, the assessment is refused
without effect. Stale feedback is refused with the current revision and must
not be re-submitted until the caller re-recalls the entry. Content edits keep
assessment counters but remove receipts for the previous revision.

## Candidate Production

`save_memory` creates an unscoped pending candidate in the project. The saver recommends its scope with `where`:
`project` for a lesson specific to this project, `global` for one that holds in any project (TD-293); the
curator or the owner decides. At creation, `source_agent` must be non-blank;
it is a self-reported immutable historical provenance marker, not active-agent runtime validation.
Stored provenance remains historical when that agent is later retired. Curators classify content
before provenance or scope. `*` is anonymous provenance and does not establish a named scope; a
named scope comes only from `curate_memory`, which never takes the candidate's own text as proof
(`h-mcp-memory` has the rule).
Ordinary writers do not need `list_memories` or `read_memory` authority and must not attempt
store-wide deduplication before saving. Avoid a duplicate only when the same insight is already
visible in the current context. The memory curator performs cross-store comparison, conflict
handling, relevance scoping, and pruning in Delivery's `owlbear-curator` role.

## Content-Quality Bar

Save only a specific, non-obvious fact about how to run, test or probe this project, or how a tool behaves
here, that you or a reviewer working for you observed. End the content with one line `Seen: <place>`: the
repository path and function, test or heading, or the command and its output. When no source file can show
the tool's behaviour, quote the command and output and follow them with "(the source cannot show it)".
Never save code design rules, decisions, plan notes, task notes or code.

Write one actionable lesson, not a list of tips. A task ID or tool name on its own does not locate the
evidence. The curator checks the place against the project's source; a new lesson that can still come true
waits until the source supports it.

An entry **fails** if any of the following are true:

- Generic: "always write tests", "use type hints", "be careful with async"
- No place where the fact was observed
- Unvouched named scope: an agent the memory server does not know and no other curated or approved
  entry is scoped to; `curate_memory` refuses it
- Duplicate: substantially the same as an existing approved entry

**Confidence calibration:**

| Confidence | When to use |
| --- | --- |
| 0.7 | Single occurrence, plausible but unverified |
| 0.8 | Single occurrence, verified by test or observation |
| 0.9 | Recurring pattern (2+ tasks) |
| 1.0 | Reserved — do not use |

## Anti-Patterns

1. **Storing research findings as memory entries.** Research belongs in the project's research folder of the data
   repository (`w-research`); memory is for agent behavioral learnings.
2. **Writing to `/memories/` for agent learnings.** The built-in store is retired. Agent learnings go to `owlbear-memory` only.
3. **Writer-assigned scope.** New candidates must remain unscoped. The curator assigns relevance
 scope during promotion.
4. **One entry per task regardless of insight count.** Record 0 entries if nothing notable happened. Record N entries for N distinct insights.
5. **Confidence below 0.7.** The server rejects it. Do not round up to bypass the floor — raise confidence only when evidence justifies it.
