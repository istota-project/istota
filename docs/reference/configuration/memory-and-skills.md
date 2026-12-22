---
sidebar_label: Memory and skills
---

# Memory and skill settings

What Istota remembers, when it writes memories, and what it recalls. [Memory](../../features/memory.md) describes each kind. The caps on memory in a prompt, `max_memory_chars` and `max_knowledge_facts`, are [top-level settings](core.md#top-level-settings). [`config.toml`](index.md) lists every table.

## `[skills]`

There is no such table. A `[skills]` block is ignored with a warning. The settings for skills are elsewhere:

| What | Where |
|---|---|
| `skills_dir`, `disabled_skills` | [Top level](core.md#top-level-settings) |
| `disabled_skills` for one user | [`[users.<id>]`](modules-and-users.md#usersid) |
| Timeouts and limits of skill commands | [`[security]`](security.md#skill-and-network-proxies) |
| Services a skill connects to | [Integrations](integrations.md) |

## `[sleep_cycle]`

The nightly pass that writes a user's memories from the day's conversations.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Run it |
| `cron` | `"0 2 * * *"` | When, in each user's time zone |
| `lookback_hours` | `24` | How far back the first run reads. A later run reads what came after the last one, up to twice this far back |
| `extraction_model` | `"general"` | Alias or model that writes the memories |
| `auto_load_dated_days` | `3` | Days of dated memories put in prompts. `0` puts in none |
| `curate_user_memory` | `false` | Update `USER.md` after the memories are written |
| `curation_model` | `"general"` | Alias or model for that |
| `curation_log_summary` | `true` | Post one line about the update to the user's log channel |
| `memory_retention_days` | `0` | Days dated memory files and their search entries (`conversation`, `memory_file` and `channel_memory`) are kept. Entries from `USER.md` are not deleted. Applied once a day, even with `enabled = false`. `0` keeps them |
| `knowledge_graph_audit_retention_days` | `365` | Days the record of changes to the knowledge graph is kept. Applied the same way. `0` keeps it |

## `[channel_sleep_cycle]`

The same for rooms.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Run it |
| `cron` | `"0 3 * * *"` | When, in UTC |
| `lookback_hours` | `24` | As above, for each room |
| `extraction_model` | `"general"` | Alias or model that writes the memories |
| `memory_retention_days` | `0` | Days a room's dated files and search entries are kept. Entries from `CHANNEL.md` are not deleted. Applied once a day to every room, active or not. `0` keeps them |

## `[memory_search]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Keep a search index of conversations and memories |
| `auto_index_conversations` | `true` | Add a conversation when its task is done |
| `auto_index_memory_files` | `true` | Add memory files after the sleep cycle, and [skill overlays](scheduler.md#intervals) |
| `auto_recall` | `false` | Search the index for each request and put the results in the prompt |
| `auto_recall_limit` | `5` | Most results put in |
| `recency_half_life_days` | `180.0` | Age at which a result counts half. `0` ignores age |

## `[playbooks]`

Procedures learned from tasks that went well. See [learned playbooks](../../features/memory.md#layer-6-learned-playbooks-procedural-memory).

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Learn and use playbooks |
| `min_tool_calls` | `4` | Tool calls a task needs before a playbook is made from it |
| `recall_limit` | `3` | Most playbooks put in a prompt |
| `max_chars` | `0` | Characters they may take. `0` shares `max_memory_chars` |
| `retention_days` | `90` | Days since its last use after which a playbook is deleted. `0` keeps it |

## Used by

- [Memory](../../features/memory.md)
- [Skills](../../features/skills.md)
