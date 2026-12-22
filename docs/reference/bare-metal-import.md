---
sidebar_label: Bare-metal import
---

# What the bare-metal import moves

`host/export-bare-metal.sh` writes a tarball of a bare-metal install's state, and `istota-stack import-bare-metal DIR` lands it on a machine that runs the stack. The two shapes share the database schema, the master key and the workspace; the paths and the credential files differ. This page lists what moves, what the import rewrites and what a rehearsal switches off.

## What moves

| State | Old host | New VM | How |
|---|---|---|---|
| Nextcloud workspace | the rclone mount at `/srv/mount/nextcloud/content` | the rclone mount at `/srv/mount/nextcloud/content`, bound at `/mnt/shared` in the containers | not moved; the new VM mounts the same Nextcloud. Stored paths under the mount are rebased to `/mnt/shared` |
| Framework and module databases | `/srv/app/<ns>/data/` | `/data/db/` in the state directory | `db_backup` snapshot on the old host, `db_restore` on the new one, `quick_check` on both sides |
| `config.toml` | the role's render | `/srv/app/istota/config/config.toml` | rewritten by the import; every change is printed |
| Admins | `/etc/<ns>/admins` | `/srv/app/istota/config/admins` | copied |
| Secrets | `/etc/<ns>/secrets.env`, `web-secrets.env` | `/srv/app/istota/secrets/*`, `/data/.secret_key`, `/data/.web_token_key` | one file per credential; the master key and the web token key byte for byte |
| Developer repositories | `developer.repos_dir` | `/data/repos` | copied, then `git worktree repair` per repository |
| Baileys session | `<data>/whatsapp-baileys-session` | `/data/db/whatsapp/whatsapp-baileys-session`, in the `whatsapp` volume | copied, except by a rehearsal; beside the database, from where the daemon's first start moves it into the volume, or into the volume directly once that move has run |
| Session transcripts | `<data>/logs` | `/data/db/logs` | copied |
| Browser profile | `<data>/browser-profile` | the `browser_profile` volume | optional, by hand |
| Devbox homes | per-user Docker volumes | per-user Docker volumes | optional, by hand |

Not carried: the credential broker's CA (regenerated, and each task gets the current one), the WhatsApp media staging and inbound spool, temp and control directories, the role's own backups under `data/backups`, superseded Baileys sessions, Claude Code's home directory (a `claude_code` brain authenticates from `CLAUDE_CODE_OAUTH_TOKEN`), the update cron's clone token, and the CLI configuration of the forge tools (they read their token from the environment).

The old host's `rclone.conf` is not in the tarball.

## What the import rewrites

In `config.toml`, every state path is set to what `istota setup` writes for the container (`db_path`, `temp_dir`, `workspace_path`, `workspace_mount_path` in place of the role's `nextcloud_mount_path`, `developer.repos_dir`, the forge binary paths, the devbox socket directories, `browser.api_url`). Keys the container derives are dropped so they derive (`module_data_dir`, `skills_dir`, a set `brain.native.session_log.dir`, `logging.file`, `scheduler.host_pressure_docker_socket`, the Baileys paths, a set `browser.vnc_url`). Keys this shape removed are dropped (`namespace`, `[devbox] docker_cli`, `[security] allow_unsandboxed_multi_user_vaults`). A set `scheduler.db_backup_dir` or `security.sandbox_cache_dir` is rebased onto the new paths, or dropped and reported when it is under no old root. `web.trusted_proxy_hops` follows `--ingress`. Everything else stays as you had it, and any string still naming an old host path is listed.

In the database, values under an old state root are rebased with a path boundary, inside JSON as decoded values: `tasks.attachments`, `memory_chunks.source_id` with the same rows' `metadata_json`, the `note_resurface_configs` and `note_resurface_history` tables when a user's script created them, and the `corpus` and `resurface` history rows in `istota_kv`. A value under no old root is listed and left alone. Free-text history (task prompts and results, logs, messages) is a record of what happened and is not rewritten.

Some rows are listed and not rewritten, because they come from somewhere else:

- `scheduled_jobs.command` and `.prompt` are synced from each user's `CRON.md`. A job that calls `/srv/app/<ns>/istota/.venv/bin/…` or names a host path has to be fixed in that `CRON.md`, or the next sync writes the old value back. The import report names each job as `<user>/<job>`.
- Any other `istota_kv` row naming a host path, such as a `system_check` result naming the old Claude Code home.

## Secrets

Each variable in the two env files goes to the file the stack reads it from, under the variable's name lowercased (`ISTOTA_NEXTCLOUD_APP_PASSWORD` becomes `secrets/istota_nextcloud_app_password`). `ISTOTA_SECRET_KEY` becomes `/data/.secret_key` and `ISTOTA_WEB_TOKEN_KEY` becomes `/data/.web_token_key`, both 0600 and byte for byte: every stored credential is encrypted under the first, and every stored web token under the second.

The SMTP password, the three Telnyx values, the Google Workspace client secret, the three Twilio credentials, the three WhatsApp Cloud API credentials and the native brain's extra headers each have a file too (`istota_email_smtp_password`, `istota_sms_telnyx_api_key`, `istota_sms_telnyx_public_key`, `istota_sms_telnyx_messaging_profile_id`, `istota_google_workspace_client_secret`, `istota_sms_twilio_auth_token`, `istota_sms_twilio_api_key_sid`, `istota_sms_twilio_api_key_secret`, `istota_whatsapp_access_token`, `istota_whatsapp_app_secret`, `istota_whatsapp_verify_token`, `istota_brain_native_extra_headers`). Twilio's account SID and messaging service SID are not credentials and have no file: set them in `config.toml`.

A variable the stack has no secrets file for is a refusal, with nothing written. The import never drops a credential. The stack's compose file declares the set.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done, or already imported |
| 1 | Refused, nothing written |
| 2 | Partial. The same command with the same export continues it |

The import refuses a target whose database already holds tasks, an export taken with `--no-stop` unless `--rehearsal` is given, and a stack that is running.

## What a rehearsal switches off

With `--rehearsal`, the import switches off every loop and delivery path that can reach a person or another service, and prints each change.

In the written `config.toml`:

| Switch | What it stops |
|---|---|
| `talk.enabled = false` | the Talk poller or signaling stream, posts to Talk rooms, room provisioning |
| `email.enabled = false` | the IMAP poll, mail sends, the IMAP retention sweep |
| `sms.enabled = false`, `whatsapp.enabled = false` | SMS and WhatsApp sends, the Baileys bridge and its pairing, request drains |
| `sleep_cycle.enabled = false`, `channel_sleep_cycle.enabled = false` | the nightly memory passes, which call the model |
| `scheduler.heartbeat_check_interval = 0` | every user's `HEARTBEAT.md`: shell commands, URL probes and their alerts |
| `scheduler.tasks_file_poll_interval = 0` | `TASKS.md` files and briefing trigger files, which queue tasks |
| `scheduler.shared_file_check_interval = 0` | accepting and moving files shared with the bot on the Nextcloud |
| `scheduler.push_notification_sources = []` | the ntfy push when a long task finishes |
| `developer.worktree_reap_enabled = false` | the worktree reaper, which removes developer worktrees whose work has landed |
| `web.avatar_import_from_nextcloud = false` | avatar fetches from the Nextcloud |
| `[[default_briefings]]` dropped, each shared block (`[[briefings.shared_blocks]]`, or the older `[[briefing_shared_blocks]]`) `enabled = false` | briefings and shared blocks seeded from the config at start-up |

An interval of 0 turns those three scheduler checks off; it does not run them every tick.

In the imported database:

| Rows | Change | What it stops |
|---|---|---|
| `scheduled_jobs` | `auto_disabled_at` set on every row | CRON.md jobs; the CRON.md sync never writes that column |
| `scheduled_jobs`, `_module.*` rows | `enabled = 0` with `disabled_at` set | feeds polls, Garmin syncs and the money jobs; the module sync lifts the daemon's suspension after an hour but keeps a user's off switch |
| `briefing_configs`, `shared_block_configs` | `enabled = 0` | every briefing and shared block |
| `secrets` with `service = 'ntfy'` | deleted | ntfy pushes from heartbeats, job output, alerts and finished tasks |
| `tasks` that are `pending`, `locked`, `running` or `pending_confirmation` | `cancelled` | the old host's queue at the moment of the online export |

The credentials for every transport, for Google Workspace and for the forges are withheld: the Nextcloud app password, the email, SMS, WhatsApp and CalDAV credentials, the Google Workspace client secret, the Nextcloud OAuth client secret, and the GitLab and GitHub tokens. Each of their secrets files is written empty, including one `istota-stack setup` had already filled. The Baileys session is not copied either: the WhatsApp sidecar connects with whatever session it finds, whether or not `whatsapp.enabled` is set, and two connections on one session keep replacing each other. With those gone, the remaining start-up calls to the Nextcloud (user hydration, folder setup) cannot authenticate. Alerts from `doctor`, the loop watchdog and backups still go to each admin's alert route, which then reaches only the web bell.

Two paths stay open: a module job that a newer release adds arrives enabled, and so does a job added to a user's `CRON.md` after the export. A task run by hand uses that user's stored credentials; a Google Workspace token cannot refresh without the withheld client secret.

## Used by

- [How to move a bare-metal install to the stack](../how-to/install/move-from-bare-metal.md)
