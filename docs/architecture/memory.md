# Memory subsystem

The memory subsystem lives under `src/istota/memory/`. This page describes how the subsystem is wired into the rest of Istota — the executor (read path), the scheduler (write path), and the on-disk storage layout. For the conceptual layering and configuration, see [Memory](../reference/memory.md).

```
src/istota/memory/
├── __init__.py
├── sleep_cycle.py        # Cron pipeline (user + channel extraction, curation, retention)
├── search.py             # Hybrid BM25 + vector index, retention sweep
├── knowledge_graph.py    # Temporal triples (subject, predicate, object)
└── curation/
    ├── types.py          # SectionedDoc / Section
    ├── parser.py         # parse / serialize markdown sections
    ├── ops.py            # apply_ops with validation
    ├── prompt.py         # curation prompt + JSON-fence stripper
    ├── audit.py          # audit trail + USER.md fingerprints, in the KV store
    ├── file_lock.py      # per-file flock for runtime memory writes
    └── lint.py           # Phase-A lint pass over USER.md bullets
```

`memory/__init__.py` re-exports the public surface for back-compat. In-repo callers import explicitly (`from istota.memory.search import ...`). The `search()` function is intentionally not re-exported because it would shadow the `search` submodule.

## Read path: executor

The executor is the only consumer of memory data at task time. During prompt assembly (see [executor](executor.md)) it injects memory in this fixed order:

1. **User memory** (USER.md) — `read_user_memory_v2(config, user_id)` from `storage.py`. Auto-loaded into every interactive prompt, skipped for briefings.
2. **Knowledge graph facts** — `select_relevant_facts()` returns identity facts (subject == user_id) plus any fact whose subject or object appears in the prompt. User-subject facts whose predicate is *ephemeral* (`decided`, `interested_in`, `completed`, `acquired`, `disposed_of`, `traveled_to`) are **not** auto-loaded as always-on identity — they pass through the same prompt-relevance gate as third-party facts, so a one-off shopping decision only surfaces when the current task is about it (ISSUE-109 lever 2). Capped by `max_knowledge_facts`. Skipped for briefings.
3. **Group memory** (GROUP.md) — `read_group_memory(config, group_id)` for each group the task resolves to, under a heading per group and fenced, since several members write it. Skipped for briefings and for a task with public web reach.
4. **Channel memory** (CHANNEL.md) — `read_channel_memory(config, conversation_token)` when a token is set.
5. **Dated memories** — `read_dated_memories()` reads the last `auto_load_dated_days` files from `memories/YYYY-MM-DD.md`. Skipped for briefings.
6. **Recalled memories** — `_recall_memories()` runs a hybrid search using the task's effective prompt (typed request plus any transcript and OCR text) as the query, keyed on the user's namespace plus `channel:{token}` and the room's older tokens when applicable. In a room whose notes may have several authors, `CHANNEL.md`'s own chunks are not recalled (the file is already in the prompt) and dated channel notes are fenced. Off by default (`auto_recall = false`). Two ISSUE-109 scope levers shape the results: **recency decay** down-weights each hit by age with a half-life of `recency_half_life_days` (default 180; 0 disables) so dense old clusters don't outrank current context on sheer mass, and **episode windows** suppress any chunk whose `valid_until` has passed so time-boxed memories age out cleanly.

7. **Learned playbooks** — `_recall_playbooks()` queries only `source_type="playbook"` chunks and emits a `## Learned Playbooks` section. Gated on `playbooks.enabled` (off by default) and skipped for automated / `skip_memory` tasks.

A shared room leaves the sender's ambient memory out (ISSUE-576): in a room more than one human reads, and in a group-owned room at any headcount, USER.md, knowledge facts, dated memories, recall and playbooks are not loaded, though the `memory` skill still answers when asked. A task whose `memory` scope is withheld skips the same set. A guest's turn loses USER.md as well; a correspondent's turn (mail somebody else wrote) and a weak-surface turn (a text message) keep USER.md and the per-skill overlays, since they are fixed text the user wrote, and lose the rest (`Reach.standing_memory_loads` in `rooms/scopes.py`). See `.claude/rules/transport.md`.

Per-skill overlays are not in this list. They are user-written durable text like USER.md, but they ride inside the skills reference rather than in a memory section: `load_skills` appends `config/skills/<skill-name>.md` to that skill's body, so an overlay reaches the prompt only when its skill is selected. They are indexed as `skill_overlay` for explicit search and, like `user_memory`, are left out of `_recall_memories`' source list — a document already delivered whole on the path that needs it has nothing to gain from being recalled in fragments.

If the resulting memory section exceeds `max_memory_chars`, `_apply_memory_cap()` truncates in this order: recalled → knowledge facts → dated → playbooks. Playbooks are truncated last (most protected — an actionable procedure outranks recalled snippets and dated context). User, group and channel memory count toward the cap but are always preserved.

The read path is pure I/O and FTS5 lookups — there is no LLM call in the executor's memory layer.

## Write paths

### Per-task indexing (scheduler)

After every successful task, the scheduler indexes the conversation into `memory_chunks`:

```
process_one_task → execute_task → success
                ↓
                index_conversation(conn, user_id, task_id, prompt, result)
                ↓ (if conversation_token is set)
                index_conversation under channel:{token} as well
```

Filters that apply before indexing:

- `[memory_search] enabled` and `auto_index_conversations` must both be true.
- Silent scheduled jobs (`task.heartbeat_silent = True`) are skipped — high-volume retrieve-and-render crons have no recall value and were inflating `memory_chunks`.
- Incognito tasks, skill and command tasks (a program's output, not a model's answer), results with no final answer, and source types that deliver nowhere (an assignment wake) are skipped.
- The user's own namespace takes only the user's own turns (`rooms.scopes.turn_author`). A guest's or a correspondent's turn is never indexed there; the `channel:{token}` namespace takes every turn except a guest's.
- A scheduled job answering connected-account mail in its correspondent posture (`rooms.scopes.in_job_mail_posture`) is indexed in neither namespace, though its author is `own`: a stranger's mail steered its answer. `reindex_all` and both sleep cycles leave it out too.

`index_conversation()` chunks the text, content-hash dedupes, inserts into `memory_chunks` (FTS5 syncs via trigger), and embeds + writes `memory_chunks_vec` rows when `sqlite-vec` and `sentence-transformers` are both available. Indexing failures are caught and logged but never affect task completion.

### Nightly extraction (sleep cycle)

`check_sleep_cycles()` and `check_channel_sleep_cycles()` are polled on `briefing_check_interval` (default 60 s), but run **off** the loop thread — `_spawn_background_check("sleep-cycles", …, overlap_expected=True)` puts `_run_sleep_cycles` on its own daemon thread, because extraction makes synchronous per-user LLM calls and can take minutes. The interval is only the poll cadence; each check's own cron decides whether there is work, and the in-flight guard rather than the clock is what stops it re-firing. Each evaluates a per-user (or per-channel) cron expression and calls into `memory/sleep_cycle.py` when due.

`process_user_sleep_cycle()`:

1. Reads `sleep_cycle_state`: the last task this user's cycle read, as `(last_processed_completed_at, last_processed_task_id)`.
2. `gather_day_data()` takes the completed tasks after that watermark by `(completed_at, id)`, within `lookback_hours` on a first run and twice that afterwards, and drops any task in front of more than one human (`is_group_chat`; the channel sleep cycle is that room's one writer), any mail somebody else wrote, and any task of a job in its correspondent posture (`scopes.in_job_mail_posture`), which the channel sleep cycle drops as well. It partitions the rest into INTERACTIVE (turns the user wrote: `talk`, `email`, `web`, `sms`, `whatsapp`, `repl`, `cli`, `istota_file`) and AUTOMATED (every other source type, such as `scheduled`, `briefing`, `subtask`, `assignment`) sections. Interactive tasks get 80% of a 50,000-char budget; each task gets an equal share of the section budget (`interactive_budget // len(interactive)`, min-floored) with tail-biased truncation (40% head + 60% tail).
3. `build_memory_extraction_prompt()` includes the day data, the current USER.md (so Sonnet skips already-known facts), and a list of suggested predicates with usage hints.
4. Runs a privileged text-only model call through the **configured brain** (`make_brain(config.brain).execute(BrainRequest(...))`) — no streaming, no sandbox, no task queue. The sleep cycle is privileged orchestration: it goes through the brain abstraction (so a `native` deployment extracts with its own provider) but skips the isolation pipeline user-initiated tasks run through. Per-feature model overrides come from `[sleep_cycle]` (`extraction_model`, `curation_model`). The call's tokens are recorded in `task_usage` with `origin = "sleep_cycle"` and no task id.
5. `_parse_structured_extraction()` extracts `MEMORIES:` (bullets), `FACTS:` (JSON triples), `TOPICS:` (JSON map), and `PLAYBOOKS:` (distilled procedures). Missing or malformed sections degrade gracefully.
6. Writes the bullets only to `memories/YYYY-MM-DD.md`, appending when the day's file already exists. The date is the lookback window's day in the user's timezone, not the clock's: the run fires at 02:00, so the clock would name a day the window barely reaches (ISSUE-470).
7. Inserts each fact via `add_fact()` (fuzzy-deduped, except that a permanent single-valued fact is compared exactly and a differing value supersedes), and records each episodic fact's close date against the task it came from.
8. Indexes the dated file via `index_file(..., source_type="memory_file")` with a topic and an episode window per chunk: each bullet's `ref:N` marker maps to a topic from the TOPICS map and to its fact's `valid_until`, and a chunk takes those of its first ref. A chunk with no ref has a NULL topic and no window.
9. Writes and indexes the learned playbooks (Part B) under `source_type="playbook"`.
10. Advances the watermark to the last task the gather returned, not to whatever completed by now: a task that finishes during the brain call, or a lower id that finishes after a higher one, is read next time (ISSUE-1077). A refused write or a failed brain call stamps `last_run_at` and leaves the watermark (ISSUE-1078).
11. If `curate_user_memory` is on, calls `curate_user_memory()`.

Retention is not part of this function; see [Retention](#retention).

The whole pass is skipped when the primary brain is degraded. It calls the brain directly and consults the shared availability breaker (`brain/_fallback.primary_brain_unavailable`), so a `usage_limit` or `not_found` state means no extraction that night rather than a run that burns the quota reporting failures. This is the dominant real-world failure mode.

`process_channel_sleep_cycle()` is the same shape, keyed on `conversation_token`, runs in UTC, attributes each task by `user_id`, focuses on shared context, and indexes under namespace `channel:{token}` with `source_type = "channel_memory"`.

### USER.md curation

When `curate_user_memory = true`, the user sleep cycle ends with op-based curation rather than a full file rewrite:

```
curate_user_memory(config, user_id, conn)
  ├── read_user_memory_v2()              # current USER.md
  ├── read_dated_memories(max_days=3)    # last 3 days, capped at 8000 chars
  ├── parse_sectioned_doc()              # SectionedDoc
  ├── _load_kg_facts_text()              # current knowledge graph
  ├── find_temporal_bullets()            # Phase-A lint, log only: unseen dated bullets
  ├── _load_skill_overlay_inventory()    # skill overlay names + line counts, no bodies
  ├── build_op_curation_prompt()         # prompt builder
  ├── make_brain(config.brain).execute() # configured brain (text-only, no sandbox)
  ├── strip_json_fences() + json.loads() # {"ops": [...]}
  ├── memory_md_lock()                   # the same per-file lock runtime writes take
  ├── apply_ops()                        # (new_doc, applied, rejected)
  ├── (skip-write check on outcomes)
  ├── serialize_sectioned_doc() + write
  ├── index_file(source_type="user_memory")  # re-index for search
  ├── write_audit_log()                  # a row in the `_memory_audit` KV namespace
  └── _post_curation_summary()           # one-line message to log_channel
```

`apply_ops()` accepts five op shapes (`append`, `add_heading`, `remove`, `replace`, `remove_heading`), validates each independently, and never raises. Bad ops accumulate in `rejected` while good ones still apply. `remove` and `replace` reach bullets anywhere in a section, including inside `### subsections`; `replace` rewrites in place, `remove_heading` drops a whole section, and `append --subheading` targets a subsection.

The skip-write decision is outcome-based, not text-based: if every applied op was a no-op (`noop_dup` or `noop_no_match`), the file is left alone. Comparing serialized output against the file's current text would trigger a spurious rewrite whenever USER.md had harmless drift (CRLF, trailing whitespace on headings, missing trailing newline) that the round-trip normalized away.

The curation prompt offers five op shapes, as `{"ops": [...]}`:

- `{"op": "append", "heading": "...", "line": "..."}` adds a bullet at the end of the section's top region, or under one of its `### ` subsections with `"subheading": "..."`.
- `{"op": "add_heading", "heading": "...", "lines": [...]}` makes a new section.
- `{"op": "remove", "heading": "...", "match": "..."}` removes the one bullet in the section whose text contains `match`, in any case.
- `{"op": "replace", "heading": "...", "match": "...", "line": "..."}` rewrites that bullet in place.
- `{"op": "remove_heading", "heading": "..."}` drops a whole `## ` section.

The prompt has the current sections, the last 3 days of dated memories (at most 8000 characters) and the current facts, so that the model does not repeat a fact in `USER.md`.

#### Op rules and rejection reasons

The applier validates strictly:

- **Heading match** is case-sensitive exact against the parsed structure (the prompt asks the model to copy headings verbatim).
- **Bullet** means a line starting with `-`, `*`, or `1.` (and similar). Paragraphs and `### subheadings` are not bullets and are never touched.
- **`append` dedup**: identical bullet text in the target region (case-insensitive, after stripping the bullet marker) produces `noop_dup`. When the new bullet would land directly after a paragraph, a blank line is inserted to prevent the bullet visually fusing onto the paragraph; bullet → bullet adjacency is left as-is.
- **`append` heading-shape rejection**: bullets whose body starts with a heading-shaped token (`# `, `## `, …, `###### `) are rejected with `line_starts_with_hash`. Plain `#` followed by non-space (hashtags, footnote markers, "issue #42") is allowed.
- **`add_heading`**: rejects existing names, empty lines arrays, and headings that begin with `#`.
- **`remove` and `replace`**: zero matches → `noop_no_match` (quiet); multiple matches → `multiple_matches` rejection (the model must be more specific). A `replace` whose new text already exists as a bullet in the section is `noop_dup`.
- **`append` with a subheading** that does not exist in the section is rejected with `subheading_missing`.

Reject reasons recorded in the audit log: `unknown_op`, `missing_field`, `heading_missing`, `heading_exists`, `empty_line`, `empty_lines`, `empty_heading`, `empty_match`, `line_starts_with_hash`, `heading_starts_with_hash`, `multiple_matches`, `subheading_missing`, `pinned_section`, `pinned_heading`, `heading_contains_newline`, `line_contains_newline`.

Outcomes recorded for applied entries: `applied`, `noop_dup`, `noop_no_match`.

#### Audit log

The trail lives in the framework KV store (`istota_kv`), in the reserved `_memory_audit` namespace — one row per write event, keyed by the event's UTC timestamp plus a per-second counter (`2026-04-28T09:00:00Z-000`). Timestamps sort lexically, so listing the namespace reads the log oldest-first. Each value is a JSON object:

```json
{"ts": "2026-04-28T09:00:00Z", "user_id": "alice", "applied": [...], "rejected": [...]}
```

The entry is written when at least one op was rejected even if no ops applied (so silently-bad runs are reviewable). Truly empty runs (no ops at all) leave no audit trace. There is no retention in v1.

Two more values sit in the reserved `_memory_curation` namespace: `last_seen` (USER.md's size and sha256 as of the last write that went through the ops engine, which is what bypass detection compares against) and `lint_seen` (the Phase-A lint dedup set).

**These namespaces are not reachable from the `kv` skill.** Every namespace beginning with `_` is refused by the skill CLI and by the deferred-op applier behind it, and hidden from `istota-skill kv namespaces`. Both checks are needed: the CLI covers a host-side call, the applier covers a sandboxed task, whose `kv set` writes a JSON op file the scheduler replays rather than touching the database. The boundary itself is that the framework database is bound into no sandbox at any path; the refusal stops a task reaching the same rows through the one tool that legitimately spans the whole store.

Read the trail with `sqlite3`:

```sql
SELECT key, value FROM istota_kv
WHERE user_id = 'alice' AND namespace = '_memory_audit'
ORDER BY key;
```

**Migration.** Before this, all three lived as sidecar files next to USER.md (`USER.md.audit.jsonl`, `USER.md.last_seen.json`, `USER.md.lint_seen.json`) — in a folder the user reads by hand, and one bound read-write into their own sandbox. The nightly sleep cycle imports each into the store on its first pass and then removes it, one file at a time, and only where that file's import completed; a file with a line it could not parse is imported as far as it goes and kept. The import runs whether or not `curate_user_memory` is switched on, because the runtime CLI wrote the sidecars either way.

## Retention

`[sleep_cycle] memory_retention_days` is the unified knob. Retention runs once a day on its own scheduler gate, `memory-maintenance` (`scheduler.check_memory_maintenance`), whatever the night's extraction did, and behind neither `sleep_cycle.enabled` nor the brain breaker, since it makes no model call (ISSUE-1079). For each configured user, `sleep_cycle.maintain_user_memory` runs:

1. `cleanup_old_memory_files(config, user_id, retention_days)` — deletes dated files in `memories/` whose date prefix is older than the cutoff.
2. `cleanup_old_chunks(conn, user_id, retention_days)` — deletes `memory_chunks` rows where `source_type ∈ ("conversation", "memory_file", "channel_memory")` and `created_at` is older than the cutoff. Vec rows cascade row-by-row (the vec table has no trigger; the FTS5 trigger handles `memory_chunks_fts` automatically). Durable `user_memory` chunks are never pruned by age — they refresh on file edit and after curation re-indexes.

3. `cleanup_old_playbooks(...)` — prunes playbooks on `[playbooks] retention_days` (90), measuring age from last *use* rather than creation, so a procedure that keeps proving useful survives. It takes the open connection, so the playbook's `memory_chunks` rows go with it.
4. Knowledge-graph audit pruning — `knowledge_facts_audit` ages out on its own knob, independent of `memory_retention_days`.

`sleep_cycle.run_channel_memory_maintenance` does the room half on `[channel_sleep_cycle] memory_retention_days`, through `maintain_channel_memory` per room: the dated files under `Channels/<token>/memories/`, and the ephemeral chunks under `channel:<ref>` for every alias of the room. The same step re-indexes the room's `CHANNEL.md` (`_reindex_channel_durable`, ISSUE-1095), skipping an incognito room, so a hand edit in a quiet room reaches the index within a day and a deleted file's rows go. It visits every room `channel_retention_tokens` names: each folder under `Channels/` (a link is not followed) and each `channel:` namespace with indexed rows, so an idle room and a room with turns but no memory folder are both reached.

A subtle gotcha worth knowing: `cleanup_old_chunks()` formats its cutoff with `strftime('%Y-%m-%d %H:%M:%S')` so it matches SQLite's `datetime('now')` column default exactly. Python's `isoformat()` would emit a `T` separator that lex-compares greater than the SQLite space form for any same-date row, deleting up to 24 hours of rows on the cutoff day.

## Storage layout

Files written to the user's Nextcloud workspace:

```
/Users/{user_id}/{bot_dir}/config/USER.md           # durable, hand- or curation-edited
/Users/{user_id}/memories/YYYY-MM-DD.md              # dated memory files
/Users/{user_id}/{bot_dir}/playbooks/                 # distilled procedures (source_type="playbook")
/Users/{user_id}/{bot_dir}/config/skills/<name>.md   # per-skill overlays, user-written

/Channels/{conversation_token}/CHANNEL.md            # durable, hand-edited
/Channels/{conversation_token}/memories/YYYY-MM-DD.md

/Groups/{group_id}/GROUP.md                          # durable, written by the group's members
```

SQLite tables (`schema.sql`):

| Table | Role |
|---|---|
| `sleep_cycle_state` | Per-user `last_run_at`, `last_processed_task_id`, `last_processed_completed_at` |
| `channel_sleep_cycle_state` | Same, keyed on `conversation_token` |
| `memory_chunks` | Indexed text chunks; columns include `source_type`, `topic`, `entities`, `metadata_json`, `content_hash`, `created_at`, and `valid_from` / `valid_until` episode-window bounds (ISSUE-109) |
| `memory_chunks_fts` | FTS5 virtual table, trigger-synced from `memory_chunks` |
| `memory_chunks_vec` | sqlite-vec table, lazy-created via `ensure_vec_table()` |
| `knowledge_facts` | Temporal triples; `valid_from` / `valid_until` columns; unique-current index on `(user_id, subject, predicate, object) WHERE valid_until IS NULL` |
| `istota_kv` | Two reserved namespaces here: `_memory_audit` (one row per curation write event, keyed `<ts>-<NNN>`) and `_memory_curation` (`last_seen`, `lint_seen`). Both refused by the `kv` skill and by the deferred-op applier — see `sandbox/kv_namespaces.py` |

`source_type` values used in `memory_chunks`:

| Value | Source | Lifecycle |
|---|---|---|
| `conversation` | `index_conversation()` per task | Ephemeral — pruned by retention |
| `memory_file` | `index_file()` for dated `memories/YYYY-MM-DD.md` | Ephemeral — pruned by retention |
| `user_memory` | `index_file()` for USER.md (after curation or `reindex_all`) | Durable — never pruned by age |
| `channel_memory` | `index_file()` for dated channel memory files | Ephemeral — pruned by retention |
| `channel_memory_durable` | `index_file()` for CHANNEL.md itself | Durable — never pruned by age |
| `skill_overlay` | `reindex_skill_overlays()` for a per-skill overlay (`config/skills/<name>.md`), run by the scheduler's `skill-overlay-reindex` gate (every 6h) and by `reindex_all`; overlays have no CLI write path | Durable — never pruned by age. Only a file that actually binds is indexed, and a reindex reaps the rows of one that has gone |
| `playbook` | Sleep-cycle playbook distillation | Pruned by `playbooks.retention_days`, aged from last use |

## Knowledge graph integration

`memory/knowledge_graph.py` is consumed in three places:

1. **Sleep cycle.** Extracted facts are inserted via `add_fact()` with `source_type = "extracted"`. Predicate categories (all `frozenset`s in `knowledge_graph.py`):
   - **Single-valued** (`works_at`, `lives_in`, `has_role`, `has_status`) — a new value auto-supersedes the prior one (sets `valid_until` on it).
   - **Temporary** (`staying_in`, `visiting`) — short-lived; the extractor sets `valid_until` case-by-case.
   - **Auto-expiring** (`interested_in`, `completed`, `acquired`, `disposed_of`, `traveled_to`) — when the caller supplies no `valid_until`, a default `DEFAULT_EPHEMERAL_TTL_DAYS` (90) window is stamped so the event ages out of the always-current view (ISSUE-109 lever 1). `decided` is deliberately excluded — durable decisions persist.
   - Everything else is multi-valued and coexists.

   Word-level Jaccard similarity on the object string (threshold 0.6, `FUZZY_DEDUP_THRESHOLD`), compared only after a predicate-equality gate, catches near-duplicates. A permanent single-valued fact is compared exactly instead (lowercased, whitespace collapsed), so a value that adds or drops a word supersedes the old one.
2. **Executor read path.** `select_relevant_facts()` filters by relevance to the prompt and `format_facts_for_prompt()` renders them into the prompt's "Known facts" section.
3. **Curation prompt.** `_load_kg_facts_text()` includes current facts in the USER.md curation prompt so Sonnet doesn't duplicate structured knowledge as bullets in USER.md.

The graph stores temporal validity in dedicated columns rather than baking dates into the object string. `invalidate_fact()` sets `valid_until = today`; `delete_fact()` is a hard delete.

## Failure modes and degradation

- **`sqlite-vec` missing**: `enable_vec_extension()` returns False; search degrades to BM25-only. Indexing skips the vec write but still inserts `memory_chunks` and `memory_chunks_fts`.
- **`sqlite-vec` installed but failing to load** (a wrong-architecture library, or a Python whose `sqlite3` cannot load extensions): the same degradation, cached for the process and logged once at WARNING. `istota doctor`'s `memory.vector_search` check reports it with the load error. `enable_vec_extension()` turns extension loading on for the one load and off again.
- **`sentence-transformers` missing**: `_get_model()` returns None; same degradation as above.
- **Sleep cycle brain unavailable or timeout**: extraction is skipped for that user or channel and its state is not advanced, so a later poll tries the same window again. A `usage_limit` or `not_found` failure opens the availability breaker, which holds every further attempt off until its cooldown. (State does advance when the window has no data, or when the output is the no-new-memories sentinel or has no bullets.)
- **Curation JSON parse failure**: logged with the raw output truncated; nothing is written, no audit entry. The next night re-attempts.
- **Indexing exception**: caught and logged; never affects task completion.
- **Mount unavailable**: sleep cycle skips file writes (mount is required for memory file reads/writes).

## CLI surface

The `memory_search` skill exposes the index and the knowledge graph:

```
istota-skill memory_search search QUERY [--topic ...] [--entity ...] [--since YYYY-MM-DD] [--limit N] [--source-type T]
istota-skill memory_search index conversation TASK_ID
istota-skill memory_search index file PATH [--source-type T]
istota-skill memory_search reindex [--lookback-days N]
istota-skill memory_search stats
istota-skill memory_search facts [--subject ...] [--predicate ...] [--as-of YYYY-MM-DD]
istota-skill memory_search timeline ENTITY
istota-skill memory_search fact-history [--entity ...] [--since ...] [--limit N]
istota-skill memory_search add-fact SUBJECT PREDICATE OBJECT [--from YYYY-MM-DD]
istota-skill memory_search invalidate ID [--ended YYYY-MM-DD]
istota-skill memory_search delete-fact ID
```

`index file` is scoped: it will only read paths inside your own workspace and the task's scratch directory. Anything indexed can be read back out through `search`, so an unscoped read would have been a way to reach files a task is not meant to see.

Runtime memory *writes* go through a separate skill — `istota-skill memory append|add-heading|remove|replace|remove-heading|remove-subheading|show|headings` — which takes a file lock and writes an audit record. Never append to `USER.md` with shell redirection. `--channel TOKEN` retargets a write to that room's `CHANNEL.md`, `--group ID` to that group's `GROUP.md`, and `--room` (only from the user's private chat) to the user's own notes about a shared room. Per-skill overlays are not written here: they are user-authored files, read through `istota-skill skills overlay <name>` and inventoried by `istota-skill skills overlays`.

## Related pages

- [Memory](../reference/memory.md): what each kind is, what a task gets, and what is kept for how long.
- [Executor](executor.md) — full prompt-assembly order and result composition.
- [Scheduler](scheduler.md) — when sleep cycles fire and how they're driven from the main loop.
- [Database](database.md) — full schema overview.
