# Memory

Istota's memory subsystem is a layered system covering durable per-user notes, per-channel notes, dated extractions, full-text + vector recall, and a structured knowledge graph. All layers cooperate inside a single SQLite database plus a few markdown files in the user's workspace. Personal memory is excluded from briefing prompts to prevent private context from leaking into newsletter-style output.

## Where it lives

```
src/istota/memory/
├── __init__.py             # Public re-exports
├── sleep_cycle.py          # Nightly orchestration (user + channel)
├── search.py               # Hybrid BM25 + vector search, indexing, retention
├── knowledge_graph.py      # Temporal entity-relationship triples
└── curation/               # Op-based USER.md curation
    ├── types.py              # SectionedDoc / Section dataclasses
    ├── parser.py             # Markdown ⇄ SectionedDoc round-trip
    ├── ops.py                # apply_ops() with validation
    ├── prompt.py             # Prompt builder + JSON-fence stripper
    └── audit.py              # audit trail + USER.md fingerprints, in the KV store
```

`memory/sleep_cycle.py` is the cron pipeline that drives the subsystem each night. In-repo callers import explicitly (`from istota.memory.search import ...`); the `__init__.py` re-exports exist for back-compat. The `search()` function is intentionally not re-exported because it would shadow the `search` submodule.

## The layers

### Layer 1 — User memory (USER.md)

Persistent per-user memory at `/Users/{user_id}/{bot_dir}/config/USER.md`. Auto-loaded into every interactive prompt (skipped for briefings). It is the slow, deliberate, almost append-only tier.

Runtime writes go through `istota-skill memory append|add-heading|remove|replace|remove-heading|remove-subheading|show|headings` — never shell redirection. `append --subheading` writes under a `### ` subsection, and `remove` and `replace` reach bullets anywhere in a section, subsections included. The skill takes a file lock and records an audit entry, which is what lets the nightly curator tell a deliberate edit from drift.

USER.md is also indexed into `memory_chunks` with `source_type = "user_memory"`. Unlike conversation chunks, these are durable: never pruned by age, and re-indexed once a day by the memory maintenance pass (and after curation), so an edit through the `memory` skill or by hand reaches search and recall within a day, and a deleted or emptied file leaves the index.

### Layer 2 — Channel memory (CHANNEL.md)

Per-conversation memory at `/Channels/{conversation_token}/CHANNEL.md`. Loaded into the prompt when `conversation_token` is set. Holds shared context for group conversations: decisions, agreements, project status. Written through the same `memory` skill, and edited by hand like any file. In a room more than one person reads or has read, the file reaches the model inside untrusted-content markers, since everyone in the room can write it, and so do the room's notes when they come back through memory search; a private room's notes are loaded as they are.

CHANNEL.md is indexed under `source_type = "channel_memory_durable"` — a separate type from the dated `channel_memory` files, so it survives retention pruning the way USER.md does. It is re-indexed once a day for every room but an incognito one, quiet or not, so a hand edit reaches search and recall within a day, and a deleted or emptied file leaves the index.

A member of a shared room can also keep private notes about it ("My notes"), at `/Users/{user_id}/{bot_dir}/config/rooms/{token}.md`, written with `istota-skill memory ... --room <room>`. They are read into that member's own turns in the room. Writing them from a turn in the shared room itself is refused, since the room would see the notes in the answer.

### Group memory (GROUP.md)

Memory shared by the members of a [group](../reference/groups.md), at `/Groups/{group_id}/GROUP.md`. Loaded as `## Group memory` for the groups the task may carry: all of the user's groups in a conversation with the bot alone, and in a shared room only those whose members include everyone present. A room linked to a group carries that group alone, under the same rule. Members edit the notebook in Groups or ask the bot to write through the `memory` skill with `--group <id>`. The sleep cycle never writes it. Web and CLI writers share a lock under `{db_path.parent}/locks/group-memory`; web edits check revisions and report conflicts. An unreadable notebook disables editing rather than appearing empty, and saves repeat the read under the lock. Recorded changes show the existing audit trail, which direct filesystem writes can bypass; they are not restorable versions. The file reaches the model inside untrusted-content markers, since any member can write it. Not indexed for search.

### Per-skill overlays

Not a prompt section of its own, but a durable user-written store the search index carries. A behavioral rule scoped to one skill goes in `/Users/{user_id}/{bot_dir}/config/skills/<skill-name>.md`, appended to that skill's instructions whenever the skill loads. Written as a file, not through a CLI — it is a document the user authors, and often carries prose and code blocks rather than bullets. `istota-skill skills overlay <name>` prints one and `istota-skill skills overlays` inventories them, including whether each one actually loads.

The rule for choosing between here and USER.md: an overlay only reaches the prompt when its skill is selected, so a rule it would be *wrong* to ignore on a task where the skill did not load belongs in USER.md. Indexed under `source_type = "skill_overlay"` and durable like USER.md. The index is refreshed by a scheduler pass (`scheduler.skill_overlay_reindex_interval`, six hours by default) that walks the whole directory, indexes only the files that actually load, and drops rows for any that no longer do — so an overlay edited by hand becomes searchable on the same schedule as one edited any other way. Layout, caps and the operator-override contrast are in [skill overlays](../reference/files/skill-overlays.md).

### Layer 3 — Dated memories

Nightly extracts produced by the user sleep cycle, written to `/Users/{user_id}/memories/YYYY-MM-DD.md`. Each entry is a self-contained bullet with task provenance:

```
- Project Alpha migrating from Django to FastAPI, targeting Q2 (2026-01-28, ref:1234)
- Prefers email summaries limited to 5 bullet points (2026-01-28, ref:1235)
```

The date in the filename is the day the interactions happened, not the day the run fired. The cycle runs at the tail of its own lookback window (2am local, 3am UTC for channels), so `now` would name a day the window barely reaches into; the date comes from the window's midpoint instead (`_window_date_str`). A default 24-hour lookback therefore writes yesterday's date, in the user's timezone for the user cycle and in UTC for the channel one.

Auto-loaded into prompts for the last `auto_load_dated_days` days (default 3, set 0 to disable). Files are skipped for briefings. Channel sleep cycle writes the same shape under `/Channels/{conversation_token}/memories/`.

Files are pruned by age via `cleanup_old_memory_files()` using `[sleep_cycle] memory_retention_days` (0 = unlimited). The corresponding `memory_chunks` rows are pruned by the unified retention sweep described below.

### Layer 4 — Memory recall and search index

Hybrid BM25 + vector search over conversations, dated memory files, USER.md, and channel memory files. Source data lives in `memory_chunks` (one row per chunk, with FTS5 virtual table `memory_chunks_fts` and optional vec table `memory_chunks_vec`).

- Text is split at paragraph/sentence/word boundaries with overlap.
- SHA-256 content hashing dedupes chunks per user.
- FTS5 supplies BM25 ranking via the trigger-synced virtual table.
- `sqlite-vec` supplies vector similarity (384-dim `all-MiniLM-L6-v2` embeddings) when the extension and `sentence-transformers` are both available.
- BM25 and vector ranks are fused via Reciprocal Rank Fusion.

When `sqlite-vec` or `sentence-transformers` is missing, or `sqlite-vec` is installed and will not load, the search degrades to BM25-only without changing the API. A failed load is logged once at WARNING, and `istota doctor` reports it under `memory.vector_search`.

**Auto-recall.** When `[memory_search] auto_recall = true`, the executor runs the same hybrid search described above using the task prompt as the query, before each interactive task (briefings excluded), and injects the top `auto_recall_limit` (default 5) results into the prompt as a "Recalled memories" section. Recency decay applies here too. There is no LLM call in the recall path. When a `conversation_token` is set, the channel namespace `channel:{token}` is included in the search.

**Incognito rooms.** A web chat room created as incognito is outside memory both ways: a turn there loads only the room's own conversation and `CHANNEL.md` (no USER.md, dated or recalled memories, knowledge facts, playbooks or group memory), and nothing from it is indexed or read by either sleep cycle. See [web chat](../reference/web-chat.md#incognito-rooms).

**Auto-indexing.** After every successful task the conversation is indexed under the user's namespace (and the channel namespace if applicable). A guest's turn is indexed nowhere, and mail somebody else wrote is indexed under its room's channel namespace alone. Text a correspondent's mail put under a user's namespace before that rule stays there; nothing purges it. A scheduled job answering mail in a connected account as a correspondent is indexed nowhere, though it runs as the user, and the reindex and both sleep cycles leave it out too, because a stranger's mail steered its answer. Silent scheduled jobs (`heartbeat_silent = True`) skip indexing — high-volume retrieve-and-render crons have no recall value and would otherwise inflate `memory_chunks`. So do skill and command tasks, the feeds poll among them: they run a program rather than the model, and their result is that program's output. The sleep cycles leave them out for the same reason. `istota memory purge-program-output --apply` removes what earlier releases indexed from them: any whose task row still exists, and the feeds poll's output whatever its age. Older output from other jobs, whose rows task retention has deleted, stays, and so does anything the sleep cycle already distilled from it into dated memories or facts.

**Metadata filtering.** Each chunk has optional `topic` (one of `work`, `tech`, `personal`, `finance`, `admin`, `learning`, `meta`) and `entities` (JSON array of lowercase names) populated during sleep-cycle extraction. The `search` CLI exposes:

- `--topic work` — filter to chunks tagged with a topic; NULL-topic rows are always included.
- `--entity alice` — exact match against the JSON entities array via `json_each()`.
- `--since 2026-01-01` — temporal lower bound on chunk creation.

### Layer 5 — Knowledge graph

Structured entity-relationship facts with optional validity windows, stored in `knowledge_facts`. Each fact is `(subject, predicate, object)` plus optional `valid_from`, `valid_until`, `temporary`, `confidence`, and provenance fields (`source_task_id`, `source_type`).

Predicates are freeform — any short snake_case verb is accepted. Five classes of predicates have special handling:

- **Single-valued**: `works_at`, `lives_in`, `has_role`, `has_status`. A new value with the same `(subject, predicate)` invalidates the existing fact (sets `valid_until`).
- **Temporary**: `staying_in`, `visiting`. Coexist with permanent facts and never trigger supersession; intended for trips and short-term states (use `valid_from` / `valid_until` for the dates rather than baking them into the object string).
- **Ephemeral**: `decided`, `interested_in`, `completed`, `acquired`, `disposed_of`, `traveled_to`. Excluded from always-on identity loading even when the subject is the user, so a one-off shopping decision only surfaces when the current task is about it.
- **Auto-expiring**: the ephemeral predicates except `decided`. Stamped with a default `valid_until` 90 days out (`DEFAULT_EPHEMERAL_TTL_DAYS`) unless the caller sets one.
- **Multi-valued (everything else)**: `works_on`, `uses_tech`, `knows`, `prefers`, `allergic_to`, etc. Concurrent facts are allowed.

Insertion goes through `add_fact()`, which dedupes via word-level Jaccard similarity (`FUZZY_DEDUP_THRESHOLD = 0.6`) over the *object* tokens, comparing only against facts with an identical predicate, to catch near-duplicates like "uses python" vs. "uses python 3". A token-subset fast path short-circuits the obvious cases. A permanent single-valued fact skips both fuzzy rules: its object is compared exactly, after lowercasing and collapsing whitespace, so "engineer" followed by "senior engineer" supersedes rather than being dropped. A unique index on `(user_id, subject, predicate, object)` (where `valid_until IS NULL`) prevents exact duplicates.

**Loading into prompts.** `select_relevant_facts()` always includes the user's own identity facts (subject equals `user_id`) and adds any other fact whose subject or object appears in the prompt. The result is formatted as a "Known facts" section between user memory and channel memory. The total is capped by `max_knowledge_facts` (default 50; 0 = unlimited).

**Manual management** via the `memory_search` skill CLI:

```bash
istota-skill memory_search facts                     # list current facts
istota-skill memory_search facts --subject alice     # facts about a subject
istota-skill memory_search facts --predicate works_at --as-of 2026-01-01
istota-skill memory_search timeline alice            # entity timeline including expired
istota-skill memory_search fact-history --entity alice  # audit trail of changes to a fact
istota-skill memory_search add-fact alice works_at acme --from 2026-01-01
istota-skill memory_search invalidate <id>           # mark fact as ended (valid_until=today)
istota-skill memory_search delete-fact <id>          # permanent removal
```

### Layer 6 — Learned playbooks (procedural memory) {#layer-6-learned-playbooks-procedural-memory}

Where the other layers remember *facts*, playbooks remember *how*. The sleep cycle distils a successful multi-step task into a per-user markdown procedure, stored as a `memory_chunks` row with `source_type = "playbook"` and recalled by relevance through the same search path.

A task qualifies only if it used at least `min_tool_calls` tools — a one-shot answer has no procedure to extract. Recall injects the top `recall_limit` playbooks as a `## Learned Playbooks` section, skipped for automated and `skip_memory` tasks. In the memory size cap, playbooks are truncated *last*: an actionable procedure outranks a recalled snippet.

Retention ages from last *use*, not creation, so a playbook that keeps proving useful survives while one that never gets recalled expires. The playbook files are the source of truth: once a day the memory maintenance pass re-reads them, so a playbook you correct by hand (add `pinned: true` to its frontmatter to keep the sleep cycle from overwriting it) is recalled with the new steps, and one you delete stops being recalled, within a day.

Off by default. Enable with `[playbooks] enabled = true`.

## Sleep cycle

The user sleep cycle (`process_user_sleep_cycle()` in `memory/sleep_cycle.py`) runs nightly per user in their local timezone:

1. **Load state.** `sleep_cycle_state` records the last task the user's cycle read, by completion time and id.
2. **Gather day data.** Tasks completed after the last one read, within `lookback_hours` on a first run and twice that afterwards, partitioned into INTERACTIVE (turns the user wrote: `talk`, `email`, `web`, `sms`, `whatsapp`, `repl`, `cli` and `istota_file`) and AUTOMATED (every other source type, such as `scheduled`, `briefing`, `subtask` and `assignment`). Only the user's own turns are gathered, and skill and command tasks are left out. Interactive sources get 80% of a 50,000-char budget; tasks within a conversation are grouped; per-task allocation is proportional to content length with tail-biased truncation (40% head + 60% tail) so conclusions survive.
3. **Build extraction prompt.** Includes the gathered data, the current USER.md (so the model skips already-known facts), and a list of suggested predicates with usage hints. The prompt asks for three sections — `MEMORIES:` (bullets), `FACTS:` (JSON triples), `TOPICS:` (JSON map of `ref:N → category`).
4. **Invoke** the configured brain (`make_brain(config.brain).execute`) text-only — no tools, no streaming, no sandbox; not via the task queue. The model defaults to the `extraction_model` role (`"general"`).
5. **Parse the structured output.** A regex-based parser extracts the three sections; missing or malformed sections degrade gracefully (treat the whole response as memories, empty facts, empty topics). Personal attributes and relationships are routed to FACTS only — they're not duplicated as MEMORY bullets.
6. **Write the dated memory file** to `memories/YYYY-MM-DD.md`. The sentinel `NO_NEW_MEMORIES` skips the write but still advances state. An existing file for that date is appended to, not replaced — a catch-up run and the next scheduled run can share a window date, and each holds only the tasks the other didn't.
7. **Insert facts** into `knowledge_facts` via `add_fact()` (with fuzzy dedup).
8. **Pick a dominant topic** from the TOPICS map (most common across refs) and pass it to `index_file()` so the dated chunks inherit a topic.
9. **Index** the dated memory file under `source_type = "memory_file"`.
10. **Advance** the watermark (`last_processed_completed_at`, `last_processed_task_id`) to the last task this run read. A task that finishes while the model is running, or a lower-numbered task that finishes after a later one, is read by the next run. A refused write or a failed model call records the run without advancing it, so the cycle waits for its next scheduled run.
11. **Curate USER.md** if `curate_user_memory = true` (see below).

The channel sleep cycle (`process_channel_sleep_cycle()`) is the same shape but keyed on `conversation_token`, runs in UTC, auto-discovers active channels from the last two `lookback_hours`, attributes each task by `user_id`, focuses on shared context (decisions, agreements, action items), and indexes under `channel:{token}` with `source_type = "channel_memory"`.

Both cycles call the primary brain directly rather than through the executor's fallback. When the primary brain is unavailable (a usage limit, a missing model), the whole pass is skipped, curation and playbook distillation included, and one operator alert is sent; the next run waits for the brain's cooldown.

## Op-based USER.md curation

When `[sleep_cycle] curate_user_memory = true` (opt-in, off by default), the user sleep cycle ends with `curate_user_memory()`, an op-based diff rather than a full file rewrite. The flow:

1. **Parse** the current USER.md into a `SectionedDoc` (preamble + level-2 sections; each section's top region and its `### subheadings`).
2. **Build the curation prompt** with the current section structure, the last 3 days of dated memories (capped at 8000 chars), and the current knowledge-graph facts (so the model doesn't duplicate them in USER.md).
3. **Invoke** the configured brain (`make_brain(config.brain).execute`) with the `curation_model` role (`"general"`) and strip any ` ```json ` fences from the output.
4. **Parse** the response as `{"ops": [...]}`. The prompt offers five op shapes:
   - `{"op": "append", "heading": "...", "line": "..."}` — add a bullet under an existing heading, at the end of its top region, or under one of its `### ` subsections with `"subheading": "..."`.
   - `{"op": "add_heading", "heading": "...", "lines": [...]}` — create a new heading with one or more bullets.
   - `{"op": "remove", "heading": "...", "match": "..."}` — remove the one bullet anywhere in the section whose text contains `match` (case-insensitive substring).
   - `{"op": "replace", "heading": "...", "match": "...", "line": "..."}` — rewrite that one bullet in place.
   - `{"op": "remove_heading", "heading": "..."}` — drop a whole `## ` section that is wholly stale.
5. **Apply** ops via `apply_ops()`. Each op is independently validated — bad ops accumulate in `rejected` while good ones still apply, and the applier never raises on a malformed op.
6. **Audit-log** the run to the `_memory_audit` KV namespace (one row per night that produced ops).
7. **Skip the write** when every applied op was a no-op (e.g. all `noop_dup` from dedup, all `noop_no_match` from missing remove targets). The check is outcome-based, not text-based, so harmless formatting drift in USER.md (CRLF, trailing whitespace on headings, missing trailing newline) doesn't trigger a spurious nightly rewrite.
8. **Write** the new USER.md and **re-index** it under `source_type = "user_memory"` to keep search in sync with the file.
9. **Post a one-line summary** to the user's `log_channel` if configured and `curation_log_summary = true` (default). Format: `USER.md curated: +N appended, -N removed, +N new headings`.

### How USER.md should be organized

The curator works on bullets. `append` lands in a section's top region (the lines before its first `### subheading`) unless the op names a subsection, and `remove` and `replace` reach a bullet anywhere in the section, subsections included. Paragraphs and the `### ` heading lines themselves are never matched or removed. A section that is wholly stale can be dropped whole with `remove_heading`.

An op names a section by its `## ` heading with surrounding spaces ignored, so `"Preferences "` is the existing `## Preferences` and `add_heading` refuses it as `heading_exists`. A file that already has two `## ` sections with the same name, from a hand edit or an older release, is treated as one section: `remove` and `replace` reach a bullet in either, `append` lands in the first, `show` prints both and `remove_heading` drops both. Nothing merges them; join them by hand if you want one section.

To keep a section exactly as you wrote it, pin it (below). A `### subheading` does not protect the bullets under it.

### Pinned sections

A `## ` heading that ends in `<!-- pinned -->` marks a pinned section: a role or standing instructions you want kept as written, such as what the bot does for you, how it handles your mail, or whom to escalate to.

```markdown
## The desk <!-- pinned -->
- Answer mail sent to the shared address within a working day.

### Escalation
- Anything about billing goes to the account owner.
```

The nightly curator may append a bullet to a pinned section, but it cannot remove, replace or drop anything in it: `remove`, `replace`, `remove_heading` and `remove_subheading` there are rejected as `pinned_section` and recorded in the audit log. It cannot create a pinned section either (`pinned_heading`). You can still change a pinned section by hand, or by asking the bot, since the `memory` skill acts on your request.

A pin covers one `## ` section and ends at the next `## ` line. Put everything that has to stay protected under that one heading and use `### ` for its subsections; a second `## ` heading in pasted text is not pinned unless it carries the marker too. A `## ` line inside a code fence is text, not a heading. `istota-skill memory headings` lists the `## ` headings as the curator sees them, so you can check that the pinned heading is the only one your text produces.

### Op rules and rejection reasons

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

### Audit log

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

## Unified retention

`[sleep_cycle] memory_retention_days` governs both:

- Dated memory **files** under `memories/` (existing behavior; pruned by `cleanup_old_memory_files()` based on the date in the filename).
- Ephemeral `memory_chunks` rows for the user's namespace, scoped to source types `conversation`, `memory_file`, and `channel_memory` (`cleanup_old_chunks()` in `memory/search.py`).

Durable chunks (`user_memory`, `channel_memory_durable`, `skill_overlay`) are never pruned by age — they refresh on file edit. Playbook chunks follow `[playbooks] retention_days` instead. Rooms get the same sweep on `[channel_sleep_cycle] memory_retention_days`: their dated files and their ephemeral chunks, under every alias of the room.

Retention runs once a day on its own scheduler pass (`scheduler.check_memory_maintenance`), separate from the nightly extraction: for every configured user, and for every room with a folder under `Channels/` or indexed rows under `channel:<token>`. It runs whatever the extraction did, including on a night with no interactions, and it does not wait for the sleep cycle to be enabled or for the brain to be available, since it makes no model call. Before ISSUE-1079 it ran only at the end of a night that wrote a dated file, so a quiet user or an idle room was never pruned.

`cleanup_old_chunks()` cascades deletes to `memory_chunks_vec` row-by-row (the vec table has no trigger; the FTS5 trigger handles `memory_chunks_fts` automatically). The cutoff is computed with `strftime('%Y-%m-%d %H:%M:%S')` to match SQLite's `datetime('now')` column default exactly — using Python's `isoformat()` would emit a `T` separator that lex-compares greater than the SQLite space form, deleting up to 24 hours of rows on the cutoff day.

## Memory size cap

`max_memory_chars` (default 0 = unlimited) caps the total memory section in prompts. When exceeded, the executor truncates in this order:

1. Recalled memories (removed first)
2. Knowledge graph facts
3. Dated memories
4. Learned playbooks
5. User memory, group memory and channel memory are always preserved

## Prompt order

The executor injects memory in this order (briefings get none of it):

1. User memory (USER.md)
2. Knowledge graph facts (current, non-expired, relevance-filtered)
3. Group memory (GROUP.md, for the groups the task may carry)
4. Channel memory (CHANNEL.md)
5. Dated memories (last `auto_load_dated_days` days)
6. Recalled memories (hybrid search results when `auto_recall` is on)
7. Learned playbooks (`## Learned Playbooks`, when `[playbooks] enabled` is on)
8. Confirmation context (only on confirmed tasks) — emitted after the conversation context, immediately before the request

## Configuration

### `[sleep_cycle]`

| Setting | Default | Purpose |
|---|---|---|
| `enabled` | `true` | Run nightly memory extraction |
| `cron` | `"0 2 * * *"` | Schedule (user's timezone) |
| `lookback_hours` | `24` | How far back a first run gathers; later runs read every task after the last one read, up to twice this far back |
| `memory_retention_days` | `0` | Prune dated files **and** ephemeral chunks (`conversation`, `memory_file`, `channel_memory`) older than N days. 0 = unlimited |
| `auto_load_dated_days` | `3` | Days of dated memories injected into prompts; 0 disables |
| `curate_user_memory` | `false` | Run op-based USER.md curation after extraction |
| `curation_log_summary` | `true` | Post a one-line summary to `log_channel` after applied curation ops |
| `knowledge_graph_audit_retention_days` | `365` | Prune `knowledge_facts_audit` rows older than N days. Independent of `memory_retention_days` so default deployments still keep the audit table bounded; 0 = unlimited |
| `extraction_model` | `"general"` | Role used for the nightly extraction call |
| `curation_model` | `"general"` | Role used for the USER.md curation call |

### `[channel_sleep_cycle]`

| Setting | Default | Purpose |
|---|---|---|
| `enabled` | `true` | Run channel memory extraction |
| `cron` | `"0 3 * * *"` | Schedule (UTC) |
| `lookback_hours` | `24` | As for the user cycle, per room |
| `memory_retention_days` | `0` | Prune dated channel files and `channel_memory` chunks older than N days |
| `extraction_model` | `"general"` | Role used for the channel extraction call |

### `[memory_search]`

| Setting | Default | Purpose |
|---|---|---|
| `enabled` | `true` | Master switch for hybrid search and indexing |
| `auto_index_conversations` | `true` | Index after task completion |
| `auto_index_memory_files` | `true` | Index after sleep cycle and after curation writes |
| `auto_recall` | `false` | Inject recall results into prompts |
| `auto_recall_limit` | `5` | Max recall results |
| `recency_half_life_days` | `180.0` | Age half-life for the recency down-weight; 0 disables |

### `[playbooks]`

| Setting | Default | Purpose |
|---|---|---|
| `enabled` | `false` | Master switch for procedural memory |
| `recall_limit` | `3` | Top-K playbooks injected per task |
| `min_tool_calls` | `4` | Minimum tool calls for a task to qualify for distillation |
| `retention_days` | `90` | Age-prune by last use; 0 = keep forever |
| `max_chars` | `0` | 0 = share the global `max_memory_chars` budget |

### Other knobs

- `max_memory_chars` (top-level Config) — total memory cap; 0 = unlimited.
- `max_knowledge_facts` (top-level Config, default 50) — cap on KG facts injected per prompt; 0 = unlimited.

## Schema

Memory tables in SQLite (`schema.sql`):

| Table | Purpose |
|---|---|
| `sleep_cycle_state` | Per-user nightly state (`last_run_at`, and the last task read: `last_processed_completed_at`, `last_processed_task_id`) |
| `channel_sleep_cycle_state` | Same, keyed on `conversation_token` |
| `memory_chunks` | Indexed text chunks (`source_type` ∈ `conversation`, `memory_file`, `user_memory`, `skill_overlay`, `channel_memory`, `channel_memory_durable`, `playbook`); `topic`, `entities`, `metadata_json` columns |
| `memory_chunks_fts` | FTS5 virtual table, trigger-synced from `memory_chunks` |
| `memory_chunks_vec` | sqlite-vec table (created lazily via `ensure_vec_table()`) |
| `knowledge_facts` | Temporal triples with validity windows; unique-current index prevents duplicate active facts |
| `knowledge_facts_audit` | Append-only trail of fact adds/invalidations, pruned on its own retention knob |

## CLI surface

The `memory_search` skill exposes everything via `istota-skill`:

- `search QUERY [--topic ...] [--entity ...] [--since YYYY-MM-DD] [--limit N] [--source-type T]`
- `index conversation TASK_ID` / `index file PATH [--source-type T]` — `index conversation` refuses a task whose turn was not yours, and `index file` only reads a file in your own workspace or your temp directory
- `reindex [--lookback-days N]` — rebuild from current files and conversation history (default 90 days)
- `stats` — counts and source-type breakdown
- `facts [--subject ...] [--predicate ...] [--as-of ...]` / `timeline ENTITY` / `fact-history [--entity ...] [--since ...] [--limit N]` / `add-fact SUBJECT PREDICATE OBJECT [--from DATE]` / `invalidate ID [--ended DATE]` / `delete-fact ID`
