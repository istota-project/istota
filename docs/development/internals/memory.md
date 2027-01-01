# Memory

This page covers `src/istota/memory/` and how it is connected: what the executor reads, what the scheduler writes, and where it is stored. What each kind of memory is, what a task gets and how long it is kept are in [Memory](../../reference/memory.md).

```
src/istota/memory/
├── __init__.py
├── sleep_cycle.py        # Cron pipeline (user + channel extraction, curation, retention)
├── fact_ops.py           # The night's fact entries: read, checked and applied
├── fact_review.py        # The review of facts nobody has confirmed for a while
├── search.py             # Hybrid BM25 + vector index, retention sweep
├── compact.py            # Report and give back the database's empty space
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

`memory/__init__.py` re-exports the public names, but code in this repository imports from the submodule (`from istota.memory.search import ...`). `search()` is not re-exported, because it would hide the `search` submodule.

## Read path: executor

During prompt assembly (see [executor](executor.md)) it injects memory in this fixed order:

1. **User memory** (USER.md) — `read_user_memory_v2(config, user_id)` from `storage.py`. Auto-loaded into every interactive prompt, skipped for briefings.
2. **Knowledge graph facts**: `known_facts_block()` writes the section's body: rules, core facts, matched facts, facts that are no longer true. See [What a prompt loads](#what-a-prompt-loads). Skipped for briefings.
3. **Group memory** (GROUP.md) — `read_group_memory(config, group_id)` for each group the task resolves to, under a heading per group and fenced, since several members write it. Skipped for briefings and for a task with public web reach.
4. **Channel memory** (CHANNEL.md) — `read_channel_memory(config, conversation_token)` when a token is set.
5. **Dated memories**: `read_dated_memories()` reads the last `auto_load_dated_days` files from `memories/YYYY-MM-DD.md`. Skipped for briefings.
6. **Recalled memories**: `_recall_memories()` runs a hybrid search using the task's effective prompt (typed request plus any transcript and OCR text) as the query, keyed on the user's namespace plus `channel:{token}` and the room's older tokens when applicable. In a room whose notes may have several authors, `CHANNEL.md`'s own chunks are not recalled (the file is already in the prompt) and dated channel notes are fenced. Off by default (`auto_recall = false`). Two things shape the results: **recency decay** down-weights each hit by age with a half-life of `recency_half_life_days` (default 180; 0 disables) so that old clusters do not outrank what is current, counted from the day the text is from, and **episode windows** suppress any chunk whose `valid_until` has passed so memories with an end date disappear on time. A passage is printed with that day, as `- [memory_file, 2026-01-05] ...`. `search.passage_day` gives it, and gives none for a type that is indexed whole every time (`user_memory`, `channel_memory_durable`), whose rows only say when the last index ran.
7. **Learned playbooks**: `_recall_playbooks()` queries only `source_type="playbook"` chunks and emits a `## Learned Playbooks` section. Gated on `playbooks.enabled` (off by default) and skipped for automated / `skip_memory` tasks.

A shared room leaves the sender's ambient memory out: in a room more than one human reads, and in a room its group owns or runs at any headcount, USER.md, knowledge facts, dated memories, recall and playbooks are not loaded, though the `memory` skill still answers when asked. A task whose `memory` scope is withheld skips the same set. A guest's turn loses USER.md as well; a correspondent's turn (mail somebody else wrote) and a weak-surface turn (a text message) keep USER.md and the per-skill overlays, since they are fixed text the user wrote, and lose the rest (`Reach.standing_memory_loads` in `rooms/scopes.py`). See [Rooms](rooms.md).

Per-skill overlays are not in this list. They are user-written durable text like USER.md, but they ride inside the skills reference rather than in a memory section: `load_skills` appends `config/skills/<skill-name>.md` to that skill's body, so an overlay reaches the prompt only when its skill is selected. They are indexed as `skill_overlay` for explicit search and, like `user_memory`, are left out of `_recall_memories`' source list, since a task that needs one already has the whole of it.

If the resulting memory section exceeds `max_memory_chars`, `_apply_memory_cap()` truncates in this order: recalled → knowledge facts → dated → playbooks. Playbooks go last, because a procedure is worth more than a recalled snippet. User, group and channel memory count toward the cap but are always preserved.

The read path calls no model. A recall may load the local embedding model.

## Write paths

### Per-task indexing (scheduler)

After every successful task, the scheduler indexes the conversation into `memory_chunks`:

```
process_one_task → execute_task → success
                ↓
                index_conversation(conn, user_id, task_id, prompt, result,
                                   room_namespace="channel:{token}")
```

The turn is one row that two namespaces read, and it is embedded once. Who reads it depends on whose turn it is:

| Turn | `user_id` | `room_namespace` |
|---|---|---|
| The user's own, in a room | the user | `channel:{token}` |
| The user's own, without a room | the user | NULL |
| A job's answer that a shared room was not shown | the user | NULL |
| A correspondent's mail, on a thread room | `channel:{token}` | NULL |

The indexed answer also holds each answer the turn asked for approval in, with a note of how the question closed (`search.turn_answer`). A question asked in private is left out. A turn whose question was declined, expired or passed over never completes, so the `closed-question-index` gate indexes it within a minute or so.

A room that was deleted before the write leaves nothing to index. `reindex_all` and `memory_search index conversation` write for the user alone.

Filters that apply before indexing:

- `[memory_search] enabled` and `auto_index_conversations` must both be true.
- Silent scheduled jobs (`task.heartbeat_silent = True`) are skipped, since their output has no value for recall.
- Incognito tasks, skill and command tasks (a program's output, not a model's answer), results with no final answer, and source types that deliver nowhere (an assignment wake) are skipped.
- The user's own namespace reads only the user's own turns (`rooms.scopes.turn_author`). A guest's or a correspondent's turn never reaches it; the `channel:{token}` namespace reads every turn except a guest's.
- A scheduled job answering connected-account mail in its correspondent posture (`rooms.scopes.in_job_mail_posture`) is indexed for neither, because a stranger's mail steered its answer. `reindex_all` and both sleep cycles leave it out too.

`index_conversation()` chunks the text, content-hash dedupes, inserts into `memory_chunks` (FTS5 syncs via trigger), and embeds + writes `memory_chunks_vec` rows when `sqlite-vec` and the embedding model are both available. Indexing failures are caught and logged but never affect task completion.

#### Who reads a row

A namespace reads a row when it is the row's `user_id` or its `room_namespace`. `search._reads_sql` is the one statement of that rule, and every query for a namespace's rows goes through it. A query on `user_id` alone misses what a room shares with its members. `db._indexed_for_room` states the rule for itself.

A namespace reads each text once. The two unique indexes, on `(user_id, content_hash)` and on `(room_namespace, content_hash)`, cannot see each other's column, so `_insert_unread` checks and inserts in one statement. When the user already has the text from an earlier turn and the room does not, or the other way round, the new row belongs to the one that lacks it. An existing row is not joined to a room: it names one source, and that turn did not run there.

A row is let go in one of two ways. `release_chunk_ids(conn, namespace, chunk_ids)` ends one reader's half: the other reader keeps the row with its id, source and vector, and a row without another reader is deleted. Retention, user removal, a re-indexed file and `forget_unposted_jobs` use it. `delete_chunk_ids` deletes the row for everybody, vector included, and is for a deleted message or room and for `purge_program_output`, which matches a source in every namespace. Both leave the commit to the caller.

The embedding model is `all-MiniLM-L6-v2`, run by `onnxruntime` in the calling process. `lib/local_models.py` pins its repository, commit and SHA-256, and downloads it (90 MB) into the Hugging Face cache on first use. It reads the first 256 tokens of a text and returns 384 values.

### Nightly extraction (sleep cycle)

The `sleep-cycles` gate of the [scheduler](scheduler.md#main-loop) polls `check_sleep_cycles()` and `check_channel_sleep_cycles()` on a thread of its own, since extraction can take minutes. Each evaluates a cron expression per user or per room, and calls into `memory/sleep_cycle.py` when one is due.

`process_user_sleep_cycle()`:

1. Reads `sleep_cycle_state`: the last task this user's cycle read, as `(last_processed_completed_at, last_processed_task_id)`.
2. `gather_day_data()` takes the completed tasks after that watermark by `(completed_at, id)`, within `lookback_hours` on a first run and twice that afterwards, and drops any task in front of more than one human (`is_group_chat`; the channel sleep cycle is that room's one writer), any mail somebody else wrote, and any task of a job in its correspondent posture (`scopes.in_job_mail_posture`), which the channel sleep cycle drops as well. It partitions the rest into INTERACTIVE (turns the user wrote: `talk`, `email`, `web`, `sms`, `whatsapp`, `repl`, `cli`, `istota_file`) and AUTOMATED (every other source type, such as `scheduled`, `briefing`, `subtask`, `assignment`) sections. Interactive tasks get 80% of a 50,000-char budget, and each section is cut to its own budget, so jobs only shorten jobs. `_fair_share()` finds the length at which every task fits: a short one leaves its room to the longer ones, which are cut to that length (40% head + 60% tail). The header and the tool list count in it, the tool list for a quarter at most when the words need the room. Only a day with more tasks than fit at `_MIN_TASK_BUDGET` loses whole tasks, from the middle of its section.
3. `build_memory_extraction_prompt()` includes the day data, the current USER.md (so that known facts are skipped), the user's current facts with their ids, and a list of suggested predicates with usage hints.
4. Runs a privileged text-only model call through the **configured brain** (`make_brain(config.brain).execute(BrainRequest(...))`), with no tools, no sandbox and no task. A `native` deployment extracts with its own provider. Per-feature model overrides come from `[sleep_cycle]` (`extraction_model`, `curation_model`). The call's tokens are recorded in `task_usage` with `origin = "sleep_cycle"` and no task id.
5. `_parse_structured_extraction()` splits the answer into `MEMORIES:` (bullets), `FACTS:` (JSON list of changes to the stored facts), `TOPICS:` (JSON map), and `PLAYBOOKS:` (distilled procedures). No section depends on another. A missing or malformed one is empty, and without a `MEMORIES:` marker the text in front of the first marker is the memories. Memories that are the no-new-memories sentinel or have no bullets count as none.
6. Writes the bullets, if there are any, to `memories/YYYY-MM-DD.md`, appending when the day's file already exists. The date is the lookback window's day in the user's timezone, not the clock's, because the run is at 02:00.
7. Reads the entries with `fact_ops.parse_fact_ops()` and applies them with `apply_fact_ops()`: each adds a fact, or ends, replaces or confirms a stored one. See [The night's fact entries](#the-nights-fact-entries). This also runs on a night without a dated file. The step records each episodic fact's close date against the task it came from.
8. Indexes the dated file, if one was written, via `index_file(..., source_type="memory_file")` with a topic and an episode window per chunk: each bullet's `ref:N` marker maps to a topic from the TOPICS map and to its fact's `valid_until`, and a chunk takes those of its first ref. A chunk with no ref has a NULL topic and no window.
9. Writes and indexes the learned playbooks (Part B), with or without a dated file, under `source_type="playbook"`.
10. Advances the watermark to the last task the gather returned, not to whatever completed by now: a task that finishes during the brain call, or a lower id that finishes after a higher one, is read next time. A refused dated file or a failed brain call stamps `last_run_at` and leaves the watermark. After a refused file the same tasks can be read again, and the facts stored from them are confirmed.
11. If `curate_user_memory` is on, calls `curate_user_memory()` when a dated file was written or a fact was added, replaced or ended. A night that only confirmed facts makes no call. `changed_fact_lines()` turns the facts in `FactOpsReport.changes` into the lines the curator gets.

Retention is not part of this function; see [Retention](#retention).

After it, `check_sleep_cycles()` calls `fact_review.review_user_facts()` when `review_facts` is on, also when the night had nothing to read. See [The review of old facts](#the-review-of-old-facts).

The whole pass is skipped when the primary brain is degraded. It calls the brain directly and consults the shared availability breaker (`brain/_fallback.primary_brain_unavailable`), so while the brain is out of quota or missing, nothing runs.

`process_channel_sleep_cycle()` is the same shape, keyed on `conversation_token`, runs in UTC, attributes each task by `user_id`, focuses on shared context, gives every task an equal share of the 50,000 characters (`_fair_share()` is the user pass's alone), and indexes under namespace `channel:{token}` with `source_type = "channel_memory"`.

### USER.md curation

When `curate_user_memory = true`, the user sleep cycle ends with op-based curation rather than a full file rewrite:

```
curate_user_memory(config, user_id, conn, changed_facts)
  ├── read_user_memory_v2()              # current USER.md
  ├── read_dated_memories(max_days=3)    # last 3 days, capped at 8000 chars
  ├── parse_sectioned_doc()              # SectionedDoc
  ├── _load_kg_facts()                   # current knowledge graph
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

`apply_ops()` validates each operation on its own and never raises. Bad ones are collected in `rejected`, and good ones still apply. `remove` and `replace` reach bullets anywhere in a section, also inside its `###` subsections.

The skip-write decision is outcome-based, not text-based: if every applied op was a no-op (`noop_dup` or `noop_no_match`), the file is left alone. Comparing serialized output against the file's current text would rewrite the file for harmless differences that parsing smooths out, such as CRLF or trailing spaces.

The curation prompt offers five operations, as `{"ops": [...]}`:

- `{"op": "append", "heading": "...", "line": "..."}` adds a bullet at the end of the section's top region, or under one of its `### ` subsections with `"subheading": "..."`.
- `{"op": "add_heading", "heading": "...", "lines": [...]}` makes a new section.
- `{"op": "remove", "heading": "...", "match": "..."}` removes the one bullet in the section whose text contains `match`, in any case.
- `{"op": "replace", "heading": "...", "match": "...", "line": "..."}` rewrites that bullet in place.
- `{"op": "remove_heading", "heading": "..."}` drops a whole `## ` section.

The prompt has the current sections, the last 3 days of dated memories (at most 8000 characters) and the current facts, so that the model does not repeat a fact in `USER.md`.

It also has a line for each fact that the night added, replaced or ended, such as `Ended: alice lives_in lisbon, ended 2026-12-01, now: lives_in warsaw`. The lines say how the facts stand after all of the night's entries, without ids and confirmation days, and the builder puts each on one line, because a fact's text can come from somebody else. The rules say to rewrite or remove a bullet that such a fact contradicts, and the same for a current fact confirmed since the day before. An older fact does not count, since the user may have edited `USER.md` after it. What the answer can do is bounded by `apply_ops()`: a changed fact opens no pinned section and adds no operation.

#### Op rules and rejection reasons

The applier validates strictly:

- **Heading match** is case-sensitive exact against the parsed structure (the prompt asks the model to copy headings verbatim).
- **Bullet** means a line starting with `-`, `*`, or `1.` (and similar). Paragraphs and `### subheadings` are not bullets and are never touched.
- **`append` dedup**: identical bullet text in the target region (case-insensitive, after stripping the bullet marker) produces `noop_dup`. When the new bullet would land directly after a paragraph, a blank line is inserted so that the two do not run together.
- **`append` heading-shape rejection**: bullets whose body starts with a heading-shaped token (`# `, `## `, …, `###### `) are rejected with `line_starts_with_hash`. Plain `#` followed by non-space (hashtags, footnote markers, "issue #42") is allowed.
- **`add_heading`**: rejects existing names, empty lines arrays, and headings that begin with `#`.
- **`remove` and `replace`**: zero matches → `noop_no_match` (quiet); multiple matches → `multiple_matches` rejection (the model must be more specific). A `replace` whose new text already exists as a bullet in the section is `noop_dup`.
- **`append` with a subheading** that does not exist in the section is rejected with `subheading_missing`.

Reject reasons recorded in the audit log: `unknown_op`, `missing_field`, `heading_missing`, `heading_exists`, `empty_line`, `empty_lines`, `empty_heading`, `empty_match`, `line_starts_with_hash`, `heading_starts_with_hash`, `multiple_matches`, `subheading_missing`, `pinned_section`, `pinned_heading`, `heading_contains_newline`, `line_contains_newline`.

Outcomes recorded for applied entries: `applied`, `noop_dup`, `noop_no_match`.

#### Audit log

The trail lives in the framework KV store (`istota_kv`), in the reserved `_memory_audit` namespace, one row per write event, keyed by the event's UTC timestamp plus a per-second counter (`2026-04-28T09:00:00Z-000`). Timestamps sort lexically, so listing the namespace reads the log oldest-first. Each value is a JSON object:

```json
{"ts": "2026-04-28T09:00:00Z", "user_id": "alice", "applied": [...], "rejected": [...]}
```

The entry is written when at least one op was rejected even if no ops applied (so silently-bad runs are reviewable). Truly empty runs (no ops at all) leave no audit trace. Rows are never pruned.

Two more values sit in the reserved `_memory_curation` namespace: `last_seen` (USER.md's size and sha256 as of the last write that went through the ops engine, which is what bypass detection compares against) and `lint_seen` (the Phase-A lint dedup set).

The `kv` skill cannot reach these namespaces. Every namespace that begins with `_` is refused by the skill CLI, refused again by the handler of the deferred file that a sandboxed `kv set` writes, and left out of `istota-skill kv namespaces`.

Read the trail with `sqlite3`:

```sql
SELECT key, value FROM istota_kv
WHERE user_id = 'alice' AND namespace = '_memory_audit'
ORDER BY key;
```

An install that still has the older sidecar files next to `USER.md` (`USER.md.audit.jsonl`, `USER.md.last_seen.json`, `USER.md.lint_seen.json`) gets them imported on the next sleep cycle, whether or not curation is on. Each file is removed once all of it was imported, and kept if a line could not be parsed.

## Retention

`[sleep_cycle] memory_retention_days` sets it. Retention runs once a day on its own scheduler gate, `memory-maintenance` (`scheduler.check_memory_maintenance`), whatever the night's extraction did, and behind neither `sleep_cycle.enabled` nor the brain breaker, since it makes no model call. For each configured user, `sleep_cycle.maintain_user_memory` runs:

1. `cleanup_old_memory_files(config, user_id, retention_days)` — deletes dated files in `memories/` whose date prefix is older than the cutoff.
2. `cleanup_old_chunks(conn, user_id, retention_days)` — takes the rows this namespace reads out of its index (`release_chunk_ids`) where `source_type ∈ ("conversation", "memory_file", "channel_memory")` and `created_at` is older than the cutoff. Rows of dated files get until the day before it, because `cleanup_old_memory_files` counts in the user's time zone, which can be a day behind UTC, and a row that went before its file would be indexed again the next day. Vec rows cascade row-by-row (the vec table has no trigger; the FTS5 trigger handles `memory_chunks_fts` automatically). Durable `user_memory` chunks are never pruned by age.
3. `cleanup_old_playbooks(...)` — prunes playbooks on `[playbooks] retention_days` (90), measuring age from last *use* rather than creation, so a procedure that keeps proving useful survives. It takes the open connection, so the playbook's `memory_chunks` rows go with it.
4. Knowledge-graph audit pruning — `knowledge_facts_audit` ages out on its own knob, independent of `memory_retention_days`.

`sleep_cycle.run_channel_memory_maintenance` does the room half on `[channel_sleep_cycle] memory_retention_days`, through `maintain_channel_memory` per room: the dated files under `Channels/<token>/memories/`, and the ephemeral chunks under `channel:<ref>` for every alias of the room. The same step re-indexes the room's `CHANNEL.md` (`_reindex_channel_durable`), skipping an incognito room, so a hand edit in a quiet room reaches the index within a day and a deleted file's rows go. It visits every room `channel_retention_tokens` names: each folder under `Channels/` (a link is not followed) and each `channel:` namespace with indexed rows, so an idle room and a room with turns but no memory folder are both reached.

The same pass brings the index in line with the files. A dated file that is gone, a user's or a room's, loses its rows, and an edited one is indexed again. A row dated more than two days after its file gets the file's date, whatever the memory-search settings. Every file step is skipped when the workspace mount is not there (`_memory_files_are_there`), so an unmounted workspace does not read as deleted files. Before the rooms, `forget_deleted_rooms` drops what deleted rooms left in the index, the members' copies included. A copy whose room row retention has already pruned cannot be recognised, and stays until the retention of the member it belongs to, which by default is unlimited.

The last step of the pass is `search.fold_room_copies`, whatever the memory-search settings say. It makes one row of a turn that is stored as two, one for its user and one for its room. Releases up to 0.59.0 wrote every room turn that way, and `reindex_all` can add a second row beside the room's. The user's row stays, takes the vector if only the room's row had one, and gets the room as its second reader, so no namespace gains or loses a turn. It works in batches of 200 with a pause between them, and each batch commits on its own.

A pair stays two rows, which every reader handles, when:

- the topic, the entities, the episode window or the metadata differ
- they were written more than an hour apart, since each reader's retention counts from its own row
- the room already reads the text through another row

It does nothing when the vector table exists and `sqlite-vec` does not load.

### The date of a row

`memory_chunks.created_at` is when the text is from, not when it was indexed. Retention, recency decay, `search --since`, the fold and every printed date read it.

- A turn has the time its task finished. The auto-index runs then and takes the column default. `reindex_all`, `memory_search index conversation` and `index_closed_questions` pass the task's `completed_at`.
- A dated file has the day in its name, at `00:00:00`. `--since` therefore compares those rows by day.
- Everything else has the time it was indexed.

`cleanup_old_chunks()` formats its cutoff with `strftime('%Y-%m-%d %H:%M:%S')` so it matches SQLite's `datetime('now')` column default exactly. Python's `isoformat()` writes a `T` between date and time, which sorts after SQLite's space, and would delete up to a day of rows too many.

## Storage layout

Files in the workspace:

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
| `sleep_cycle_state` | Per-user `last_run_at`, `last_processed_task_id`, `last_processed_completed_at`, `facts_reviewed_at` |
| `channel_sleep_cycle_state` | Same, keyed on `conversation_token` |
| `memory_chunks` | Indexed text chunks; columns include `source_type`, `topic`, `entities`, `metadata_json`, `content_hash`, [`created_at`](#the-date-of-a-row), `valid_from` / `valid_until` episode-window bounds, and `room_namespace`, the room that [reads the row too](#who-reads-a-row) |
| `memory_chunks_fts` | FTS5 virtual table, trigger-synced from `memory_chunks` |
| `memory_chunks_vec` | sqlite-vec table, lazy-created via `ensure_vec_table()` |
| `knowledge_facts` | Temporal triples; `valid_from` / `valid_until` columns; `last_confirmed_at`, `superseded_by` (no foreign key) and `reviewed_at`, all NULL on rows from before them; unique-current index on `(user_id, subject, predicate, object) WHERE valid_until IS NULL` |
| `istota_kv` | Two reserved namespaces here: `_memory_audit` (one row per curation write event, keyed `<ts>-<NNN>`) and `_memory_curation` (`last_seen`, `lint_seen`). Both are refused by the `kv` skill (`sandbox/kv_namespaces.py`) |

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

### Compacting the file

`memory/compact.py` is behind `istota memory compact`. `report()` reads sizes and writes nothing. `apply()` runs `python -m istota.memory.compact DB` as a child, because SQLite reads `SQLITE_TMPDIR` once, when it starts, and a container's `/tmp` is memory: the temporary copies have to go beside the database, into `.compact-tmp`. A lock on the database's directory keeps a second run out.

The child copies the vectors whose row exists into a new table of the same definition (`search.VEC_TABLE_DDL`) and compares every one before it commits. It skips this below 1,024 empty slots, the size of one of sqlite-vec's blocks. Then it runs `optimize` and `integrity-check` on the text index, `VACUUM`, and a checkpoint that truncates the WAL. Each step leaves a database that can be used.

## Knowledge graph integration

`memory/knowledge_graph.py` is consumed in three places:

1. **Sleep cycle.** Extracted facts are stored via `write_fact()` with `source_type = "extracted"`. Predicate categories (all `frozenset`s in `knowledge_graph.py`):
   - **Single-valued** (`works_at`, `lives_in`, `has_role`) — a new value supersedes the prior one (sets `valid_until` and `superseded_by` on it). A value that starts before a stored later one gets its end there.
   - **Temporary** (`staying_in`, `visiting`) — short-lived; the extractor sets `valid_until` case-by-case.
   - **Auto-expiring** (`interested_in`, `completed`, `acquired`, `disposed_of`, `traveled_to`) — when the caller supplies no `valid_until`, a default `DEFAULT_EPHEMERAL_TTL_DAYS` (90) window is stamped, and stating the fact again moves it later. `decided` is left out on purpose, since decisions last.
   - Everything else is multi-valued and coexists.

   See [Writing a fact](#writing-a-fact) for the rules.
2. **Executor read path.** `known_facts_block()` fills the prompt's "Known facts" section. See [What a prompt loads](#what-a-prompt-loads).
3. **Curation prompt.** `_load_kg_facts_text()` includes current facts in the USER.md curation prompt so that the model does not repeat them in `USER.md`.

The graph stores temporal validity in dedicated columns and not in the object string. `invalidate_fact()` sets `valid_until`, today by default, and takes the replacing fact's id and a reason for the audit row; `delete_fact()` is a hard delete.

### What a prompt loads

`select_relevant_facts()` returns two tiers:

- **Core**: the user's own facts under `CORE_PREDICATES` that `review_due()` does not name. Never cut.
- **Matched**: every other fact that shares a word with the request. They get `max(max_knowledge_facts - core, max_knowledge_facts // 2)` places.

`_match_tokens()` takes the words of the request, and of a fact's subject and object. Case and accents are folded, and a word needs three characters or a digit. `_FUNCTION_WORDS`, numbers of one or two digits, and years do not count, nor does the user's own id as the subject. A fact's score is the sum over the shared words of `log(1 + facts / facts with that word)`, so a common word of another language weighs little without a list for it. A tie goes to the more recently confirmed fact.

`format_facts_for_prompt()` prints one line per fact, with its id, dates and confirmation day. The prompt, the nightly pass, the curation prompt and `!memory facts` all use it. Each field is put on one line first, since a fact's text can come from somebody else's mail and rows from older releases may hold line breaks.

`ended_facts()` returns what somebody ended or replaced since a day. It leaves out facts that ran out by themselves, statements that are current again, and rows with a `supersede` audit row but no `superseded_by`, unless the predicate is single-valued: those are `has_status` notes ended by an unrelated note under a release that kept one per subject. The block lists up to `MAX_ENDED_FACTS` (5) from the last `ENDED_FACT_DAYS` (180): those that match the request, then those whose object a recalled passage mentions. `now:` follows `superseded_by` to the fact that holds today, and is left out when there is none.

The block's order matters to `_apply_memory_cap()`, which cuts from the end.

A fact is current under `CURRENT_FACT_SQL`: no end, or an end after the day. A fact whose start is ahead is current, and its line says `from`. One replaced before it began holds on no day and is not current.

### Writing a fact

`write_fact()` returns a `FactWrite`: the outcome (`inserted`, `confirmed` or `refused`), the id of the row, the current near matches, and the ids of the facts it ended. `add_fact()` is a wrapper that returns the new id or None. The caller commits.

| Case | What happens |
|---|---|
| The same subject, predicate and object, still current | The row is confirmed: `last_confirmed_at` is now, unless the caller passes `refresh=False`. The default end of an auto-expiring fact moves later. Another end is changed only by `replaces`. A row that a nightly pass wrote takes the `source_type` of a caller that is not one, with a `restated` audit row |
| A near match: one object's words inside the other's, or a word-level Jaccard score of `SIMILAR_OBJECT_THRESHOLD` (0.6), for the same predicate | Both are kept. The write reports the match and adds a `similar_kept` audit row. `similar_facts()` asks before a write |
| `replaces=[ids]` | Those facts end where the new one starts, or today, and point to it in `superseded_by`. If one is not a current fact of the user (`replaces_not_current`), or would end before it starts (`replaces_not_started`), nothing is written |
| An end that has passed | The fact is history. An identical ended row, or a current one that covers the period, is a match. It ends nothing |
| A date that cannot be read | It is dropped and named in `dropped_dates` in the audit row |
| An end before the start | Refused, `ends_before_start` |

At run time, `memory_search add-fact` asks first, because its write is applied after the bot has answered. It runs on the host with the database to read, and queues nothing in these cases:

| Case | Answer |
|---|---|
| A near match, without `--replaces` or `--keep-both` | `similar_fact`, with the matches, their ids and the day each was last confirmed |
| The same fact with another `--from` or `--until` | `similar_fact`. The write would confirm the row and lose the dates, and `--keep-both` cannot store the fact twice. `--replaces` with its id changes the dates |
| A home, employer or role that begins before the stored one, without `--keep-both` | `similar_fact`, from `later_values()`. The write would store it as the value from before, already over. `--replaces` corrects the stored one |
| `--replaces` with a fact that `write_fact()` would refuse | The text of `replacement_refusal()`, which is that of `invalidation_refusal()` |
| An end before the start | An error |

The same fact again answers `already_stored` with its id, and is queued so that it is confirmed. With no `ISTOTA_DB_PATH`, everything is queued unchecked.

`_process_deferred_kg_ops` calls `write_fact()` for each queued fact. If a fact in `replaces` can no longer be replaced by then, the new one is stored without ending anything, and a WARNING names the task and the reason. Dates that are lost because the same fact was stored in between are logged too. No line has the text of a fact.

### The night's fact entries

`memory/fact_ops.py` reads the FACTS section and applies it. `parse_fact_ops(raw)` returns `(ops, rejects)` and never raises. It finds the JSON list bare, in a code fence or among prose. Each entry is read on its own, so a bad one costs no other.

| Reject reason | The entry |
|---|---|
| `not_an_object` | Is not a JSON object |
| `unknown_op` | Has an `op` other than `add`, `end` and `confirm`. One without `op` is an `add` |
| `missing_field` | Has no subject, predicate or object, or an empty one. For `end` and `confirm`: has no `id` |
| `not_text` | Has a subject, predicate or object that is not a string |
| `object_too_long` | Has an object over `MAX_FACT_OBJECT_CHARS` (100) |
| `unreadable` | There is none: the section holds no list |

A date of any type is passed to `write_fact()`, which drops one it cannot read. A `source_ref` that is not a task id is left out. Ids in `id` and `replaces` are passed on as they are, because a bad one in `replaces` must not cost the new fact.

| Entry | Effect |
|---|---|
| `add` | `write_fact()`: inserts the fact or confirms the one it repeats |
| `add` with `replaces` | The same, and the named facts end and point to it |
| `end` with `id`, and `ended` and `reason` if given | `invalidate_fact()`. The reason goes into the audit row |
| `confirm` with `id` | `confirm_fact()`: `last_confirmed_at` is now, and the default end of an auto-expiring fact moves later |

The model that writes these entries has read text from other people: mails, web pages, the output of jobs. So `apply_fact_ops(conn, user_id, ops, shown_ids=, tasks=)` decides what may end, whatever the prompt says. `shown_ids` are the facts the prompt carried. `tasks` are the tasks whose text it carried, which leaves out shared rooms, other people's turns and what a long day had cut.

| Guard | Reject reason |
|---|---|
| An id is a JSON integer among `shown_ids`. `true`, `"44"` and `44.0` are not | `unknown_id` |
| `end`, `replaces` and `confirm` have a `source_ref` among `tasks` | `no_evidence` |
| A fact whose `source_type` is not `extracted`, such as one the user stated in a conversation, ends only on a task the user wrote (`PERSON_SOURCE_TYPES`). A new value of a single-valued predicate is held to this too | `needs_user_turn` |
| Only a task the user wrote confirms a fact. An `add` that repeats a fact from another task changes nothing | `needs_user_turn`, for `confirm` |
| At most `MAX_FACT_ENDS_PER_NIGHT` (20) facts end, by `end`, by `replaces` and by single-valued predicates together | `over_cap` |

The last two rules about ends are checked on what the write did end, inside its savepoint, and a refusal rolls it back. The refusals of the graph itself are rejects as well: `not_ended` with the text of `invalidation_refusal()`, `unreadable_date` for an `ended` that is no date, `not_current` for a `confirm`, and the reasons of `write_fact()`.

If any fact in `replaces` is refused, none of them ends and the `add` is stored without it. If storing it alone would end a fact it may not, through a single-valued predicate, the `add` is rejected.

The guards check where a change came from, not whether it is right. A task the user wrote can quote a stranger's text too, and a job's output can end an extracted fact. The cap and the audit are what limits that.

The returned `FactOpsReport` has each op in `applied`, `rejected` or `failed`, what was left out of stored adds in `stored_alone` (a refused `replaces`, or `other_dates` for a repeated fact whose new dates are not stored), and in `changes` one `FactChange` per fact added, replaced or ended, with the new fact and the ended ones as they stand after the op.

An op that raises is rolled back alone and logged at WARNING. Every reject is an audit row, op `rejected`, with the entry and the reason and no `fact_id`. One line counts the rejects by reason, at INFO, or at WARNING from three on. An unreadable section is a WARNING with its length. No line has the text of a fact.

`review_due(fact, today)` says whether a fact has gone unconfirmed for longer than `REVIEW_AFTER_DAYS` allows for its predicate, 180 days for one that is not listed. A fact with no `last_confirmed_at` counts from `created_at`. Predicates in `CORE_PREDICATES` without an entry are never due. The function changes nothing.

### The review of old facts

`memory/fact_review.py` asks a model which of the due facts are over. Planning and applying are two calls, because the model call takes up to minutes and a task may change a fact meanwhile.

`plan_review(config, conn, user_id, limit=60, facts=None)` takes the due facts not reviewed in the last 30 days, the least recently confirmed first. The prompt has each with up to two passages from after its confirmation, and up to 300 of the user's other current facts, those about the same subjects first. The passages come from `search()` over the user's own namespace, `memory_file` and `conversation` only, cut to 200 characters around the match and put on one line. The call goes through `_run_sleep_cycle_brain()` with `extraction_model`. The answer is a list of `{"op": "end", "id", "reason", "superseded_by"?}`, and a fact that is not in it stays. `ReviewPlan.answered` is false when the call failed or its answer holds no list.

`apply_review(conn, user_id, plan)` ends facts through `invalidate_fact()` and sets `reviewed_at` on the whole batch, in one savepoint. What it refuses is an audit row, op `rejected`:

| The proposal | Outcome |
|---|---|
| Names an id that is not in the batch, or names one twice | `unknown_id`, `repeated_id` |
| Has a `superseded_by` that the prompt did not show, or that is the fact itself | `unknown_replacement` |
| Is not an object, or has another `op` | `not_an_object`, `unknown_op` |
| Is for a fact that is not `extracted`, or has a predicate in `CORE_PREDICATES` | `to_check`, returned in `ReviewReport.to_check` |
| Has a replacement that is not current any more | `replacement_not_current` |
| Is for a fact that replaces another one in the same review | `replaces_another` |
| Names no replacement, and its fact resembles one that this review ended without one | `resembles_an_ended` |
| Comes after `MAX_ENDS_PER_REVIEW` (30) ends | `over_cap` |
| Is for a fact whose row changed since the prompt | Skipped, without an audit row |

`review_user_facts()` is the nightly caller: it decides whether it is time from `sleep_cycle_state.facts_reviewed_at` and the number of waiting facts, plans, applies, stamps, commits, and posts one line to the log channel. A plan without an answer stamps nothing, so the next night asks again.

`istota memory review-facts` uses the same `plan_review()`, in batches over every due fact, and writes the proposals to a file. `apply_entries()` ends what a person left in it. It has no cap and may end any fact, and compares the id, the text, the confirmation day and the replacement with what is stored.

## Failure modes and degradation

- **`sqlite-vec` missing**: `enable_vec_extension()` returns False; search degrades to BM25-only. Indexing skips the vec write but still inserts `memory_chunks` and `memory_chunks_fts`.
- **`sqlite-vec` installed but failing to load** (a wrong-architecture library, or a Python whose `sqlite3` cannot load extensions): the same degradation, cached for the process and logged once at WARNING. `istota doctor`'s `memory.vector_search` check reports it with the load error. `enable_vec_extension()` turns extension loading on for the one load and off again, and loads once per connection: a second load fails while a statement is open, and FTS5 holds one open until its writes commit.
- **Embedding model unavailable**: `_get_model()` returns None and search is BM25-only, as above. Either a package of the `memory-search` extra is missing, or the model file is not in the local cache and Hugging Face cannot be reached. The next call tries again, except that a process whose download failed waits five minutes before it asks Hugging Face again. A local copy is used as soon as it is there.
- **Sleep cycle brain unavailable or timeout**: extraction is skipped for that user or channel and its state is not advanced, so a later poll tries the same window again. A `usage_limit` or `not_found` failure opens the availability breaker, which holds every further attempt off until its cooldown. (State does advance when the window has no data, or when the output holds nothing to store.)
- **Curation JSON parse failure**: logged with the length of the output; nothing is written, no audit entry. The next night re-attempts.
- **Indexing exception**: caught and logged; never affects task completion.
- **Mount unavailable**: sleep cycle skips file writes (mount is required for memory file reads/writes). Facts are stored in the database all the same.

## CLI surface

`skills/memory_search/` exposes the index and the graph: `search`, `index`, `reindex`, `stats`, `facts`, `timeline`, `fact-history`, `add-fact`, `invalidate` and `delete-fact`. `skill.md` beside it documents them. `index file` reads only paths in the user's workspace and the task's scratch directory, because whatever is indexed can be read back through `search`.

`skills/memory/` writes the files at run time, under the same per-file lock and with an audit record. It writes `USER.md`, and with `--channel`, `--group` or `--room` a room's `CHANNEL.md`, a group's `GROUP.md` or the user's own notes about a shared room. Nothing may append to these files past it. Overlays have no write path: they are the user's own files, read through `istota-skill skills overlay <name>`.
