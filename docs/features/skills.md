# Skills

Skills are self-contained directories under `src/istota/skills/`, each with a `skill.md` file containing YAML frontmatter for metadata and a markdown body for documentation. They provide reference docs loaded into the prompt so Claude knows how to use available tools and CLIs. Some skills also contain Python CLI modules.

## How skills work

A skill is curated documentation, plus optional tooling, that gets selectively loaded into Claude's prompt based on what's relevant to the current task. When a user asks about their calendar, the calendar skill docs are included so Claude knows how to use the CalDAV CLI. When they ask about email, the email skill docs are loaded instead.

## Selection: deterministic matching

A single deterministic pass produces the **eager** skill set (the former LLM "Pass 2 semantic routing" was removed — see [On-demand menu](#on-demand-menu) for what replaced it). A skill is selected eager if any of these match:

- `always_include = true` (files, sensitive_actions, memory, scripts, memory_search, kv, skills)
- `source_types` matches the task's source type (e.g., `briefing` -> calendar, markets)
- Attachment file extensions match `file_types` (e.g., `.wav` -> whisper)
- Sticky skills carried from recent conversation turns (see below)
- `companion_skills` of already-selected skills are pulled in — **one level only**, so companions-of-companions are not expanded and a companion cycle is inert. `expand_companions` is shared by selection and by `skills show`, so both paths apply the same gates and the same depth. A skill that needs a rule to arrive with it therefore declares that companion itself rather than relying on a sibling to bring it

Keyword (`triggers`) matching is **not** a selector — every non-eager eligible skill is in the on-demand menu, so a keyword guess is redundant. `triggers` survives only as `!skills` documentation. (The former `resource_types` menu-membership gate was removed in the Resources sunset — no bundled skill declared it.)

Admin-only skills are filtered out for non-admin users. Skills with unmet `dependencies` are skipped. Skills listed in `disabled_skills` (instance or per-user) are excluded.

### Selection observability

Selection emits an INFO log per task with each selected skill annotated by the rule that fired:

```
pass1_selection count=5: files(always_include), markets(source_type=briefing), calendar(source_type=briefing), …
```

The executor also logs `skills: eager=N menu=M` (see [On-demand menu](#on-demand-menu)). These logs make it easy to count selection misses against runtime credential-proxy rejections (see [the task sandbox](../reference/sandbox.md#refusals)).

### Pre-transcription

Audio attachments are transcribed before skill selection so the spoken text enriches the prompt the model sees when self-selecting from the menu.

### Skill stickiness

Skills from recent conversation turns are automatically re-selected for follow-up messages in the same conversation. This applies to the interactive surfaces (`talk`, `email`, `repl`, `web`, `sms`, `whatsapp`) with a `conversation_token`, and covers up to 2 prior tasks within a 30-minute window. Skills from a direct reply parent are also carried forward. Sticky skills are added eager subject to the standard gates (`disabled_skills`, `admin_only`, experimental, dependency checks).

This means if you ask about your calendar and then say "also add that to my todos," the calendar skill stays loaded across the follow-up message.

### Exclude rules

Skills can exclude other skills via `exclude_skills` (e.g., the briefing skill excludes email to prevent delivery interference).

## On-demand menu

Skill loading is single-axis with no config knobs. The deterministic pass produces the **eager** set (full instructions inline in the prompt). Everything else eligible goes in the **menu** — one-line entries in an "Available skills (load on demand)" section. For a menu skill the model loads the full body on demand with `istota-skill skills show <name>` (which also delivers that skill's companions).

The menu is the **full eligible catalogue** — every loadable skill that isn't already eager (excluding always-included, disabled, admin-gated, experimental-gated, missing-dependency, and excluded skills). So the model can reach for any relevant tool while the prompt stays small. This replaced an earlier LLM "semantic routing" pre-pass that ran a separate model call per task; the cold-start cost dominated and timed out in production, and the full-catalogue menu gives the main model the complete list for free.

## Bundled skills

Each directory under `src/istota/skills/` is one skill. "Always" means `always_include` and "admin" means `admin_only`. A capability named in parentheses, such as (`browser`), must be configured or the skill is dropped.

| Skill | What it is for |
|---|---|
| `assignment` | Goals carried across days (admin; see [assignments](../reference/assignments.md)) |
| `bookmarks` | Karakeep bookmark search and management |
| `briefing` | Formatting rules for briefing output (eager for personal briefings, with `writing` as its companion) |
| `briefings` | Briefing content blocks, sources and the archive |
| `briefings_config` | The user's briefing schedule, shared blocks and group briefings |
| `browse` | Headless browser (`browser`) |
| `calendar` | CalDAV calendars and shared calendar feeds (eager for briefings) |
| `code_review` | Review of a branch diff (admin) |
| `commit` | Commit message rules, a companion of `developer` |
| `contacts` | Nextcloud and Google contacts |
| `developer` | Git repositories, merge and pull requests |
| `devbox` | The user's persistent dev container (`devbox`) |
| `email` | The bot mailbox and connected mail accounts |
| `feeds` | RSS, Atom, Tumblr and Are.na feeds |
| `files` | Workspace file operations (always) |
| `google_workspace` | Google Drive, Gmail, Docs, Sheets, Calendar and Chat |
| `health` | Body stats, lab results, medical history and Garmin |
| `heartbeat` | `HEARTBEAT.md` monitoring checks |
| `kv` | Key-value store (always) |
| `location` | Location tracking, places, visits and location sharing |
| `markets` | Market data (eager for briefings) |
| `memory` | Writes to `USER.md` and the knowledge graph (always) |
| `memory_search` | Search past conversations and memory files (always) |
| `money` | Ledger, invoicing, work log and portfolio |
| `nextcloud` | Nextcloud sharing and user lookup (`nextcloud`) |
| `notes` | Markdown note conventions |
| `ntfy` | Push notifications to the user's ntfy devices |
| `relay` | Ask another user an approved question |
| `reminders` | Time-based reminders through `CRON.md` |
| `room` | Location shares in a room, and writing to the principal's private chat |
| `rooms` | The rooms the user is in, and delivery targets |
| `schedules` | Scheduled job management |
| `scripts` | Reusable scripts (always) |
| `sensitive_actions` | Confirmation rules for outbound actions, and `ask`, which makes the task wait for the user's approval (always) |
| `servarr` | Sonarr, Radarr, Lidarr and Prowlarr (`servarr`) |
| `shares` | Folders shared with the bot over Open Cloud Mesh |
| `skills` | Loads menu skills on demand (always) |
| `spec` | Spec-driven development folders |
| `tasks` | The user's own task state and transcripts (admin) |
| `todos` | TODO file format |
| `transcribe` | OCR for images (eager on image attachments) |
| `untrusted_input` | How to read outside content; a companion only |
| `usage` | Token usage and cost |
| `wallet` | Purchase approval and payment card fills |
| `webui` | Direct links to pages of the web UI (`web`) |
| `whatsapp` | A message to the user's own WhatsApp (`whatsapp`) |
| `whisper` | Audio transcription (eager on audio attachments) |
| `wordpress` | WordPress sites over the REST API |
| `writing` | Editing and long-form writing: the full list of machine-sounding habits (eager for personal briefings as a companion of `briefing`, and put in front of every group edition and shared block synthesis) |

## Skill anatomy

Each skill directory contains:

```
src/istota/skills/calendar/
├── skill.md       # Frontmatter metadata + documentation (required)
├── __init__.py    # CLI module (optional)
└── __main__.py    # python -m support (optional)
```

### skill.md

All metadata lives in the YAML frontmatter. The markdown body is the documentation loaded into Claude's prompt.

```yaml
---
name: calendar
triggers: [calendar, event, meeting, schedule, appointment, caldav]
description: Read and edit the user's calendars, and read calendars they shared by feed address
cli: true
source_types: [briefing]
companion_skills: [untrusted_input]
dependencies: [caldav, icalendar]
egress: local
---

# Calendar Operations

Calendar operations use CalDAV...
```

Supported frontmatter fields: `triggers`, `description`, `always_include`, `admin_only`, `cli`, `experimental` (requires `skill_<name>` in `[experimental] features`), `source_types`, `file_types`, `companion_skills`, `exclude_skills`, `dependencies`, `requires_capability`, `exclude_memory`, `exclude_persona`, `env` (JSON-encoded array of env spec objects), `shared_room` (`private` by default, or `safe` for a skill a guest's turn in a [shared room](../reference/shared-rooms.md#what-a-task-can-reach) may still use), `egress` (`local` for a skill that sends nothing off the deployment, `external` for one that does; a missing or unknown value loads as `external`, and a limited scheduled job loses an `external` skill unless its owner approved it, see [egress](../reference/sandbox.md#what-each-task-may-reach)).

`requires_capability` gates a skill on a runtime capability being configured — `browser`, `devbox`, `nextcloud`, `whatsapp`, `servarr` (at least one app under `[servarr.apps]`, for the [servarr skill](../reference/servarr.md)), and `web` (the web UI on with `[site] hostname` set, for the `webui` skill's links). An install with no Nextcloud drops the `nextcloud` skill from selection, from the menu, and from the "Skill CLI tools" list, rather than offering something that cannot work.

A `name` field is ignored: the directory name is the skill's identity.

Operator overrides in `config/skills/` can use `skill.md` (or `skill.toml` for backward compatibility).

## Skill CLIs

Skills with Python modules expose CLIs invoked by Claude Code inside the sandbox via `python -m istota.skills.<name>`. The external entry point is `istota-skill <name>`, which routes through the credential proxy when enabled. Pattern: `build_parser()` + `main()`, JSON output, credentials via env vars.

When the skill proxy is enabled, CLI commands run through a Unix socket proxy that injects credentials server-side.

A skill with `cli: true` is also named in the prompt's "Skill CLI tools" list. That list applies the same effective disabled set as the on-demand menu — the capability gate, the instance-wide `disabled_skills` and the per-user one — so a Nextcloud-free install is no longer told `istota-skill nextcloud` exists a few lines above a menu that omits it. Two gates the menu applies are deliberately *not* applied here, so the list can still name a CLI the menu leaves out: an unset `skill_<name>` experimental feature, and an unmet `dependencies` entry. Six shipped `cli: true` skills declare dependencies that come from an optional extra — `calendar`, `contacts`, `email`, `markets`, `transcribe` and `whisper` — so on an install without those extras the list names them and the menu does not. An eager skill is the opposite case and is not a discrepancy: the menu is built excluding what was already selected, so an `always_include` CLI such as `kv` is advertised with no menu entry because its body is already in the prompt.

## Discovery layers

Skill discovery uses layered priority:

1. Bundled `skill.md` directories in `src/istota/skills/*/` (base)
2. Skill plugins: skills in their own Python package, found through the `istota.skills` entry-point group. A plugin adds a skill and never replaces a bundled one. See [Skill plugins](../plugins/overview.md).
3. Operator override directories in `config/skills/*/` (higher priority, `skill.md` or `skill.toml`)

Operator overrides can replace or extend bundled skills and plugins.

## Per-skill user overlays

A user can append their own instructions to one skill without forking it, by putting a markdown file at `/Users/{user_id}/{bot_dir}/config/skills/<skill-name>.md`. The text is added after that skill's body in the prompt, under a `#### ` label of its own naming the user, followed by a line stating that it takes precedence over the skill's own instructions wherever the two conflict. Both the eager path and the on-demand pull.

This is additive, and that is the difference from an operator override — an override replaces the whole document, an overlay adds to whatever the layers above resolved. Bundled skill edits keep flowing under an overlay. The layout, the size caps and the two skills that accept no overlay are in [skill overlays](../reference/files/skill-overlays.md). The test for whether a rule belongs in an overlay or in `USER.md` is in [how to adjust a skill](../how-to/extend/adjust-a-skill.md#decide-where-the-rule-goes).

## Fingerprinting

Skills have a SHA-256 fingerprint (of all `skill.md` + `skill.toml` files). When the fingerprint changes between interactions, a "what's new" changelog is appended to the prompt of the user's own next interactive turn; another person's email or a guest's message neither sees it nor uses it up. Skill plugins are not hashed, since the changelog says nothing about them, so installing one shows no notice. Per-user overlays are deliberately not hashed: editing one must not fire a changelog notice that then says nothing about the edit that fired it.

## Placeholder substitution

`{BOT_NAME}` and `{BOT_DIR}` in skill docs are replaced at load time, separating the technical identifier (`istota`) from the user-facing name.

## Creating new skills

See [adding skills](../development/adding-skills.md) for a step-by-step guide to a bundled skill, and [writing a plugin](../plugins/writing.md) for a skill in its own package.

## Configuration

Skill disclosure has no config knobs (the former `[skills]` section was removed). Instance-wide and per-user skill exclusion:

```toml
# config.toml (instance-wide)
disabled_skills = ["browse", "whisper"]

# [users.alice] block in config.toml (per-user — DB row from `istota user ensure --disabled-skill markets` wins)
disabled_skills = ["markets"]
```
