# owlbear-memory — Memory Primitives

Transport-free memory primitives for the OwlBear pipeline. Provides Pydantic models,
domain error types, and atomic file I/O for markdown-backed memory entries — no HTTP or
CLI dependency. Suitable for embedding in MCP servers and the Delivery engine's Memory page.

**Use this guide when:** you need to extend file-backed memory storage, entry lifecycle rules, or the
engine API used by MCP and the Memory page.

The MCP save tool records observed procedural or tool facts with a final `Seen: <place>` line (see the
[lesson content rules](../../share/skills/h-memory-structure/SKILL.md)). The curator checks lessons against the
project's source. The evidence line is part of the content, not a file field; the engine still reads older entries.

Package map: [serve/README.md](../README.md) · Project README: [README.md](../../README.md)

---

## Launch / Usage

Import and use directly:

```python
from owlbear_memory import MemoryEngine, MemoryEntry, MemoryCategory, MemoryState
from owlbear_memory import (
    ConcurrencyError,
    NotFoundError,
    TransitionError,
    ValidationError,
)
from owlbear_memory.storage import read_entry, write_entry, delete_entry
from pathlib import Path

# High-level engine (recommended for most callers)
memory_dir = Path(".owlbear/memory")
engine = MemoryEngine(memory_dir)
entries = engine.get_entries()  # mtime-gated reload
entry = engine.save(
    title="My entry",
    content="...",
    categories=[MemoryCategory.DOMAIN_KNOWLEDGE],
    confidence=0.9,
    source_agent="builder",
    scope_agents=[],
)

# Low-level storage (use for direct file manipulation only)
entry_path = memory_dir / "my-entry.md"
entry = read_entry(entry_path)
write_entry(entry_path, entry, memory_dir=memory_dir)
delete_entry(entry_path, memory_dir=memory_dir)
```

---

## Configuration

The package reads no environment variables and has no standalone launch command. Pass the
workspace memory directory to `MemoryEngine` or the storage functions explicitly; the
`owlbear-memory-mcp` adapter chooses it (the project's folder in the shared data repository, else
`.owlbear/memory`). The engine creates the directory when it is constructed. The adapter owns MCP
configuration and user-facing
lifecycle operations.

---

## Models

### `MemoryEntry`

Pydantic `BaseModel` representing a single markdown-backed memory entry.

| Field | Type | Notes |
| --- | --- | --- |
| `id` | `str` | UUIDv4 string |
| `title` | `str` | Non-blank |
| `content` | `str` | Max 1024 characters |
| `categories` | `list[MemoryCategory]` | At least one required |
| `confidence` | `float` | Range 0.7–1.0 |
| `state` | `MemoryState` | Default: `pending` |
| `outstanding_count` | `int` | Default: `0`; incremented by assessment tool when entry was outstanding |
| `unremarkable_count` | `int` | Default: `0`; incremented by assessment tool when entry was unremarkable |
| `didnt_use_count` | `int` | Default: `0`; incremented by assessment tool when entry was skipped |
| `score` | `float` | Default: `0.0`; set to `confidence` on `save()` and never updated: ranking works the score out from the ratings and the owner's points |
| `scope_agents` | `list[str]` | Default: `[]`; supplied members must be nonblank strings; `*` means all agents. MCP curation requires scope when promoting pending entries. |
| `source_agent` | `str` | Non-blank; frozen after creation |
| `created_at` | `str` | Timezone-aware ISO 8601 timestamp |
| `updated_at` | `str` | Timezone-aware ISO 8601 timestamp |
| `approved_at` | `str \| None` | Timezone-aware ISO 8601 timestamp; optional |
| `challenges` | `list[ChallengeRecord]` | Default `[]`; at most two records with `task_id`, challenged `revision`, and `recorded_at`; legacy values migrate on load; cleared by `resolve()` and kept by edits and tombstone deletion |

### `MemoryCategory` (StrEnum)

| Value | Meaning |
| --- | --- |
| `domain-knowledge` | Facts about a domain |
| `behaviour` | Agent behavioural norms |
| `pitfall` | Known failure modes or anti-patterns |
| `process` | Workflow or procedural knowledge |
| `tool-usage` | How to use a tool correctly |
| `goal` | Objectives the agent should pursue |
| `personality` | Tone or persona traits |
| `preference` | User or project preferences |
| `env-context` | Environmental or workspace context |

### `MemoryState` (StrEnum)

| Value | Meaning |
| --- | --- |
| `pending` | Newly created, awaiting curation |
| `curated` | Reviewed and refined |
| `approved` | Accepted for active use |
| `contested` | Under dispute; visible in recall; field edits preserve this state — use `resolve()` to return to approved |
| `disputed` | Challenged as incorrect; excluded from recall; field edits preserve this state — use `resolve()` to return to approved |
| `stale` | Flagged as potentially outdated; excluded from recall; field edits preserve this state — use `resolve()` to return to approved |
| `deleted` | Logically deleted (file may still exist) |

### Revision-Bound Assessment Receipts

The Memory MCP recall block places `Revision: {revision}` immediately after
`Entry ID:`. An `assess_memories` batch uses one `task_id` of 1-128 printable
ASCII characters without whitespace and items with exactly
`{entry_id, revision, bucket}`. The revision must be the value supplied by the
entry the caller recalled.

`record_assessment` and `record_factually_wrong` return `AssessmentResult` with
`entry`, `already_applied`, and `recorded_bucket`. The first receipt for a task,
entry, and revision determines the bucket; a repeat returns it without another
counter or state update. Different task IDs are assessed separately. Receipts
are stored with the entry for its current revision only, keeping at most 20 and
evicting the oldest first as needed to remain within 8192 bytes. The newest
receipt is retained; if it cannot fit, the assessment is refused without
changing counters, state, or receipts. A revision mismatch is refused before
mutation and reports the current revision. Re-recall before submitting
feedback about changed content. Content edits preserve assessment counters
but remove receipts for the previous revision.

---

## Storage Primitives

All storage functions enforce path containment (resolved path must be within
`memory_dir`) and symlink rejection before any I/O.

### `read_entry(path: Path, *, read_errors: dict[str, str] | None = None) -> MemoryEntry | None`

Reads one memory entry file. Returns `None` for any of:

- Symlink or non-existent file
- File larger than 8 192 bytes (`> 8KB`)
- YAML parse error or missing frontmatter
- Pydantic validation failure

Never raises on malformed input (lenient read contract).
When supplied, `read_errors` collects each skipped file's safe typed diagnostic, keyed by the
supplied path. Valid reads leave the collector unchanged. Validation details include parser kind
and position or schema location and error code, never private YAML snippets, invalid values or
Pydantic input/context. YAML constructor failures retain their kind, not rejected scalars;
unknown property names and raw validation exception chains are omitted too.
Operational read failures retain their type, message, path and notes.

### `read_entry_strict(path: Path) -> MemoryEntry`

Reads one entry using the same parser and validation rules as `read_entry`, but raises a safe
`ValueError` diagnostic for invalid files. Batch operations use this form when they must fail
closed instead of silently skipping malformed memory.

### `read_entry_bytes_strict(raw: bytes) -> MemoryEntry`

Parses an in-memory entry snapshot with the same size, YAML, and schema validation rules. Batch
operations use this form for staged Git snapshots.

### `write_entry(path: Path, entry: MemoryEntry | dict, *, memory_dir: Path) -> None`

Writes one memory entry file atomically:

1. Validates `entry` via Pydantic (strict — raises `PydanticValidationError` on failure)
2. Asserts path containment and rejects symlinks (raises `ValueError` on violation)
3. Validates the final UTF-8 Markdown representation is at most 8 192 bytes and round-trips
   unchanged through the canonical reader (raises an actionable `ValueError` before touching the
   target when it does not)
4. Writes content to a same-directory temp file via `mkstemp`, then replaces the target with
   `Path.replace()` (atomic on POSIX)

### `delete_entry(path: Path, *, memory_dir: Path) -> None`

Removes one memory entry file. Raises `NotFoundError` if the file does not exist.
Raises `ValueError` on containment or symlink violations.

---

## Error Types

| Exception | Raised when |
| --- | --- |
| `NotFoundError` | An entry file does not exist |
| `ConcurrencyError` | A stale optimistic-concurrency token does not match the freshly loaded entry |
| `MemoryBusyError` | The writer lock cannot be acquired before its deadline; a `ConcurrencyError` subtype |
| `ValidationError` | User input or payload validation fails (caller use) |
| `TransitionError` | A memory state transition is not permitted (caller use) |

---

## Engine

### `MemoryEngine`

Orchestrates storage primitives with state-machine enforcement, optimistic concurrency
control (OCC), and per-file stat-signature freshness checks. This is the primary entry point
for consumers that need to read or mutate memory entries.

```python
engine = MemoryEngine(memory_dir)  # memory_dir created if absent
```

#### Scoring values

The library ships no value for them: the owner sets them in the global settings and passes them in.

| Value | Meaning |
| --- | --- |
| `Points(outstanding_boost, unremarkable_penalty)` | What each outstanding and unremarkable rating is worth to an entry's score |
| `stale_factor` | The multiple of the outstanding and unremarkable ratings that skipped ratings must exceed before an entry goes stale |

#### `compute_score(confidence, outstanding_count, unremarkable_count, points) → float`

Computes a memory entry score:

```text
score = confidence + (outstanding_count × points.outstanding_boost) − (unremarkable_count × points.unremarkable_penalty)
```

`entry_score(entry, points)` applies it to an entry. Recall ranks by this score, worked out per request. The stored
`score` is set to the confidence on `save()`, is never updated and ranks nothing.

Both are exported from the `owlbear_memory` package top-level, together with `Points`.

#### `check_slot_efficiency(entry: MemoryEntry, stale_factor: int) → bool`

Returns `True` when `didnt_use` slots dominate assessed slots:

```text
entry.didnt_use_count > stale_factor × max(entry.outstanding_count + entry.unremarkable_count, 1)
```

Exported from the `owlbear_memory` package top-level. Used internally by `MemoryEngine.try_stale_transition`.

#### `validate_scope_agents(value: list[str]) → list[str]`

Validates the shared scope invariant and returns the original list when every member is a nonblank
string. The universal `*` member is allowed; an empty list is allowed for pending entries.

| Method | Signature | Notes |
| --- | --- | --- |
| `get_entries()` | `() → list[MemoryEntry]` | Reparsed when an entry file's name, inode, size, or `mtime_ns` changes |
| `get_entry(id)` | `(str) → MemoryEntry` | Raises `NotFoundError` |
| `save(...)` | `(title, content, categories, confidence, source_agent, scope_agents) → MemoryEntry` | Creates pending entry; initializes `score = confidence`, all counters to `0`; no OCC |
| `approve(id, expected_updated_at=None, *, expected_revision=None)` | `(str, str \| None) → MemoryEntry` | curated → approved; exactly one OCC token; raises `TransitionError` / `ConcurrencyError` |
| `resolve(id, expected_updated_at)` | `(str, str) → MemoryEntry` | contested/disputed/stale → approved; sets `approved_at` and clears challenges; raises `TransitionError` / `ConcurrencyError` |
| `record_factually_wrong(entry_id, task_id, *, expected_revision)` | `(str, str, *, expected_revision: str) → AssessmentResult` | Records the factually-wrong confirmation cycle. A repeated task, entry, and revision returns the first result; raises `TransitionError`, `ConcurrencyError` (revision mismatch), or `ValidationError` (invalid `task_id`). |
| `record_assessment(entry_id, bucket, *, task_id, expected_revision, stale_factor)` | `(str, str, *, task_id: str, expected_revision: str, stale_factor: int) → AssessmentResult` | Increments the selected counter, leaves the stored `score` alone, and may transition the entry to `stale` under *stale_factor*. A repeated task, entry, and revision returns the first recorded bucket without applying again; raises `TransitionError`, `ConcurrencyError`, or `ValidationError`. |
| `edit(id, fields, expected_updated_at=None, *, expected_revision=None)` | `(str, EditPayload, str \| None) → MemoryEntry` | State-machine rules apply; exactly one OCC token; contested/disputed/stale preserve their state while fields are updated; deleted entries are blocked; raises `TransitionError` / `ConcurrencyError` |
| `delete(id, expected_updated_at=None, *, expected_revision=None)` | `(str, str \| None) → MemoryEntry` | Hard-delete for pending, soft-delete for curated/approved/contested/disputed/stale; exactly one OCC token; raises `TransitionError` / `ConcurrencyError` |
| `try_stale_transition(entry, stale_factor)` | `(MemoryEntry, int) → MemoryEntry` | Reloads under the writer lock and checks the passed entry's `updated_at`; raises `ConcurrencyError` if stale, even when no transition would occur. Returns unchanged entry when the predicate is False or state is ineligible; otherwise eligible entries become stale. |
| `load()` | `() → list[MemoryEntry]` | Force full reparse; skips malformed files (lenient) |

#### State Machine

| From | Action | To | Notes |
| --- | --- | --- | --- |
| `pending` | `edit` (scope_agents non-empty) | `curated` | |
| `pending` | `edit` (scope_agents absent/empty) | `pending` | Field update only |
| `pending` | `delete` | (removed) | Hard-delete: file removed from disk |
| `curated` | `approve` | `approved` | Sets `approved_at` |
| `curated` | `edit` | `curated` | Field update only |
| `curated` | `delete` | `deleted` | Soft-delete |
| `approved` | `record_factually_wrong` | `contested` | Records the first challenge; clears `approved_at` |
| `curated` | `record_factually_wrong` | `contested` | Records the first challenge |
| `contested` | `record_factually_wrong` (no challenges) | `contested` | Records the first challenge on a legacy entry |
| `contested`/`disputed` | `record_factually_wrong` (task already challenged) | (unchanged) | Returns `already_applied` without writing |
| `contested` | `record_factually_wrong` (new task, one challenge) | `disputed` | Appends the second challenge; excluded from recall |
| any other state | `record_factually_wrong` (new task) | — | Raises `TransitionError` |
| `approved` | `edit` | `curated` | Clears `approved_at` |
| `approved` | `delete` | `deleted` | Soft-delete |
| `contested` | `resolve` | `approved` | Sets `approved_at` |
| `disputed` | `resolve` | `approved` | Sets `approved_at` |
| `stale` | `resolve` | `approved` | Sets `approved_at`; resets only `didnt_use_count` to `0`; preserves other counters |
| `contested` | `delete` | `deleted` | Soft-delete |
| `disputed` | `delete` | `deleted` | Soft-delete |
| `stale` | `delete` | `deleted` | Soft-delete |
| `contested`/`disputed`/`stale` | `edit` | (unchanged) | Field update only; preserves the exceptional state |
| any | `approve`/`edit`/`delete` when `deleted` | — | Raises `TransitionError` |
| `approved`/`curated`/`contested` | `try_stale_transition` (auto) | `stale` | After the OCC check, fires when `check_slot_efficiency` returns True |
| any | `try_stale_transition` | (unchanged) | After the OCC check, no-op when the predicate is False or the state is ineligible |

#### OCC

All mutation methods (`approve`, `resolve`, `edit`, `delete`) accept `expected_updated_at` (str).
For methods using `expected_updated_at`, a non-`None` token that does not match the on-disk
`entry.updated_at` raises `ConcurrencyError`. `record_factually_wrong` and `record_assessment`
instead require `expected_revision` from the caller's recalled entry; a mismatch raises before
state, counters, or receipts change. `save()` creates new entries and does not require an OCC token.

For `approve`, `edit` (the engine operation behind MCP `curate_memory`), and `delete`, the engine
also accepts `expected_revision`; each call must supply exactly one token. The Memory page uses
`expected_updated_at`, while the MCP adapter uses `revision` as `expected_revision`. Both token
forms are validated by the same `MemoryEngine` against the current entry before mutation.

Before a mutation, the engine reloads under the writer lock and checks the token against the
freshly loaded entry, so a stale token raises `ConcurrencyError` instead of overwriting a newer
entry. `try_stale_transition(entry)` uses the passed entry's `updated_at` as its token.

#### Writer model

Use `MemoryEngine` for coordinated entry writes; the Memory MCP batch commit uses the same lock.
It is an exclusive advisory `flock` on the resolved memory directory, serializes same-process
engines and other processes, and is re-entrant on the owning thread. One bounded deadline covers
in-process and cross-process contention (30 seconds by default). A timeout raises
`MemoryBusyError`, a `ConcurrencyError` subtype. Reads stay lock-free; low-level `storage` writes
do not acquire this lock. No lock file or second locking protocol is used.

#### Lenient Read

`get_entries()` and `load()` skip unparseable files and track the count of skipped
files in `engine.parse_errors` and their safe diagnostics in `engine.read_errors`, keyed by file
path. Entries, count and diagnostics describe the same loaded snapshot: cached reads retain the
diagnostics, and a successful fresh load clears resolved errors. `get_entry()` includes these
diagnostics when an entry cannot be found in an incomplete read.

`health()` independently returns `MemoryHealth.unreadable_paths`, `duplicate_paths` and
`read_errors` (keyed by relative filename), without changing the engine's cache, parse count,
diagnostics or files. `selection.stored(folder)` returns `Read.entries`, `unreadable` and
`read_errors`; `complete` remains false when any entry was unreadable. A missing folder remains
complete and empty without being created.

When duplicate UUIDs are found across files, the entry
with the latest `updated_at` is canonical. Ties prefer `<id>.md`, then the lexicographically
first relative path. Reads and `health()` report or select duplicates without writing.

Before every mutation, the engine reloads under the writer lock and repairs duplicate IDs.
Identical copies are removed. Each differing copy is preserved as a new pending entry with a
`[Recovered duplicate ID <id>]` title prefix, reset assessment counters, and its original
content, provenance, and scope. The canonical file keeps the original ID. If repair cannot
complete, `DuplicateEntryError` names the ID and relative paths and the triggering mutation
does not run. A partial repair keeps any new entries already written and leaves remaining
duplicate source files for a later retry. `repair_duplicate_ids(memory_dir)` is exported for
batch operations; callers must hold `writer_lock` for that directory.

### Read freshness

Before each `get_entries()` call, the engine scans the memory directory once and records
the name, inode, size, and `mtime_ns` of each `.md` entry. A changed signature triggers the
existing full parse; an unchanged signature returns cached entries without opening or
parsing entry files. This detects in-place rewrites that preserve the inode and directory
mtime but change file size or `mtime_ns`. `load()` remains the explicit force refresh.
Reads do not acquire the writer lock or write to the memory directory.

The per-call cost was measured on a temporary filesystem store containing 100 synthetic
entries. After warming the engine with one `get_entries()` call, 1,000 repeated calls were
timed with `time.perf_counter_ns()`: median 0.195 ms, p95 0.230 ms, and maximum 0.489 ms.
An unchanged call is bounded to one directory scan and one metadata stat per `.md` entry
(100 stats for this store), or O(n) metadata operations; entry contents are not read. The
timing includes the returned-list copy and is an observation from this machine, not a
portable latency guarantee.

### Batch commit integration

The Memory MCP batch operation holds the same writer lock from its fresh snapshot and validation
through `git commit`. It stages only validated non-pending memory entries and permitted tracked
deletions; unrelated staged paths remain staged and are not committed. Before committing, it
rechecks working-tree bytes and staged blobs against the snapshot. Afterwards it verifies both the
complete committed path set and each committed blob.

A tracked duplicate-copy deletion is allowed when another file still carries the ID. If that
survivor is pending, the deletion remains unstaged and is reported in `deferred_deletions`; the MCP
result includes that field and the CLI prints a `note: deferred duplicate deletions: ...` line.
Curate the survivor, then run the batch again to commit the deferred removal. Other reviewed entries
must be soft-deleted and committed as tombstones before their files are purged.

Pre-commit recheck failures, later validation failures, and Git or hook failures can leave memory
paths staged; the operation does not restore the index. A post-commit verification failure is
reported after `HEAD` may have moved and does not reset Git state. Inspect `git status`, the staged
diff, and `git show --stat HEAD` before retrying. See the [Memory MCP batch-commit contract](../memory-mcp/README.md#batch-commits).

---

## Dependencies

| Package | Purpose |
| --- | --- |
| `pydantic >= 2.13.4` | Model validation |
| `ruamel.yaml >= 0.19.1` | Safe YAML parsing for frontmatter |
