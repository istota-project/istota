# Skills index

All built-in skills shipped with Istota. Skills marked "always" are loaded for every task. Skills marked "doc-only" provide reference documentation without a CLI module. Skills from installed [skill plugins](../plugins/overview.md) are not listed here; `!skills` shows them with their package.

## Always included

| Skill | Description |
|---|---|
| `files` | File operations in your workspace |
| `sensitive_actions` | Confirmation rules for destructive operations. CLI: ask (declare that the answer asks the user to approve an action; the task waits for their yes whatever the wording) |
| `memory` | Persistent memory writes — USER.md and a room's CHANNEL.md (behavioral) plus the knowledge graph (facts). CLI: append, add-heading, remove, replace, remove-heading, remove-subheading, show, headings. Per-skill overlays are **not** written here (ISSUE-343): they are user-authored files, read on the `skills` CLI |
| `scripts` | User's reusable Python scripts |
| `memory_search` | Memory search CLI (search, index, reindex, stats, facts, timeline, add-fact, invalidate, delete-fact, fact-history) |
| `kv` | Key-value store for persistent runtime state |
| `skills` | On-demand skill loader (`istota-skill skills show <name>` / `list`) — always eager so the model can pull menu skills. Also the read side of [per-skill overlays](../configuration/per-user.md#per-skill-overlays): `overlay <name>` prints one whole, `overlays` is the inventory (skill, bytes, lines, first line, whether it binds, and why not) |

## Communication

| Skill | Keywords | CLI |
|---|---|---|
| `email` | email, mail, send, inbox, reply, message | yes -- list, read, search, thread, attachments, from-senders, newsletters, signup-inbox, accounts, folders, send, reply, reply-all, mark, delete, output. `--account` reads and sends from a mail account the user connected. Auto-selected for the `email` and `signup` source types |
| `nextcloud` | share, sharing, download link, nextcloud, permission, access, capabilities, quota | yes -- capabilities, user, group, share (incl. `share link`), files, talk, notify, activity. Gated on `requires_capability: [nextcloud]` |
| `ntfy` | ntfy, push notification, notify me, notify my phone, mobile alert | yes -- send (one-way push to the user's ntfy device) |
| `relay` | ask, relay, question for, ask someone, ask another user | yes -- ask (hold a question to another user; `--via room\|whatsapp\|sms`), status, list. See [relay questions](../features/relay.md) |
| `room` | whisper, privately, only me, answer privately, private chat, post to the room, where is everyone, stop sharing | yes -- whisper (from a shared room into your principal's private chat), answer-privately (ask the member's question again in their private chat), post (from a private chat into a shared room; usually held for approval), location and locations (read the location shares in this room), location-stop (stop your own sharing). See [private replies](../features/shared-rooms.md#private-replies) |
| `whatsapp` | — | yes -- send (a separate message to your own WhatsApp), status. Gated on `requires_capability: [whatsapp]` |

## Productivity

| Skill | Keywords | CLI |
|---|---|---|
| `calendar` | calendar, event, meeting, schedule, appointment | yes -- calendars, list (alias `agenda`), create, update, delete. Reads CalDAV calendars, the ICS feeds the user shared (`feed:<id>`) and received invitations (`feed:invitations`); writes to Istota's own `istota` calendar are applied when the task finishes. Auto-selected for briefings. See [sharing](../features/sharing.md) |
| `contacts` | contact, contacts, address book, phone number, email address, carddav, vcard | yes -- books, search, show, create, update, delete. Searches Nextcloud address books shared with the bot and Google Contacts together. See [contacts](../features/contacts.md) |
| `shares` | shared folder, federated share, ocm, folder share | yes -- list, ls, get, put, mkdir, move, delete. Reads and writes the folders users shared with Istota over Open Cloud Mesh, as `share:<id>`. See [sharing](../features/sharing.md) |
| `todos` | todo, task, checklist, reminder, done, complete | doc-only |
| `reminders` | remind, reminder, alert me, notify me | doc-only |
| `rooms` | room, rooms, this room, which room, channel, post to | yes -- list (every room you are in, with the `target` descriptor that delivers into it) |
| `webui` | link, web ui, web app, dashboard, settings page, url | doc-only -- the web UI's pages and their parameters (a group, a folder in Files, a chat room, each settings page), with the public address filled in, so the bot can link the user straight to a page. Gated on `requires_capability: [web]`: the web UI on with `[site] hostname` set |
| `schedules` | schedule, recurring, cron, daily, weekly | yes -- check (reads CRON.md the way the scheduler does and lists every problem) |
| `tasks` | subtask, queue, background, later | yes -- status, recent, transcript (admin-only; read your own task state and finished transcripts, queue subtasks) |
| `bookmarks` | bookmark, bookmarks, karakeep, saved, reading list, favourited, favorite | yes -- search, list, add, tags, etc. |
| `assignment` | assignment, quest, errand, mission | yes -- create, set, item, frozen, activate, pause, resume, abandon, wake, topup, note, handoff, close, list, show, and the wake verbs next, report, attempt, complete. Admin-only. See [assignments](../features/assignments.md) |

## Information

| Skill | Keywords | CLI |
|---|---|---|
| `briefing` | (auto-selected for briefing source type) | doc-only -- output formatting for a generated briefing. Declares `writing` as a companion, since a personal briefing drops the persona and its writing section with it. Group common editions and shared blocks select no skills; their synthesis call puts the `writing` body in front of its prompt |
| `briefings` | briefing, block, digest, briefing source | yes -- list (every briefing name this user has, with block counts and the latest archived generation), kinds, options, blocks list/add/save/set/reorder/remove, sources list/add/set/reorder/remove, archive list/show/read/mark-read/delete |
| `briefings_config` | briefing config, briefing schedule, shared block, group briefing | yes -- schedule list/set/remove, shared-block list/show/set/set-prompt/run/remove (admins), group list/show/save/set/run/runs/edition/audience/delivery/approvals/revoke-approval/delete (from the user's private chat only). See [briefings](../features/briefings.md) |
| `markets` | market, stock, ticker, index, futures | yes -- quote, summary, finviz. Auto-selected for briefings |
| `feeds` | feed, rss, subscribe, unsubscribe, opml | yes -- list, categories, entries, add, remove, refresh, poll, prune, run-scheduled, import-opml, export-opml |
| `browse` | browse, website, scrape, screenshot, url | yes -- get, render, screenshot, extract, interact, links, challenge, close, state, forget (the last two inspect and clear your persistent browser profile). Gated on `requires_capability: [browser]`. Auto-selected for the research tasks of group briefings and shared blocks |

## Media

| Skill | Keywords | CLI |
|---|---|---|
| `transcribe` | transcribe, ocr, screenshot, scan, image | yes -- OCR via Tesseract |
| `whisper` | transcribe, whisper, audio, voice, speech | yes -- transcribe, models, download (faster-whisper, CPU int8) |
| `notes` | note, save, write, markdown | doc-only (companion to transcribe) |
| `servarr` | sonarr, radarr, lidarr, prowlarr, servarr, arr, download, torrent, queue, film, movie, tv show, series, album, request | yes -- apps, status, describe, search, add, queue, why, wanted, search-now, requests, indexers. Admins get every verb; users in `[servarr] requesters` may search, request with the stack's defaults and follow their requests. Gated on `requires_capability: [servarr]`. See [Servarr](../features/servarr.md) |

## Development

| Skill | Keywords | CLI |
|---|---|---|
| `developer` | git, gitlab, github, repo, commit, branch, MR, PR, worktree, clone | doc-only (env setup via hook; installs `istota-dev` into the sandbox) |
| `commit` | commit, commit message, changelog, git commit, staging | doc-only |
| `code_review` | review, code review, review the diff, review before merge | yes -- `run --worktree PATH [--base REF] [--range RANGE] [--intent TEXT] [--timeout N]`. Admin-only |

`developer` is the entry point and declares `commit` and `code_review` as `companion_skills`, so all three load together on any task that reaches for git. The split is about what each one owns: `developer` covers repository work and the merge-request and pull-request lifecycle, `commit` covers message format, what gets staged and what must never be committed, and `code_review` covers running a review and acting on its findings.

### Repository setup

Bare clones and task worktrees are made by `istota-dev`, a small program the skill's setup copies into each task's sandbox when `developer.repos_dir` is set. It has four verbs: `clone` (make or refresh a bare clone, turn on the repository's own hooks, drop the stale local branches a bare clone starts with), `worktree` (cut the task's branch and worktree), `show` (print a file from the remote's current tree) and `verify-remote` (check a worktree's `origin` before a push). It runs as the model, with the model's own `git` and credentials, so it adds no reach; it replaces shell recipes the skill used to ask the model to retype. A credential found in a repository's config stops it with exit 3, naming the setting and never the value.

### Forge commands

Git work uses the real `gh` and `glab` binaries, not hand-written REST wrappers. Both run behind `sandbox/forge_cli.py`, which decides which forge it is from `argv[0]`, checks the argv against a code-owned deny policy, fetches the token from whichever credential socket is present, and execs the real binary with the token in its own environment. `[developer] forge_cli_extra_denied` extends the policy and `forge_cli_permit` punctures it — each entry there removes an accident guard.

The CLIs need wider token scopes than the old wrappers did: GitLab `api` plus `write_repository`, GitHub `repo`. A token scoped for the previous path fails on every forge command.

The two binaries are not interchangeable in their flags. `gh` filters output with `--jq`; the `glab` a standard server install ships does not have it, and reads a field with `-F json` instead. The skill's recipes are written per forge for that reason, and a read whose value feeds a later command aborts rather than passing an empty string on.

### Review before merge

A review runs when the task or your own workflow asks for one (in `USER.md`, `config/skills/developer.md` or a project room's `CHANNEL.md`). A reviewer reads the branch diff against a one-line statement of what the change was meant to do, and the bot fixes what comes back before pushing, reporting anything it disagreed with as a decision rather than dropping it silently. Before acting on a must-fix or high finding the reviewer could not confirm, the bot checks it in its own worktree.

One reviewer reads the diff and the surrounding code itself, with read-only file tools over a copy of the reviewed commit, and reads up to `file_budget` files beyond the changed ones. It reports what it proved, what it could not confirm and how to settle it, and the theories it checked and ruled out. Where review cannot run at all — the budget is spent, the model is unreachable — the merge request still opens and says it is unreviewed. Caps and models are under [`[developer.review]`](configuration/integrations.md#developerreview).

## Publishing

| Skill | Keywords | CLI |
|---|---|---|
| `wordpress` | wordpress, wp, blog post, cms, acf, custom post type, publish | yes -- sites, describe, list, get, create, update, delete, publish, terms, media, users, settings, plugins, rest, abilities, options, network, fields. One vault entry per site (`wordpress_<name>`); publishing and admin writes need `--confirmed`. See [WordPress](../features/wordpress.md) |
| `writing` | rewrite, edit, proofread, tighten, polish, sounds like ai, de-ai, humanize, draft a document, article | doc-only -- the long form of the persona's writing section: every habit that reads as machine-written with when to keep it, what to leave alone when editing, matching the writer's voice, and an edit process that checks no fact was lost. On the menu for ordinary tasks; loads eager with `briefing` on briefing tasks. Safe in shared rooms. See [persona](../configuration/persona.md) |

## Accounting

| Skill | Keywords | CLI | Notes |
|---|---|---|---|
| `money` | accounting, ledger, beancount, invoice, expense, money | yes -- in-process accounting (ledger, invoicing, transactions, work log, investment portfolio) | Default-on module — no resource needed; opt out via the user's `disabled_modules`. Operations are also operator-reachable as `istota money <op>` |

## Google Workspace

| Skill | Keywords | CLI |
|---|---|---|
| `google_workspace` | google drive, google docs, google sheets, google calendar, google chat, google workspace, gmail, spreadsheet, gws | yes -- a thin `istota-skill google_workspace …` entry point that execs the `gws` binary, plus `connect-link`, which sends the user a one-use link to connect Google from chat |

Requires an OAuth connection, made in the [web dashboard](../features/google-workspace.md) or from chat through `connect-link` ([connecting from chat](../features/google-workspace.md#connecting-from-chat)). Token injected via `setup_env()` hook.

## Location

| Skill | Keywords | CLI |
|---|---|---|
| `location` | location, gps, where, place, track, share my location, stop sharing | yes -- current (alias `last`), sharing, share, unshare, history, places, learn, update, delete, attendance, reverse-geocode, day-summary, discover, dismiss-cluster, list-dismissed, restore-dismissed, place-stats, import-garmin-tracks. `share` shares an observation with a room or asks for timed access, `sharing` lists your shares and `unshare` stops them. See [location](../features/location.md) |

## Health

| Skill | Keywords | CLI |
|---|---|---|
| `health` | health, weight, bloodwork, labs, urinalysis, biomarker, panel, blood pressure, medication, prescription, supplement | yes -- log, stats, latest, panels, panel, add-panel, add-biomarker, trend, upload, import-csv, export-csv, summary, settings, set, encounters, encounter, add-encounter, update-encounter, delete-encounter, diagnoses, diagnosis, add-diagnosis, update-diagnosis, resolve-diagnosis, delete-diagnosis, link-encounter, unlink-encounter, history-summary, immunizations, immunization, add-immunization, update-immunization, delete-immunization, vaccine-refs, coverage, import-immunizations, explain-immunization, medications, medication, add-medication, update-medication, stop-medication, delete-medication, garmin-status, garmin-sync, garmin-disconnect, documents, document, attach-document, detach-document |

Requires the `health` module to be enabled (on by default).

## Infrastructure

| Skill | Keywords | CLI |
|---|---|---|
| `devbox` | devbox, apt install, arbitrary binary, scratch container, sandbox escape hatch | yes -- exec, exec-file, cp-in, cp-out, status, reset. Gated on `requires_capability: [devbox]` |

## Specs

| Skill | Keywords | CLI |
|---|---|---|
| `spec` | spec, draft spec, design doc, implementation plan | doc-only |

Codifies a spec-driven development workflow. Specs live in `{notes_folder}/Specs/{Drafts,Active,Done}/` by default, or in a named project's folder. Supports drafting, starting, marking done, listing, showing, and editing specs. See the skill body for the full lifecycle and conventions.

## Monitoring

| Skill | Keywords | CLI |
|---|---|---|
| `heartbeat` | heartbeat, monitoring, health check, alert | doc-only |
| `usage` | (none) | yes -- one command: your token usage and cost over a window (`--days`, `--since`/`--until`), grouped `--by` model, origin, source or brain. `--user` and `--by user` are admin-only. See [token usage](../features/usage.md) |

## Purchases

| Skill | Keywords | CLI |
|---|---|---|
| `wallet` | buy, purchase, order, checkout, pay for, wallet | yes -- cards (labels, last four digits and the remaining automatic budget, never a number), request (ask to use a card at a merchant for an amount; `held` waits for the user's approval), status, complete, fail, cancel. An authorized card is filled by `browse interact --fill-card` without the task reading it. See [wallet](../features/wallet.md) |

## Safety

| Skill | Keywords | CLI |
|---|---|---|
| `untrusted_input` | (none — never selected directly) | doc-only |

`untrusted_input` is a doc-only companion skill with no triggers. It loads via `companion_skills` declarations on every skill that reads content from outside the trust boundary (`email`, `browse`, `calendar`, `contacts`, `shares`, `transcribe`, `whisper`, `feeds`, `bookmarks`, `briefings`, `nextcloud`, `tasks`, `rooms`, `room`, `relay`, `whatsapp`, `wordpress`, `developer`, `code_review`, `servarr`, `wallet`), so its inbound-content security rules ride along whenever a task processes content from outside the trust boundary. It pairs with `sensitive_actions` (outbound rules there, inbound-reading rules here).

## Selection

Skill loading is single-axis: a skill is either **eager** (full body in the prompt) or in the **menu** (a one-line "load on demand" entry the model pulls in full via `istota-skill skills show <name>`). A single deterministic pass produces the eager set from these selectors: `always_include`, `source_types` match, `file_types` match, sticky skills (carried from recent conversation turns), and `companion_skills` of the selected set; the `exclude_skills` of a selected skill then come out (`briefing` excludes `email`). Everything else eligible goes in the menu, which is the full eligible catalogue minus the eager set.

The bundled `source_types`: `email` (email, signup), `calendar`, `markets` and `briefing` (briefing), `browse` (group briefing and shared block research), `assignment` (assignment). The bundled `file_types`: `transcribe` (images) and `whisper` (audio). A skill that is `admin_only` (`assignment`, `code_review`, `tasks`), whose `requires_capability` is not deployed (`browse`, `devbox`, `nextcloud`, `servarr`, `webui`, `whatsapp`), whose `dependencies` are not installed, or which is disabled for the user is left out of both.

Keyword (`triggers`) matching and the former `resource_types` matching are **no longer selectors**. `triggers` survives only as `!skills` documentation; the `resource_types` menu-membership gate was removed in the Resources sunset. The former "progressive disclosure" two-axis model and the LLM Pass-2 pre-router are both gone.

See [skills](../features/skills.md) for details on the selection system.

## Checking availability

Use `!skills` (in Talk or web chat) to see which skills are available, unavailable (missing dependencies), or disabled for your user. Use `!skills <name>` for details on a specific skill.
