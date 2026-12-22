# CLI reference

Istota provides three console scripts: `istota` (main CLI), `istota-scheduler` (daemon), and `istota-skill` (skill proxy client).

## istota

### Settings plans and snapshots

```bash
istota -c CONFIG snapshot [-o FILE] [--format toml|json|ansible] [--user USER] [--no-meta]
istota -c CONFIG snapshot --patch 'SOURCE=DEST' -o settings.toml
istota -c CONFIG apply -f PLAN --dry-run [--format json]
istota -c CONFIG apply -f PLAN [--user USER] [--prune] [--secrets-file PRIVATE_FILE] [--actor USER] [--input-format plan|role-vars]
istota -c CONFIG apply -f PLAN --prune --prune-secrets
istota apply -f PLAN --check --json
```

`--user` and `--patch` are repeatable on both commands. Snapshot defaults to TOML on stdout; file output is atomic and private. It exports settings without credential values or runtime history and refuses stored briefing definitions with embedded credentials. Diagnostics go to stderr. `--no-meta` removes the ownership-preserving snapshot metadata. `--format ansible` writes the JSON under an `istota_plan` key, a `group_vars` file for the [management role](../how-to/operate/manage-a-vm-with-ansible.md).

Apply exits 0 unchanged, 2 changed or would change, and 1 refused or failed. `--check` uses its own 0 valid / 1 invalid contract and `--json` envelope. `--continue-on-error` permits later independent users after a runtime failure. `--actor` names the group owner a plan's group briefings are written as, and is required for those writes. `--input-format role-vars` reads the management role's private variable envelope instead of a plan. `--backup N` retains configuration backups. See [declarative settings](../configuration/declarative-settings.md) for defaults, pruning, credentials, path patches and partial failure behavior.

### Task execution

```bash
istota task "prompt" -u USER                 # Queue a task for the daemon
istota task "prompt" -u USER -x              # Execute a task
istota task "prompt" -u USER --dry-run       # Show prompt without running
istota task "prompt" -u USER -t ROOM -x      # With conversation context
istota task "prompt" -u USER -x --source-type talk   # Fake a source type
istota task "prompt" -u USER -x --no-context         # Skip conversation context
```

Without `-x` the task is only created, and a running daemon picks it up. With no prompt argument it reads the prompt from stdin. `-u` defaults to `testuser`. The source type is `cli`, or `talk` when `-t` is given. `--dry-run` assembles and prints the prompt and creates no task row.

### Task management

```bash
istota list [-s STATUS] [-u USER] [-n N]     # List tasks (default limit 20)
istota show <task-id>                        # Task details
istota run [--once] [--briefings] [--dry-run]  # Process pending tasks
istota job run <user> <name> [--briefing]    # Queue a scheduled job (or briefing) now
```

`istota job run` queues the job as it is defined now and leaves its schedule alone; the daemon runs it. It exits 1 while another run of that job is queued or running, within five minutes of the last run, for a `_module.*` job, and for a `once` job waiting for approval.

### Network access for scheduled work

```bash
istota egress list USER [--json]                       # Each subject's state, entries, requests and refusals
istota egress grant USER SUBJECT HOST                  # Approve one exact host
istota egress grant USER SUBJECT skill:NAME            # Approve one external skill
istota egress grant USER SUBJECT open|public|mail --digest D  # Approve the job's text you read
istota egress revoke USER SUBJECT ENTRY                # Remove a stored entry
```

The operator's side of the Network access card on a job's or an assignment's page, and the one place another user's approvals can be changed. `SUBJECT` is `cron:<job>` or `assignment:<id>`. `list` prints each job's text with its digest, any character a browser or terminal would not draw spelled out as `\u{…}`, in the text and in the job's name. `open`, `public` and `mail` require that digest as `--digest` and approve only that text: a grant without one, or with a digest the job's text no longer has, is refused, and `public` is refused for a job whose `reach` is not `"public"`. `mail` lets a `cron:` job whose `send_mail` is `"policy"` send mail under the user's own Sending mail setting, and is refused for any other job (see [Mail a limited job sends](../features/scheduling.md#mail-a-limited-job-sends)). A granted `open`, `public` or `mail` prints the job's row. `--digest` beside a host or skill is refused. Granting an entry clears its refused row. `revoke` takes the entry as `list --json` prints it, `open:<digest>` included, and leaves a dismissed row so the job does not ask again. Exit 1 when the user has no such subject or the entry is refused. See [Network access](../features/scheduling.md#network-access) and [Where a task may send bytes](../architecture/egress.md).

### Usage and cost

```bash
istota usage                                 # Last 30 days, one total
istota usage --days 7                        # Window size in days
istota usage --since 2026-08-01 --until 2026-08-14   # Explicit window (--until inclusive)
istota usage --by day|user|model|source|brain|origin  # Group results
istota usage -u USER                         # Filter by user
istota usage --brain native                  # Filter by brain kind
istota usage --source talk                   # Filter by task source type
istota usage --model MODEL                   # Filter by model
istota usage --origin sleep_cycle            # Filter by where the call came from
istota usage --json                          # Machine-readable
```

Operator-facing: it runs from the operator's shell, so `--user` is a convenience filter rather than a boundary. Filters combine with any grouping.

A cost column shows the group's real charged cost and nothing else. A group whose rows are all plan-equivalents or catalog estimates renders as a bare `—`, and a mixed group shows the real figure alone — the other bases are never summed into it and never named beside it. `--json` still carries the whole `cost_by_basis` map. See [token usage and cost](../features/usage.md) for what each basis means and for `--origin`'s values.

### User management

```bash
istota user list                             # List configured users
istota user lookup --email ADDR               # Find user by email
istota user init USER [--init-memory]        # Initialize user workspace; --init-memory also writes USER.md
istota user status USER                      # User status and resources
istota user show --name USER_ID              # Dump the stored profile row as JSON
istota user remove --name USER_ID            # Delete a user_profiles row, with the user's avatars, WhatsApp binding, device tokens, quick note keys, secret links and their queued deliveries, location ingest tokens, Istota calendar events and feed token, shared sources, egress grants and refusals, every credential the user holds (their Istota sign-in, Google and Nextcloud OAuth tokens, mail accounts, stored secrets and the vault, wallet cards, push devices), scheduled jobs, briefing schedules, resources, every notification row they hold, and managed-field record. Ends their membership of every room and group (a group left with no enabled owner is flagged for an administrator, who is told in the bell); no room or message is deleted. Ends their web sessions, Nextcloud-only sign-ins included, and a running daemon stops running anything for them. What was theirs is archived rather than deleted, under `removed/<id>-<date>/` beside the database, outside every user's reach, and the command prints where: the profile row, resources and briefing schedules, knowledge facts and the memory audit, stored values, held mail (discarded first, so it can never be sent), their private SMS, WhatsApp and email rooms with their transcripts (the rooms are then deleted, so the next text from the same number starts a new, empty room), their files (`Users/<id>/`), their module databases (health, money, location, feeds, briefings), their signed-in browser profile, which the browser moves into `removed/` on its own volume, and their assignments (abandoned first) and tasks. Queued and parked tasks are cancelled and archived; a task still running is told to stop and is archived by the next run of the command. The memory search index is deleted. A step that could not finish (an unmounted workspace) is named, exits 2, and the same command run again resumes that archive
istota user ensure --name USER_ID [--managed | --seed] [--display-name NAME] [--tz TZ] [--language TAG] [--email ADDR ...] [--sms-number E164 | --clear-sms-number] [--whatsapp-number E164 | --clear-whatsapp | --reset-whatsapp-identity] [--whatsapp-bsuid BSUID] [--max-foreground-workers N] [--max-background-workers N] [--log-channel TOKEN] [--alerts-channel TOKEN] [--default-destination DESCRIPTOR] [--default-room TOKEN] [--route PURPOSE=DESCRIPTOR ...] [--disabled-skill NAME ...] [--disabled-module NAME ...] [--correspondent-scope NAME ... | --clear-correspondent-scopes] [--trusted-sender PATTERN ...] [--quiet-sender PATTERN ...] [--outbound-approval off|outside_threads|untrusted|all|""] [--answer-unknown-senders on|off|""] [--correspondent-user-md on|off|""] [--external-turn-display full|collapsed|hidden] [--briefing-email-html | --no-briefing-email-html] [--timezone-follow-location | --no-timezone-follow-location]
```

`istota user ensure` has no `-u`/`--user` flag — the user id comes from `--name` (required). `--tz` and `--timezone` are aliases. `--language` sets the language of Istota's own messages, a BCP 47 tag (`pl`, `pt-BR`); `''` goes back to English. See [Languages](../features/languages.md). `--email` takes a bare address and is repeatable (each pass replaces the stored list). Worker caps are `--max-foreground-workers` / `--max-background-workers`.

`--sms-number` binds one exact E.164 number to the user; `--clear-sms-number` removes it. The number gains authority to create tasks and answer the user's pending SMS confirmations, so assignment and number recycling are operator-controlled. See [SMS](../features/sms.md).

`--whatsapp-number` binds a bootstrap E.164 number for the WhatsApp surface, used for the first binding and as an outbound fallback; `--whatsapp-bsuid` enrolls the business-scoped user id explicitly, which is the only route for a WhatsApp user with a username and no reachable number. The two may be given together. `--reset-whatsapp-identity` clears the learned identity and keeps the number, `--clear-whatsapp` removes the binding. Changing the number discards the 24-hour service window along with everything else learned about the previous holder. See [WhatsApp](../features/whatsapp.md).


The former `--default-briefings` flags are retired and return a migration diagnostic. Manage All users delivery mutes in Briefings; use `istota briefings migrate` for existing defaults.

`--default-destination` sets the fallback delivery surface (`talk` | `email` | `ntfy` | `web` | `surface:channel` | comma list). `--route` is repeatable and sets a purpose-keyed override; `PURPOSE` is one of `reply`, `alert`, `log`, `briefing`, `notification`. See [per-user delivery routing](../configuration/per-user.md#delivery-routing).

`--managed` records the fields this call writes as set by provisioning: the web UI then refuses to edit them, and a field left out of a later `--managed` call is released. `--seed` writes a new user in full, but on an existing one only fills an empty SMS number or an unbound WhatsApp binding, and releases every managed field. The two cannot be combined. A call with neither flag leaves the managed set alone, so a hand-run `ensure` locks and unlocks nothing. `--default-room TOKEN` is the room a destination that names no room lands in, on web and Talk; an empty value clears it.

`--correspondent-scope NAME` (repeatable; replaces the list) sets what mail somebody else wrote may reach beyond the default, a skill name or `web`; `--clear-correspondent-scopes` goes back to the default. `files`, `memory`, `recall`, `memory_search` and `developer` are refused. See [what someone else's mail can reach](../features/email.md#what-someone-elses-mail-can-reach).

`--outbound-approval` sets this user's outbound email approval policy (`off` | `outside_threads` | `untrusted` | `all`); pass `""` to clear it and follow the install default, `[email] outbound_approval_default` (the floor when that is unset). `[email] outbound_approval_floor` is a minimum: a user value weaker than it has no effect. The user can also set it in Settings, Preferences, Sending mail. This is the supported way to set the policy for an existing user: the `[users.X] outbound_approval` TOML key seeds only a user with no profile row yet. See [the outbound approval gate](../features/email.md#the-outbound-approval-gate).

`--answer-unknown-senders` (`on` | `off`) sets whether a stranger's first mail to this user's plus-address runs without asking them; `""` clears it to follow `[email] answer_unknown_senders_default`. `--correspondent-user-md` (`on` | `off`) sets whether the user's `USER.md` and skill overlays load on a correspondent's turn; `""` clears it, which is on unless unknown senders are answered for this user. The user can set both in Settings, Preferences, Mail from other people. See [answering people you don't know](../features/email.md#answering-people-you-dont-know).

`--external-turn-display` controls how much of a turn that arrived from outside the room (an external contact's email) is shown inline in web chat: `full`, `collapsed` (default — sender and subject, expandable), or `hidden`. The turn itself always renders at every setting.

`--quiet-sender` is the counterpart to `--trusted-sender`: mail matching the pattern is filed without creating a task. `--briefing-email-html` selects HTML rather than plain-text briefing email. `--timezone-follow-location` opts into having the stored timezone updated when the location module sees you settle in a new one (off by default; see [location](../features/location.md)).

### Web login identities

```bash
istota auth list                             # Profiles and email identities, flags, last login
istota auth add USER --email ADDR [--create-user] [--send-invite | --print-link | --password-stdin]
istota auth set-password USER [--password-stdin]   # Prompts privately; no password argument
istota auth invite USER [--send | --print-link]    # Enrolment link (default: send)
istota auth reset USER [--send | --print-link]     # Password-reset link
istota auth sign-in-code USER                # Fresh code for the user's pending email sign-in
istota auth disable USER | enable USER       # Change login availability, revoke sessions
istota auth logout-all USER                  # Revoke every session for the identity
istota auth remove USER                      # Remove the login identity; keep profile and data
istota web login-code [--user USER]          # One-use code for the Mac app's local login (local_code installs)
```

Email login for the web UI, enabled by `[web] auth`. A sign-in code works only in the browser that asked for it. See [email login](../features/web-interface.md#email-login).

### Resources

```bash
istota resource ensure -u USER -t folder -p PATH [--name NAME] [--permissions read|readwrite] [--extras k=v | --extras-json '{…}'] [--extras-clear]
istota resource add    -u USER -t folder -p PATH         # one-shot add (fails if duplicate)
istota resource list   -u USER                          # List resources
```

Only `folder` is declarable (an out-of-workspace sandbox mount) after the Resources sunset. The retired types (`calendar`, `notes_folder`, `email_folder`, `feeds`, `money`, `monarch`, `moneyman`, `karakeep`, `overland`) are auto-cleaned at scheduler startup — feeds/money/location are modules, karakeep/monarch/overland/tumblr are connected services in the encrypted `secrets` table, and calendars are CalDAV-discovered. `todo_file`/`reminders_file` rows are **not** auto-cleaned, but nothing reads them any more: remove them by hand. Todo, reminders and notes briefing sources take an explicit `path`, with no convention-default filename.

### Briefings

`istota briefings` is the unified tree. Group definitions live in the framework DB and use `group list --group-id ID --actor USER` or `group save --group-id ID --actor USER --file definition.json --revision N`. Revision 0 creates a disabled draft; later saves require the current revision. The actor must be a current owner, or an admin for All users. See [group migration commands](../how-to/install/migrate-group-briefings.md) for `migrate report|import|review|cutover|rollback` and their required flags.

For personal briefings, schedule and delivery are framework-owned (`briefing_configs`); content (blocks and their sources) lives in the per-user briefings module DB.

```bash
# Every briefing name this user actually has, with block counts and the
# latest archived generation. The set is the effective one -- config defaults
# and disabled rows applied, plus block-backed names with no schedule.
istota briefings list -u USER

# Schedule + delivery
istota briefings schedule ensure -u USER --name NAME --cron CRON [--title TITLE] [--conversation-token TOKEN] [--output DESTINATION] [--disabled]
istota briefings schedule list   -u USER
istota briefings schedule delete -u USER --name NAME

# Content blocks
istota briefings blocks list    -u USER [--briefing NAME]
istota briefings blocks add     -u USER --briefing NAME --title TITLE [--directive TEXT] [--render-mode synthesis|structured] [--options '{…}'] [--sources '[…]']
istota briefings blocks set     -u USER --id BLOCK_ID [--title …] [--directive …] [--render-mode …] [--options '{…}' | --merge-options '{…}']
istota briefings blocks reorder -u USER --briefing NAME --ids 3,1,2
istota briefings blocks remove  -u USER --id BLOCK_ID

# A block's sources
istota briefings sources list   -u USER --block BLOCK_ID
istota briefings sources add    -u USER --block BLOCK_ID --kind rss|email|browse|markets|calendar|todos|reminders|notes|shared_block --config '{…}'
istota briefings sources set     -u USER --id SOURCE_ID [--config '{…}' | --merge-config '{…}'] [--enabled | --disabled]
istota briefings sources reorder -u USER --block BLOCK_ID --ids 3,1,2
istota briefings sources remove -u USER --id SOURCE_ID

# Module-owned shared blocks (global, admin)
istota briefings shared list
istota briefings shared ensure --name NAME --cron CRON [--title …] [--directive …] [--render-mode …] [--trusted | --no-trusted] [--enabled | --disabled] [--source-json '{"kind":"markets","config":{}}']
istota briefings shared run    --name NAME
istota briefings shared remove --name NAME

# Archive
istota briefings archive list -u USER [--briefing NAME] [--limit N]
istota briefings archive show -u USER --id ARCHIVE_ID [--blocks]
istota briefings archive read -u USER --id ARCHIVE_ID            # show it and mark it read
istota briefings archive mark-read -u USER (--all | --briefing NAME)
istota briefings archive delete -u USER --id ARCHIVE_ID --confirmed
```

`--output` is `talk` (the default), `email`, `ntfy`, a comma list, or a `surface:channel` descriptor; an output that includes `talk` needs `--conversation-token`. `--merge-options` and `--merge-config` merge a JSON patch over what is stored, keeping the other keys, and a `null` value deletes a key; `--options` and `--config` replace the whole value. `blocks add --sources` creates the block and its sources in one call, and writes nothing if any source is refused. `archive delete` without `--confirmed` only says what it would remove. `--source-json` is repeatable. `ensure` / `list` / `delete` are positional actions. There are no `-n`/`-c` short flags — use `--name` and `--cron` (`-c` is the global `--config`).

`istota briefing` (singular) still works as a deprecated shim for `istota briefings schedule` and prints a deprecation notice. Its `--component` / `--components-json` flags are gone — the boolean-component content model is retired, and content is authored as blocks (CLI above, a settings plan's `[[users.X.briefings.blocks]]`, or the web block editor).

### Secrets (encrypted store)

```bash
istota secret ensure -u USER --service SERVICE --key KEY --value VALUE   # or --value-stdin
istota secret list   -u USER                                             # service/key/last_accessed; values never printed
istota secret remove -u USER --service SERVICE --key KEY

istota secret export --user USER --out PATH
istota secret import --user USER PATH [--include-changed] [--keyfile PATH]
istota secret vault-new    -u USER --slug SLUG [--username USER] [--url URL] [--length N] [--no-symbols]
istota secret retire       -u USER --name NAME --yes
```

Only `-u`/`--user` has a short form. `--service`, `--key`, and `--value` are long-only (`-v` is the global verbose flag).

`ensure` and `remove` also accept a skill plugin's `plugin_*` service and the keys its manifest declares, while that plugin is loaded (see [giving a plugin its credentials](../plugins/installing.md#giving-a-plugin-its-credentials)). A settings plan's secrets take them the same way.

`--value-stdin` reads the value from stdin instead (the whole input, less one trailing line ending), so it is not on the command line, where other processes on the host can read it. The [Ansible management role](../how-to/operate/manage-a-vm-with-ansible.md) passes every user secret this way.


Export requires a terminal and prints a generated password once. Import prompts privately for the source passphrase, prints a preview, and imports new entries; `--include-changed` also replaces changed entries. Both use the same credential modules as Settings.

`vault-new` creates a generated credential in the encrypted table and prints its names, never its password. It requires a configured user and a unique slug; `--length` and `--no-symbols` set password requirements. It does not write a KeePass file. `retire` removes a generated credential and its grant; files it was exported to stay as they are.

### Ensure-CLI state contract

The four `* ensure` subcommands (`user`, `resource`, `briefings schedule`, `secret`), and `mail-account ensure`, share a uniform contract: each computes `created` / `updated` / `noop` honestly by comparing the requested fields against the existing row, writes only when state would change, and prints a final `STATE: created|updated|noop` line. A config manager can use it for change reporting (Ansible: `changed_when: "'STATE: noop' not in stdout"`).

Subsystem helpers that own the contract: `db.upsert_user_resource`, `credentials.store.upsert_secret`, `user_profiles.update_profile_with_status`, and `user_briefings.ensure_briefing`. Each returns `(thing, state)` (or just the state string) so the CLI is a thin printer.

`user ensure` writes one table those helpers do not cover: the WhatsApp binding is its own row, so the command compares it before and after and escalates a `noop` to `updated` when it moved. A WhatsApp-only change has to report `updated`, or a play keyed on `STATE:` suppresses the restarts and both processes carry on with a user set snapshotted before the enrollment.

### Email

```bash
istota email list [-n N]                     # List recent emails in the poll folder (default 20)
istota email poll                            # Poll for new emails
istota email test --to ADDR --subject TEXT --body TEXT   # Send a test email from the bot's address
```

`list` and `poll` exit 1 when `[email]` is not enabled. `test` requires all three flags.

### Connected mail accounts

```bash
istota mail-account list USER [--json]
istota mail-account ensure USER SLUG [--label …] [--permission read|read_send] [--imap-host H] [--imap-port N] [--imap-security tls|starttls] [--imap-username U] [--default-folder F] [--smtp-host H | --no-smtp] [--smtp-port N] [--smtp-security tls|starttls] [--[no-]smtp-same-login] [--smtp-username U] [--from-address A] [--from-name N] [--sent-folder F] [--[no-]enabled] [--rename-to SLUG]
istota mail-account set-password   USER SLUG (--imap | --smtp)      # password on stdin
istota mail-account clear-password USER SLUG (--imap | --smtp)
istota mail-account remove USER SLUG                                # with its passwords and pending drafts
istota mail-account test   USER SLUG                                # sign in to IMAP, and SMTP when it may send; sends nothing
```

The accounts a user connects in Settings > Connections, managed from the host. `ensure` creates or updates an account by slug, and options left off keep their value; `--rename-to` changes the slug and keeps the passwords. Passwords are read from stdin only, never from an argument. See [email](../features/email.md).

### WhatsApp

```bash
istota whatsapp pair                         # Baileys: link the number by scanning a QR code
istota whatsapp pair --reset                 # Baileys: move an unusable session aside first
istota whatsapp restore-session --list      # Baileys: list archived sessions, change nothing
istota whatsapp restore-session [--date TS] # Baileys: put an archived session back (daemon stopped)
istota whatsapp billing-status               # Cloud: read the billable circuit breaker
istota whatsapp billing-unblock              # Cloud: clear it, after checking Meta billing
```

`pair` belongs to the `baileys` adapter. It draws the QR code in the terminal, redrawing it each time WhatsApp rotates it, and returns when the session is ready. Recovering a session WhatsApp has unlinked takes `--reset`: the credential left on disk reads as a registered account, so the sidecar keeps trying to log in with it and no code is ever offered. The flag moves that directory to a timestamped sibling and pairs into a fresh one, deleting nothing. Both forms refuse to run while a bridge is listening on the socket, so stop the scheduler and any sidecar running as a unit of its own first. The two billing verbs belong to `whatsapp_cloud` and report nothing under Baileys, which has no per-message charge.

`billing-status` reads and prints; `billing-unblock` destroys the evidence row along with the block, which is why the two are separate. Both print the Meta message id in full — this is the private operator surface. See [WhatsApp](../features/whatsapp.md).

### Session logs

```bash
istota session list  [-u USER] [-t TASK_ID] [-n N]          # newest first; -n 0 lists all
istota session show  TARGET [--attempt N] [--no-thinking] [--full] [--max-chars N]
istota session tail  TARGET [--attempt N] [-n LINES] [--no-follow] [--interval SECONDS]
istota session stats [--days N]                              # count and size, split by user
```

The native brain's transcripts, one JSONL file per task attempt under `{db_path.parent}/logs/{user_id}/`. `TARGET` is a log's path or a bare task id, with `--attempt` choosing the attempt. `show` caps the rendered output at 200,000 characters unless given `--full` or `--max-chars 0`. `tail` prints the last records and follows the file until interrupted. A transcript holds the whole assembled prompt, so these are operator commands; a task reads its own finished transcripts through `istota-skill tasks transcript`.

### Calendar

```bash
istota calendar discover                     # Discover CalDAV calendars
istota calendar test URL [--test-write]      # Read today's events; --test-write also creates and deletes a test event
```

### TASKS.md

```bash
istota tasks-file poll [-u USER]             # Poll TASKS.md files
istota tasks-file status [-u USER] [-n N]    # Show file task status (default limit 20)
```

### Key-value store

Every `kv` subcommand takes a required `-u`/`--user`; the ones that address a single namespace also take it as a positional:

```bash
istota kv get NAMESPACE KEY -u USER          # Get value
istota kv set NAMESPACE KEY VALUE -u USER    # Set value (JSON)
istota kv set NAMESPACE KEY -u USER --value-file PATH   # Set from a file
istota kv list NAMESPACE -u USER             # List entries in a namespace
istota kv list NAMESPACE -u USER --keys-only # Keys and value sizes, no values
istota kv list NAMESPACE -u USER --max-value-chars 500   # Preview long values
istota kv delete NAMESPACE KEY -u USER       # Delete key
istota kv namespaces -u USER                 # List namespaces
istota kv shared-status -u USER              # Report whether this user may write shared KV
```

Add `--shared` to `get`/`set`/`list`/`delete`/`namespaces` to operate on the cross-user `shared_kv` store instead of the user's own. Reads are open to everyone; writes are admin-only and fail closed, which is what `shared-status` reports on. See [shared curated content](../features/briefings.md#shared-curated-content).

The skill proxy client also exposes set operations for membership-tracking patterns (seen IDs, processed hashes). These operate on a JSON-array value and avoid round-tripping large blobs:

```bash
istota-skill kv set-contains <ns> <key> <member> [<member>...]    # Check membership, batched
istota-skill kv set-size     <ns> <key>                       # Count members
istota-skill kv set-members  <ns> <key> [--limit N] [--offset N]  # Paginated slice
istota-skill kv set-add      <ns> <key> <member> [<member>...]    # Add members (deferred)
istota-skill kv set-remove   <ns> <key> <member> [<member>...]    # Remove members (deferred)
istota-skill kv set-trim     <ns> <key> --keep-newest N           # Cap the collection (deferred)
```

`set-contains` returns `{"contains": bool}` for one member and a per-member map for several, with a `batched` flag saying which; a run checking many items against a stored set costs one call rather than one each.

A value passed as a command argument is capped at 128 KiB by the kernel, not by the store — `execve` refuses a longer argument, so an oversized `kv set` fails before any code runs. Use `--value-file` for a large whole value, and the set operations above for a collection that grows.

The two `--value-file` flags differ in scope, because the two commands run as different principals. `istota kv set --value-file` reads any path you can read: it runs in your shell, as you. `istota-skill kv set --value-file` runs host-side on behalf of a task, so its path must resolve under that task's deferred directory, its user's own workspace, or the conversation's channel directory — the same subtrees the sandbox binds. Outside a task neither of those roots exists, so the skill form refuses every path; use the operator form there.

The skill form also takes `--group <id>` on every verb, set operations included, to reach a [group's](../features/groups.md) store. Values read that way come back fenced as untrusted content, and every refusal reads `not a member of group '<id>'`.

### Groups

The operator CLI and Groups web pages share the group management service. CLI writes use explicit operator authority and record `operator` as actor; refusals exit 1 with the reason on stderr.

```bash
istota group create ID --owner USER [--owner USER ...] [--kind LABEL] [--name "Display name"]
istota group update ID --revision N [--name "Display name"] [--kind LABEL]
istota group ensure-storage ID              # Retry directory seeding after restoring storage
istota group list [--all]                    # Include archived groups with --all
istota group show ID                         # Revision, metadata, members and membership history
istota group add-member ID USER --revision N [--role owner|member] [--acknowledge-history] [--replacement-owner USER]
istota group remove-member ID USER --revision N [--replacement-owner USER]
istota group archive ID --revision N --confirm
istota group kv-get ID NAMESPACE KEY         # Read the group's KV store, with written_by
istota group kv-list ID NAMESPACE            # List a namespace, e.g. _memory_audit
```

Creation requires at least one existing enabled owner. Use the current revision from `show` for mutations; adding a new member requires `--acknowledge-history`. Changing an existing member's role does not create a new membership period. The last enabled owner cannot leave other enabled members without a replacement appointed in the same operation; a disabled owner or member does not count. `--kind` is a display label; owners can manage the group through the web.

An id is lowercase letters, digits, `.`, `_` and `-`, 2 to 64 characters, starting with a letter or digit; `none` is reserved. There is no `delete`: membership is a history and an archived group's id is not reused. A failed storage seed does not undo creation; restore storage and run `ensure-storage`. See [groups](../features/groups.md).

### Web chat maintenance

```bash
istota chat backfill-history [-t TOKEN]      # Recover dormant rooms' transcripts from the Talk message cache
```

Without `-t`, it walks every Talk-origin room. Use it after binding existing Talk rooms into web chat, so their history is visible on the web surface rather than starting from the next message.

### Devboxes

```bash
istota devbox compose-file [--state-dir PATH] > compose.devbox.yml   # One devbox service per [devbox] users entry
```

Prints the stack's second compose file: a `devbox-<user>` service per user and the `daemon` service's mounts of each user's exec and credential socket volumes. It creates each user's repos directory first, and exits 1 naming the key when a socket directory or `repos_dir` is outside `/data`. `--state-dir` names the host directory bound at `/data`; with it each user's repos mount is a bind below that directory, and without it a `subpath` of the state volume. `istota-stack` passes it. See [Devboxes](stack.md#devboxes).

### Workspace

```bash
istota workspace localize --from /mnt/shared --to /data/workspace --scheduler-stopped \
    [--resume] [--dry-run] [--check] [--report PATH]                                    # Copy the mounted workspace
istota workspace localize-config [--workspace PATH] [--check]                           # Point config.toml at /data/workspace
istota workspace moved-note --from /mnt/shared [--remove]                               # MOVED.md in each user's Nextcloud bot folder
istota workspace reindex --forget-root /mnt/shared                                      # Rebuild the memory index on the new paths
```

The four steps of `istota-stack localize-workspace`, which runs them in order with the stack stopped. `localize` exits 0 copied, 1 refused, 2 copied with entries skipped, 3 stopped on an I/O error; `--check` only answers whether it would start, and `--resume` continues an earlier copy, keeping a destination file of the same size and modification time. `localize-config` keeps the old file as `config.toml.pre-localize`. `localize` refuses unless the config is in full integration with `--from` as its workspace, and without `--scheduler-stopped` unless it is a dry run or `--check`. `reindex` refuses an old root that contains the current workspace. `moved-note` refuses while the config still names `--from` as the workspace, and `--remove` takes the notes off again when going back; either exits 2 when a user's own `MOVED.md` was left in place or a user got no note. See [Moving to a local workspace](../how-to/install/move-to-a-local-workspace.md).

### Memory index

```bash
istota memory purge-program-output [--samples N]    # Count indexed skill and command output, delete nothing
istota memory purge-program-output --apply          # Delete it
```

Skill and command tasks (the feeds poll above all) run a program rather than the model, and their output is not indexed. Earlier releases indexed it as conversation memory. This finds those chunks two ways: by a task row that still exists and names a skill or a command, and by content, a first chunk that is the feeds poll's JSON with no surviving row saying a model wrote it. Output from other jobs older than task retention (seven days by default) matches neither and stays. It prints counts and a few chunk heads per way; check them before `--apply`. The database file keeps its size until a `VACUUM`, which needs the daemon stopped.

### Nextcloud

```bash
istota nextcloud capabilities                # Curated summary of what the server supports
istota nextcloud capabilities --raw          # Full /cloud/capabilities payload
istota nextcloud capabilities --check talk,sharing.public   # Exits non-zero if any is missing

istota nextcloud provision-rooms --user alice        # Ensure general/logs/alerts, seed the channel tokens
istota nextcloud provision-rooms --user alice --room general   # Only the named room(s); repeatable
istota nextcloud provision-rooms --user alice --no-seed        # Create the rooms, write nothing to the profile
istota nextcloud provision-rooms --user alice --reseed         # Re-point log_channel/alerts_channel at these rooms
istota nextcloud provision-rooms --user alice --json           # Machine-readable
istota nextcloud provision-rooms --user alice --adopt general=abc123  # Record an existing room and exit
```

The `--check` form is the deployment fit-check — usable in a shell or a heartbeat `shell-command`. See [Nextcloud](../features/nextcloud.md) for the feature names and for the full `istota-skill nextcloud` surface.

`provision-rooms` creates a user's default Talk rooms; the stack's entrypoint runs it for the first admin, and you run it for anyone else. It is idempotent and prints `STATE: created|updated|noop`. A channel room whose profile column is already set is left alone entirely, and a token is written only for a room the run actually made usable — so it can neither overwrite a pinned value nor re-enable an execution log you turned off. `--reseed` is the deliberate re-point, and overrides both rules.

Each room's token is remembered per user, so renaming a room does not make the next run create a second one under the old name (ISSUE-342). A run prefers the remembered token and only matches on the room's name when there is nothing remembered for it — the first provision, or a room whose conversation has since been deleted in Nextcloud.

A remembered room the user is no longer in is left alone, and the invite is retried only where this tool's own last invite for that room is recorded as having failed (ISSUE-408). A bot-only room does not settle that on its own: it is equally what a failed invite leaves behind and what a user leaves by walking out of their own `general`, so the record decides rather than the participant list. Either way the room is reported `user not a member`, so a room nobody can read is still visible in the output rather than passing as `existing`.

Records written before that outcome was stored carry no failure and are never retried. If such a room really was stranded by an invite that failed before the upgrade, drop its remembered token and the next run falls back to matching by name, which adopts the room and retries the invite:

```bash
istota kv delete _provisioned_rooms general --user alice
```

A retry that does fail still prints `invite FAILED`, and a warning on stderr names the rooms.

`--adopt NAME=TOKEN` writes that record by hand and exits without contacting Talk. It exists for an install that already carries a duplicate from before the record existed: the room you kept no longer answers to its old name, so nothing else can point the record at it. Repeatable. A wrong token costs nothing beyond a fall back to name matching on the next run.

### Bot icon

```bash
istota bot-icon set path/to/icon.png         # Store it as the deployment's bot icon
istota bot-icon clear                        # Remove it; the UI reverts to the initial chip
istota bot-icon show                         # mime, byte size, content hash, updated_at
```

The headless counterpart to the Bot icon card at the foot of `/admin`. The file is decoded, centre-cropped to a 192px square and re-encoded as WebP by the same code an upload takes, so a JPEG, PNG, WebP, GIF or HEIC all work and nothing of the original's metadata is stored.

Idempotent by the content hash of what is stored, printing `STATE: created|updated|noop`, so a config manager can call it on every run without reporting a change. Setting the same file twice does not rewrite the row.

`[web] max_avatar_kb` bounds the file, except that `0` — which switches both web upload endpoints off, the admin one included — falls back to the shipped default here: that setting is about an unauthenticated network body, and this reads a local file as the operator. So `0` is the way to leave the icon settable by a deploy and by nobody else.

A database that predates the `bot_avatar` table is a named refusal and exit 1, not a traceback — the play runs before the migrations on exactly one ordering, and `Error: … Run `istota init`` is what an operator can act on.

The icon is separate from the bot account's Nextcloud profile picture and cannot change it (the daemon holds an app password, and Nextcloud's avatar route is session-and-CSRF-guarded). Set that one in Nextcloud if you want the two to match.

### Experimental features

```bash
istota experimental list                     # List known feature flags with on/off status
```

### Money

Accounting operations are reachable as `istota money <op> …`. Operational commands are forwarded verbatim to the money engine (resolve the user with `-u USER`):

```bash
istota money list -u USER                     # list transactions in a ledger
istota money check -u USER                    # bean-check a ledger
istota money balances -u USER                 # account balances
istota money query -u USER "<bql>"            # run a BQL query
istota money report -u USER                   # financial report
istota money add-transaction -u USER ...      # append a transaction
istota money edit-transaction -u USER ...     # edit a transaction in place by id
istota money backfill-ids -u USER             # backfill stable transaction ids
istota money rename-account -u USER OLD NEW   # rename an account in a ledger and every money store (--merge, --all-ledgers, --dry-run)
istota money import-csv -u USER ...           # import transactions from CSV
istota money sync-monarch -u USER             # sync from Monarch Money (auto-matches payments to open invoices)
istota money debug-monarch -u USER            # health-check Monarch credentials
istota money run-scheduled -u USER            # periodic sync + invoice scheduler
istota money users                            # users visible to the money CLI
istota money invoice -u USER <generate|list|paid|unpaid|create|void|record-void|match|matches|review> ...
istota money work -u USER <list|add|update|remove|export|migrate|backfill-ids> ...
istota money portfolio -u USER <import|snapshots|summary|history|diff|symbol|delete-snapshot|accounts|classifications|classify|autoclass|unclassify> ...
istota money lots -u USER                     # tax lots (experimental: money_tax)
istota money wash-sales -u USER               # wash sales (experimental: money_wash_sales)
```

`lots` and `wash-sales` are behind operator feature flags — see [experimental features](../EXPERIMENTAL.md).

Config-management subcommands manage the per-user money DB config:

```bash
istota money config  <show|import|export|diff> ...
istota money client  <add|update|remove|list> ...
istota money company <add|update|ensure|remove|list> ...
istota money service <add|update|remove|list> ...
istota money tax     <set|rates|schedule|pattern|accounts> ...   # rates and schedule: set|remove|list; pattern: add|remove|list; accounts [--year]
istota money monarch <profile|account-map|category-map|tag-filter> ...
istota money monarch switch-to-store -u USER [--cutover YYYY-MM-DD] [--household LEDGER] [--dry-run]
istota money monarch backfill -u USER --since YYYY-MM-DD [--until YYYY-MM-DD]
istota money rules   <list|add|update|remove|test|preview|coverage> ...
istota money categories <list|add|update|archive|delete|import-accounts> ...
istota money categories convert-monarch -u USER [--check PLAN.json | --apply PLAN.json | --revert]
istota money tags    <list|add|update|archive|remove> ...
istota money ledgers <list|add|order|archive|unarchive|tax|transfers> ...   # transfers --name N --show|--hide: transfers on the Transactions page
istota money ledger-routes   <list|set> ...               # what each ledger takes from imports
istota money import-accounts <list|add|update|remove> ... # an export's accounts, per ledger
istota money import-file -u USER PATH [--source S] [--account NAME] [--map ACCOUNT=Assets:...] [--dry-run] [--yes]
istota money review  <list|accept> ...
```

`import-file` stages a Fidelity Full View export, a standard CSV, an OFX or QFX statement, or a CSV or XLSX file whose layout is saved, and prints its preview; nothing is imported without `--yes`. `--account` names the account a converted statement is for when the file names none. It calls no model, so any other statement is refused. See [Fidelity Full View import](../features/money.md#fidelity-full-view-import) and [Converting other statements](../features/money.md#converting-other-statements).

`tax accounts` prints the tax ledger's Income and Expenses accounts for the year, which SE pattern counts each, and the accounts with postings that none counts, as Settings → Taxes shows them.

`categories convert-monarch` prints a proposal for turning the Monarch-category rules into categories; `--check` runs the checks over an edited proposal, `--apply` applies it, and `--revert` puts the rules back. `monarch switch-to-store` moves the Monarch sync into the transaction store, one way; `--dry-run` prints the plan and every failed check. `monarch backfill` then fetches older history month by month and resumes where a stopped run left off. See [Monarch into the store](../features/money.md#monarch-into-the-store).

`tax set` takes `--state CA` (or `--state ""` for no state tax) alongside `--filing-status` and `--tax-year`. `--filing-status` is one of `single`, `mfj` (married filing jointly), `mfs` (married filing separately) or `hoh` (head of household), here and on `tax schedule set|remove`.

The safe-harbor inputs are last year's figures: `--prior-year-federal-tax`, `--prior-year-state-tax`, `--prior-year-agi` and `--prior-year-state-agi`. Over $150,000 of last year's AGI ($75,000 married filing separately), the federal safe harbor is 110% of last year's tax rather than 100%; with no AGI entered the estimate assumes 110%. `--prior-year-state-agi` is last year's state AGI, read only for a state whose own rule measures its threshold on state AGI (California, Iowa, Kentucky); unset, federal AGI stands in. `--clear-prior-year-agi` and `--clear-prior-year-state-agi` forget either figure.

```bash
istota money tax set -u USER --filing-status hoh --state CA \
    --prior-year-state-tax 6200 --prior-year-state-agi 140000
```

The W-2 flags are your own: `--w2-income` (box 1), `--w2-ss-wages` (box 3; unset means the same as box 1, and `--clear-w2-ss-wages` returns it to that), `--w2-federal-withholding`, `--w2-state-withholding` and `--w2-months` (1 to 12). Each has a `--spouse-` twin for your spouse's W-2, and `--spouse-se-income-ytd` is your spouse's own net self-employment income. Your self-employment income always comes from the ledger, so it has no flag. The spouse's figures count only when filing jointly, and are kept on any other status.

```bash
istota money tax set -u USER --w2-income 90000 --w2-ss-wages 85000 \
    --spouse-w2-income 60000 --spouse-se-income-ytd 12000
```

In a file for `config import` or from `config export`, the same figures are three tables. `[tax.w2]` is always your own W-2, whatever the filing status.

```toml
[tax.w2]
income = 90000
ss_wages = 85000          # optional; absent means the same as income
federal_withholding = 12000
state_withholding = 4000
months = 12

[tax.spouse.w2]           # the same keys as [tax.w2]
income = 60000

[tax.spouse.se]
income_ytd = 12000
```

`tax rates` carries the payroll scalars, which really are year-keyed and the same for every filing status:

```bash
istota money tax rates set -u USER --year 2026 --ss-wage-base 184500
```

Brackets and standard deductions moved to `tax schedule`, keyed on the three dimensions they actually have. The old `--ca-brackets-json` / `--ca-standard-deduction` flags on `tax rates` are gone; they were filing-status-agnostic, so an override entered while filing jointly silently continued to apply after switching to single.

```bash
istota money tax schedule set -u USER --year 2026 --jurisdiction NY \
    --filing-status mfj --standard-deduction 16050 \
    --brackets-json '[[0, 0.04], [100000, 0.06]]'
istota money tax schedule remove -u USER --year 2026 --jurisdiction NY --filing-status mfj
istota money tax schedule list -u USER
```

`remove` reverts both fields to the bundled figures. An omitted flag on `set` leaves that field alone; `--brackets-json null` reverts just the brackets.

`istota money tax set --state` is validated against the jurisdiction registry — a typo'd code would otherwise store fine and resolve to nothing forever.

`rules` is the operator surface over the transaction rules every importer classifies with, the table the three `monarch` map groups are dict views of. `add` and `update` take repeatable `--when FIELD:OP:VALUE` conditions and `--then TYPE[:ARG]` actions, for example `--when description:contains:GITHUB --then "category:Business › Software" --then tags:business --then rename:GitHub`. `--source` is required on `add` (`''` is any source, so it has to be typed), and `--ledger` and `--source` on `test`. On `update`, `--when` replaces every condition and `--then` every action. `--then split:PART|PART...` splits every transaction the rule matches: a PART is `50%`, `40.00` or `rest`, then optional `;category=LABEL` (or an id), `;tags=A,B` and `;skip=LEDGER,...`, with exactly one `rest`, as in `--then "split:50%;tags=business|rest"`. A split rule is always firm, so `--hint` beside one is refused. A malformed clause is refused naming it by position (`--then 2: ...`, `--then 2, part 1: ...` for a split's part), and an ambiguous category label lists the ids it could mean. `test` classifies and books a transaction given on the command line and prints the classification, the accounts and the trace, importing nothing, plus `shares`, each ledger's postings as an import would book it there (figured on -100.00 when `--amount` is not given); it refuses before the rules migration has run. `preview` takes `--source` and `--when` clauses and prints how many stored rows they match (from `--since` when given), with one page of examples that `--limit` and `--offset` move through; the settings page's live preview reads only the newest 500 rows and says it sampled. `coverage` (`--field`, `--limit`, `--profile`) prints the source values recent Monarch syncs carried and what each posted to, as the settings page does. `categories list|add|update|archive|delete|import-accounts` and `tags list|add|update|archive|remove` manage what rules classify into and the tags they write; a delete of a category or tag a rule still uses is refused with the rule ids. Hard errors exit 2, matching every other verb in this CLI. See [Money](../features/money.md#transaction-rules) and [Splitting a transaction](../features/money.md#splitting-a-transaction).

### Interactive REPL

```bash
istota repl [-u USER] [-t TOKEN] [--workspace cwd|standard|PATH] [--model ALIAS] [--effort LEVEL]
```

A streamed, full-stack terminal assistant. Each line becomes a `source_type="repl"` task with `output_target="stream"`, run inline (no daemon needed); `task_events` stream back to the terminal. Without `-t` the session mints a token of its own; a `-t` token may hold only letters, digits, `-` and `_`, and the REPL exits on any other. `--workspace` selects the working directory: `cwd` (default), `standard` (the per-user temp dir the daemon sandboxes), or an explicit path. On the Claude Code brains a repository's own `CLAUDE.md` and `.claude/` settings in that directory are not loaded; ask for the file to be read if you want its conventions applied. `!stop` and `!confirm` (with `!yes`, `!no` and the other aliases) run as [commands](commands.md) with the same checks as on the other surfaces; every other `!` line is a prompt. `/help` lists the session's own `/` commands.

### Setup, serve and update

```bash
istota setup --vm-dir DIR [--hostname HOST] [--ingress local|proxied|direct] \
    [--storage local|host-folder] [--nextcloud-url URL [--workspace mount|local]] \
    [--yes] [--force] ...                       # The stack's wizard, run by `istota-stack setup`
istota setup --web [--force] --vm-dir DIR [--local]   # The same questions in a browser, run by `istota-stack setup --web`
istota setup --snapshot DIR | --restore DIR --vm-dir DIR   # A browser re-run's rollback copy, taken and put back by `istota-stack`
istota setup --desktop-app --vm-dir DIR      # Make an existing local install the Mac app's, run by `istota-stack setup --desktop-app`
istota serve [--host HOST] [--port N] [--env-file PATH]   # Scheduler loop + web server in one process
```

On the stack, `istota-stack setup` runs `istota setup --vm-dir` inside the image; it writes `config.toml`, the admins file, the master key and, in the `--vm-dir`, the stack's `.env`, `host.env` and `secrets/`. `istota setup --help` lists every flag. In the image, `--workspace mount|local` says where the workspace lives when `--nextcloud-url` is given (default `mount`, the rclone mount); `--storage host-folder` is the local VM's shared folder and is kept on a re-run without the flag. A `--force` re-run starts from what the stack's files say: every question defaults to the current answer, a credential prompt says Enter keeps the current one, and `--yes` with no flags writes the same files again. It backs up `config.toml` to `config.toml.bak.<time>` first, keeping the newest ten, and refuses a config it could not write back (a `[brain] kind` other than `claude_code` or `native`, a compose profile setup does not know). `--web` serves the setup page instead of asking in the terminal, over HTTPS on a one-use code, or plain HTTP on port 8080 inside the container with `--local`. It refuses when a config already exists, unless `--force` is given, which makes it the re-run page, filled in from the current files; then it refuses when there is no config, when the config does not parse, or when the user is not one id both in the admins file and with a `[users.<id>]` block. `--snapshot DIR` copies `config.toml`, `managed.json` and the secret files aside, and `--restore DIR` puts them back and removes the copy; `istota-stack setup --web --force` runs both. `--desktop-app` changes an install that already exists and takes no `--web` or `--force`: it refuses unless `host.env` says `INGRESS=local` and a `config.toml` exists, then sets `ISTOTA_DESKTOP_APP` in `host.env`, the local session-cookie setting in `.env`, and adds `local_code` to `[web] auth`. Outside the image (which sets `ISTOTA_SETUP_SHAPE=container`) and without `--vm-dir`, it refuses and writes nothing: the standalone install it used to set up was removed, and a Mac takes the [local install](../how-to/install/install-on-a-mac-from-the-command-line.md).

`istota serve` runs the scheduler loop and web server in one process (default bind `127.0.0.1`, port from `[web]`). It is the development loop on a Mac checkout; see [development setup](../development/setup.md). There is no `istota update`: the stack is updated with `istota-stack update`.

### Database

```bash
istota init                                  # Initialize database
istota init --check-schema                   # Exit 3 when a newer release migrated it; writes nothing
istota init --relocate-rooms --scheduler-stopped   # Offline room-identity relocation; stop every writer first
```

`istota init` exits 3, writing nothing, when the database was migrated by a newer release; `istota-stack rollback` asks this before it switches. `--relocate-rooms` is the offline step in [How to upgrade from an old release](../how-to/operate/upgrade-from-an-old-release.md#if-rooms-still-have-their-old-identities).

### Doctor

```bash
istota doctor                                # Every check against the loaded config
istota doctor --json                         # Machine-readable; statuses are lowercase
istota doctor --only PREFIX                  # Only checks whose name starts with PREFIX (repeatable)
istota doctor --scope image|deployment       # Only facts about the image, or about the install
istota doctor --deep                         # Include checks that start a sandbox namespace
istota doctor --live                         # Include checks that call the model (billed)
istota doctor --live --only runtime.model_execution   # Only the model call, after changing a model or key
```

Each result is `ok`, `warn`, `fail` or `skip`, with a remedy on everything that is not `ok`. It exits 1 on any failure and 0 otherwise. Every check is listed in [Doctor checks](doctor-checks.md).

### Claude CLI credentials

```bash
istota cli-auth sync-credentials-file        # Make ~/.claude/.credentials.json agree with [brain.claude_code] auth
```

The one writer of the `claude` CLI's credentials file, which the container's entrypoint runs at start. It resolves the mode as the daemon does: under `"subscription"` with a token it writes the file `0600`, otherwise it removes it. It prints what it did and the mode, never the token, and exits 1 when the file cannot be written. See `auth` under [`[brain.claude_code]`](../configuration/reference.md#brainclaude_code).

### Push notifications

```bash
istota push test --user USER [--message TEXT]   # A test alert to each of the user's registered iOS devices
istota push keygen [--force]                    # Write the private push signing key to [push] signing_key_path
istota push import-key [--force] < signing.pem  # Write a saved private push signing key, read from stdin
```

`push test` exits 1 when `[push]` is disabled, the user has no registered device, or a send fails. See [push notifications](../features/notifications.md#push-notifications).

`push keygen` writes a new Ed25519 key to `signing_key_path` (mode 0600, its directory created 0700 if missing) and the public half to `<signing_key_path>.pub` (0644), and prints the key ID. It never prints the key. It exits 1 when `signing_key_path` is not set or a key already exists there. `--force` replaces the key, and every enrolled device then has to enroll again before it shows private previews. Startup never creates or replaces the key. `push import-key` writes a key you already have, such as one restored from a backup: it reads an unencrypted PKCS8 PEM Ed25519 key from stdin (never from a terminal or a path), refuses anything else with nothing written, and writes the key and its public half as `keygen` does, with the same `--force` rule and output. On the stack the daemon container mounts the config directory read-only, so neither can write there and both say so; run `istota-stack push-key create` or `istota-stack push-key import` on the VM instead, which runs them in a one-shot container with the config directory open. Where the management role manages the stack, its `istota_push` task creates a missing key (`ansible/README.md`). See [private push v1](private-push-v1.md).

### Config plans

```bash
istota apply -f PLAN [--dry-run] [--backup N]   # Make config.toml what the plan's [config] says
istota apply -f PLAN --check [--json]           # Validate the plan only; read no config
```

`istota apply` exits 0 when nothing changed, 2 when it changed `config.toml`, and 1 when it refused. A plan is TOML, or JSON when its name ends in `.json`; `-f -` reads it from stdin. `--dry-run` prints the diff and the exit code it would take. `--backup N` keeps the replaced file as `config.toml.bak.<UTC time>` and the newest N of those. On the stack it runs through `istota-stack apply`, which opens the config directory for it and restarts the stack on exit 2.

```bash
istota config-request take --out DIR         # Claim the oldest pending web config request
istota config-request mark --id N --status building
istota config-request finish --id N --status applied|unchanged|refused|failed --output-file PATH
```

The host half of the [web config editor](../configuration/web-editor.md). `istota-stack config-apply` runs these; you do not.

### Migrations into the stack

The first three run in a one-shot container with the stack down, started by `istota-stack import-bare-metal`, `istota-stack restore` and `istota-stack import-standalone`; you do not run them by hand.

```bash
istota migrate import-bare-metal ...                     # an old bare-metal install; see Migrating a bare-metal install
istota migrate restore-workspace [--date YYYY-MM-DD] [--force]   # the local VM's restore, master key on stdin
istota migrate import-standalone --source DIR --hostname HOST [--dry-run]   # a staged standalone install, istota.env on stdin
```

The other two you run yourself:

```bash
istota migrate workspace-paths [--map OLD=NEW] [--old-home DIR] [--dry-run]   # rewrite old host paths in users' bot directories
istota migrate role-vars --old-vars FILE -o FILE [--config FILE] [--host-env FILE] [--stack-env FILE] [--rclone-conf FILE]
istota migrate role-vars --host-env FILE [--stack-env FILE] -o FILE|-   # the deployment variables alone
```

`workspace-paths` runs on the stack through the `istota` wrapper. `role-vars` is for an estate using the optional management role. With `--old-vars` it is the move from the old bare-metal role: it runs from a checkout and writes the new role's variables (credentials included, 0600) from the old role's decrypted variables and the migrated VM's files. Without `--old-vars` it prints only the deployment variables a VM's `host.env` and `.env` hold, which have no credentials, so `-o -` writes them to stdout; `ansible/README.md` uses it to compare a VM with its inventory.

`restore-workspace` puts back the master key, `config.toml`, the admins file, the `.env` and `host.env` copies and the databases from the workspace's `Backups/`, refusing before it writes anything when a check fails. `import-standalone` writes a stack config from the standalone one, moves every `istota.env` credential into the secrets files, restores the databases and rebases their stored paths. Both exit 0 when done, 1 when refused with nothing written, 2 when partial. See [Local install](../how-to/operate/back-up-and-restore-a-mac-install.md#restore).

## istota-scheduler

```bash
istota-scheduler                             # One pass: poll and process pending tasks, then exit
istota-scheduler -c PATH                     # Explicit config file
istota-scheduler -d                          # Run as daemon (continuous loop)
istota-scheduler -v                          # Verbose logging
istota-scheduler --max-tasks N               # Limit tasks in a single pass
istota-scheduler --dry-run                   # A single pass without executing tasks
```

`--max-tasks` and `--dry-run` apply to the single pass only; with `-d`, `--dry-run` is ignored with a warning. The daemon exits 1 when another daemon already runs or the sandbox cannot be built.

## istota-skill

The skill proxy client. When `ISTOTA_SKILL_PROXY_SOCK` is set it sends the call to the skill proxy's Unix socket, and the skill runs host-side. Otherwise it runs the skill module directly, which is for unsandboxed callers (a CRON.md `command:` job, a heartbeat `shell-command`, an operator shell); inside the sandbox that path is refused, since the databases are not there.

```bash
istota-skill calendar list --date 2025-01-26
istota-skill email send --to user@example.com --subject "Hello"
istota-skill markets quote AAPL
```

Tasks on every brain use it inside the sandbox to invoke skill CLIs with credentials injected server-side.

`calendar list` (alias `agenda`) takes one window: `--date today|tomorrow|YYYY-MM-DD` (the default is today), `--week` (seven days from today), or `--start DATE [--end DATE]`. `--start` and `--end` take the same values as `--date`; `--end` is inclusive, and `--start` alone is that one day. A range is limited to 400 days, and longer is refused as `range_too_long` rather than cut short. Pass `--tz` with any of them so day boundaries fall in the user's timezone. Recurring feed events are expanded up to 2,000 occurrences per request, on a range too; past that the answer says `"truncated": true`.

## istota-stack on the VM

`host/provision.sh` installs `istota-stack`, the VM's one command for the stack. Run it as root. It works on `/srv/app/istota` and runs the compose file from the deployed checkout, `/srv/app/istota/src`.

```bash
istota-stack update                          # the newest signed release (vX.Y.Z); nothing when already on it or a later commit
istota-stack update TAG                      # verify a signed release tag, build it, switch to it
istota-stack update --unsigned TAG           # any tag, without the signature check, for this run
istota-stack update --unsigned latest        # the tip of main, recorded as main-<12 hex>
istota-stack update TAG --bundle FILE        # the same signed release, its tag from a bundle, no fetch from origin
istota-stack update TAG --images DIR [--bundle FILE]   # the same signed release, its images loaded from a signed archive, not built
istota-stack trust-signer [--force] KEY      # print the key's fingerprint and make it the release key; --force for a retired key
istota-stack release-key [--json]            # the release key, its fingerprint, the last rotation followed, the retired keys
istota-stack local-layers                    # build Claude Code and Chrome on a release's loaded images
istota-stack local-layers --status           # one JSON line per layer: absent, building, ready or failed
istota-stack latest-tag                      # the name `update --unsigned latest` would install; changes nothing
istota-stack browser-grant-addresses         # print what the browser's [private_hosts] grants resolve to, for the firewall
istota-stack rollback                        # back to the previous tag, if its image can run the database
istota-stack setup [istota setup flags]      # the terminal wizard (first install, or --force to change it)
istota-stack setup --desktop-app             # make a local install moved into the Mac app the app's
istota-stack setup --web [--local]           # the first setup in a browser: an address and a one-use code
istota-stack setup --web --force [--local]   # change a configured stack in a browser; the stack stops meanwhile
istota-stack setup-code                      # print the address and code of a setup --web in progress
istota-stack setup-cancel                    # end a setup --web in progress; a re-run puts the old setup back
istota-stack apply PLAN [--secrets-file FILE] [--no-restart] [--dry-run] [--backup N]   # `istota apply` a plan; restarts the stack on a change
istota-stack config-apply                    # apply what the web config editor requested
istota-stack check-image                     # exit 2 when the image lacks what config.toml needs
istota-stack plugins sync [--force] [--no-restart]   # install the skill plugin wheels in plugins/src/ and restart onto them
istota-stack plugins status                  # each wheel in plugins/src/, synced or not synced
istota-stack put-files [--dry-run]           # write secrets/ and config/admins from JSON on stdin, as uid 10001
istota-stack push-key create|import [--force]   # the private push signing key, new or from stdin; prints its key ID
istota-stack up | down                       # start or stop the stack (istota-stack.service)
istota-stack hold [on|off]                   # whether the containers are held off the network, or put the hold on or lift it
istota-stack exec CMD...                     # run a command in the daemon container as uid 10001
istota-stack compose ARGS...                 # docker compose with this stack's files and settings
istota-stack host-env KEY | KEY=VALUE...     # print one host.env value, or set some
istota-stack localize-workspace [--copy-only] [--resume] [--dry-run] [--no-note] [--accept-skipped]
                                             # move a mounted workspace onto local storage, offline
istota-stack import-bare-metal DIR [args]    # import a bare-metal export, stack down
istota-stack restore [--date YYYY-MM-DD] [--force] [--hold]   # key on stdin; config and databases from the workspace's backups
istota-stack import-standalone DIR --hostname HOST [--dry-run]   # a standalone install the Mac staged, istota.env on stdin
istota-stack retire-bare-metal --namespace NS [--dry-run]       # remove what the old Ansible role installed
istota-stack reclaim [--apply NAME...]   # list what the stack left on this disk, or remove the named items
istota-stack logs [--since DURATION]     # the containers' logs and istota's journal, redacted (default 24h)
istota-stack stage [--daemon] PATH | unstage PATH   # hand a file from the Mac to a verb (used by the Mac's istota-stack)
istota-stack help
```

`update` refuses a branch, a bare commit, a lightweight or unsigned tag, and a signature the release key in `allowed_signers` does not accept; `--unsigned` drops only the signature checks. `--bundle` takes the one tag from a git bundle (the Mac app's release) instead of fetching from origin, never over a tag the checkout already has, and is refused with `--unsigned`. `--images DIR` loads `images-TAG.tar` from DIR in place of a build, after checking `images-TAG.json`: its signature in the `istota-images` namespace against `allowed_signers`, the tag and the archive's SHA-256 it names, and the ID of every image the load reports. A refused archive changes nothing, and images a refused load replaced are put back. It is also refused with `--unsigned`. Once the stack is up on those images it runs `local-layers`, which builds what no release may carry: Claude Code as `istota:TAG-cc`, which `.env`'s `ISTOTA_IMAGE` then makes daemon and web run, and Google Chrome as `istota-browser:TAG`, the browser Dockerfile's `chrome` stage on the archive's `istota-browser-base:TAG`. `host.env`'s `ISTOTA_LOCAL_LAYERS` picks which; a Claude Code layer that is no longer wanted is removed, and a layer that fails leaves the stack on the release's own image and is tried again on the next run. A Chrome layer built for an older stable release than Google's current one is built again; when Google cannot be asked, the existing layer is kept. An update changes `allowed_signers` only to follow a release key rotation the tag carries, signed by the key the machine holds and by its successor, and only once the tag verifies against the new key; it writes the new key into `host.env` and a line into `release-key-history` first. `update --unsigned` and `rollback` never follow one. `trust-signer` is the way to change the key by hand: it writes `RELEASE_SIGNING_KEY` in `host.env`, the history line and `allowed_signers`, and refuses a key the history retired unless given `--force`. `release-key` prints `key=`, `fingerprint=`, `sequence=` and one `retired=` line per retired fingerprint, or one JSON object with `--json`. See [Release key rotation](../deployment/security.md#release-key-rotation). A failed build leaves the previous tag running. `rollback` asks the previous image whether it can run the database first, and returns to a signed tag without checking its signature again when the ref still names the tag object `update` recorded (`ISTOTA_PREVIOUS_TAG_OBJECT`); a ref that moved is refused with 65. Both reprovision the host when the release changed what `provision.sh` installs.

Every verb that writes (`update`, `rollback`, `setup`, `apply`, `put-files`, `import-bare-metal`, `restore`, `import-standalone`, `retire-bare-metal`, `localize-workspace`, `up`, `down`, `host-env KEY=VALUE`, `hold on|off`, `trust-signer`, `push-key`, `local-layers`, `plugins sync`, `reclaim --apply`) takes one lock; `local-layers --status`, `plugins status`, `hold` and `reclaim` with no arguments take none. A second one waits up to ten minutes, then names the verb holding it. `systemctl stop istota-stack` allows eleven, so it reaches that message. `setup --web` never waits, and `config-apply` exits quietly when another verb holds the lock. `setup-cancel` takes no lock, since the setup it ends holds it. `browser-grant-addresses`, `logs` and `release-key` take none either.

`hold on` keeps the stack's containers off every network outside their own, across reboots, until `hold off`; `hold` with no argument says whether it is on. Either change restarts a running stack onto it. `restore --hold` puts the hold on before it restores, so a restored stack cannot poll mail or send messages until you lift it. See [What `hold` blocks](#what-hold-blocks).

`apply --no-restart` writes the change and records the restart as owed instead of taking it; the next `apply` without the flag restarts once for both. That is how a play that changes the config and then the user settings restarts the stack only once. `--secrets-file` passes a private sidecar with the plan's credentials (see [settings plans](../configuration/declarative-settings.md)).

`setup --force` and `setup --web --force` first copy `.env`, `host.env` and `rclone.conf` into `/srv/app/istota/backups/setup-<time>/`, keeping the newest ten. `setup --web --force` then copies the config and the secrets aside, pauses the browser watchdog timer and stops the stack before it prints the address. A finished run installs the new files and starts the stack and the timer again. A run that does not finish (Ctrl-C, `setup-cancel`, an idle hour) puts the previous config and secrets back and starts the stack on them. `--local` publishes the page on `127.0.0.1:<LOCAL_FORWARD_PORT>` from `host.env`, 8080 when that is empty. `restore` and `import-standalone` are for a stack that was never set up, and all three imports refuse while any container of the stack is running.

`plugins sync` is described in [installing a plugin](../plugins/installing.md#what-plugins-sync-does).

Exit codes: 0 done, 1 a failure, 2 `apply` changed the config (or `check-image` wants a rebuild, or `plugins sync` installed a change), 3 the previous image refused the database (`rollback`), 64 a usage error (a malformed `logs --since` included), 65 a tag refused, 78 a secret file `logs` cannot read, with nothing printed. `exec` and `compose` return the command's own status.

### What update does

With no tag, `update` picks the newest `vX.Y.Z` by version number, so `v0.10.0` is newer than `v0.9.9`.

| Case | Result |
|---|---|
| `.env` already names the newest tag as a signed install, or a deployment on a later commit, such as a `main-<hex>` after the release | Nothing is done |
| The newest tag fails its check | Exit 65. An older release is never installed instead |
| A tag is named | It is built again, even when it is the one running |
| `--unsigned latest` | `main`'s tip under the name `main-<first 12 hex of the commit>`. `.env` records it with `ISTOTA_TAG_UNSIGNED=1`, and a rollback to it is not verified |

Once the tag is checked out, that release's own `istota-stack` does the rest: it builds the images, renders the devbox services, writes `ISTOTA_TAG` and `ISTOTA_PREVIOUS_TAG` to `.env` and starts the stack. A failed build puts the checkout back and leaves `.env` and the running stack as they were. When the release changed what `provision.sh` installs, `provision.sh` runs last. A stack that does not come up on the new tag still gets its host provisioned, and the update then fails with the stack on the new tag.

`rollback` changes nothing and exits 3 when the previous release cannot run the current database. It needs the previous tag's images. When they are gone, `update <previous tag>` builds them. A previous tag installed before tag objects were recorded is checked against the current release key, which refuses one signed by a key since rotated away from.

### What update removes

The images of the running and the previous release are kept, and those of older releases removed. Before a build and after each attempt, dangling images labelled for the stack's Compose project are removed. Dangling images without the label stay, and so do containers, volumes and other tagged images.

Docker's build cache is trimmed towards 2 GB before a build and after a failed one. After a successful build, all cache that build did not use goes first. The stack uses Docker's default builder, so other builds on the machine share its cache. Each prune prints what it freed and adds a line to `/srv/app/istota/reclaimed.log`. A failed cleanup is a warning and does not change the exit status.

### What reclaim lists

`reclaim` lists what the stack left on the disk, with sizes, and removes nothing. `reclaim --apply NAME...` removes the named items and cannot be undone. An update names what it finds and never removes it.

| Name | What it is | When it stays |
|---|---|---|
| `old-state-volume` | The state volume from before the state moved to `/srv/app/istota/data`, with its database | A container uses it, a compose file names it, or the state directory does not hold the same master key, in which case the volume may be the only copy of the state |
| `test-cache-volume` | A cache volume from a test run on this host | A container uses it or a compose file names it |
| `legacy-browser-profile` | The old shared browser profile, with its signed-in state, which no user inherits | It is not a plain directory |
| `containerd-images` | Images in containerd left from before Docker moved to overlay2. Listed only on overlay2, since on the containerd image store these are Docker's own images | |
| `root-caches` | Root's `uv` and `npm` caches, which nothing in the stack reads | |

`reclaim` also reports what Docker's store holds that no image, container or build record accounts for, and leaves it. On overlay2 it lists the layers. On the containerd image store it compares the size of `/var/lib/containerd` with what `docker system df` says, as each update does, and warns when the difference passes 5 GB. Some difference is normal; about 2 GB was measured on one healthy install. `docker system prune -a` may not clear such layers, and it removes the previous release's images, which `rollback` needs.

### What hold blocks

`hold on` loads an nft table of its own, `inet istota_egress_hold`, at once and at every boot before Docker starts.

| | While the hold is on |
|---|---|
| Containers to anything outside their own networks, DNS included | Blocked, over IPv4 and IPv6, and for connections that were already open |
| Containers to each other, and replies to someone who connects to the web UI | Work |
| Image builds | Work, since they use Docker's default bridge |
| Processes on the machine outside containers: the rclone mount, certbot, the machine's own name lookups | Not blocked |
| Container name lookups where the machine's resolver is its own on `127.0.0.1` (dnsmasq, unbound) | Still resolve, since Docker forwards them from the machine |

The hold stays on across reboots, `provision.sh` runs and a Mac `create`, until `hold off`. `istota doctor` warns `runtime.egress_hold`, and each check that reaches out fails for that reason. `up` starts a held stack through `istota-stack.service`, so that a clean shutdown stops it.

If the table is missing while the hold is on, `up` refuses to start the stack. A restart of `nftables.service` clears the table; `hold on` puts it back. Blocking the machine's own traffic takes a firewall outside it, the host's or the provider's. On a Mac there is none, because the VM's traffic leaves through Lima, where a firewall cannot tell it apart.

### What logs prints and redacts

`logs` prints the containers' logs, then the journal of Istota's own units (`istota-*` and `mount-nextcloud.service`), from the last 24 hours or from `--since` (`30m`, `24h`, `7d`). Every line is redacted before it is printed:

- each value the stack holds in a secret file: `secrets/`, the master key and the web token key in `data/`, the code of a setup in progress, and the secret and password lines of `.env` and `rclone-rc.env`. They become `[redacted]`
- the user name and password, the query and the fragment of every web address, which is where a setup code, a set-password link or an enrolment token travels

When a secret file cannot be read, or is anything but a plain file, it prints nothing and exits 78. A credential written inline in `config.toml` is not redacted; `istota doctor`'s `security.inline_credentials` names such keys.

### What localize-workspace does

1. Checks that `config.toml` can be moved: it is in full integration, and `istota apply` did not write it. Then checks that `/data/workspace` is empty, or that you passed `--resume`. A refusal here stops nothing.
2. Stops `daemon`, `web` and `whatsapp-baileys`, the services that write the workspace. `nginx` and `signaling` keep running.
3. Copies `Users/`, `Channels/`, `Groups/` and `PERSONA.md` from `/mnt/shared` to `/data/workspace`, in a one-shot container running as the daemon's user. Nothing else at the top of the bot's Nextcloud files belongs to the workspace: the bot's `Talk/` folder, folders users shared with the bot and `Backups/` stay where they are. Database snapshots are made again, now in the state directory.
4. Rewrites `config.toml`: `workspace_path = "/data/workspace"`, no `workspace_mount_path` (nor its old name, `nextcloud_mount_path`), and `auto_share_bot_dir = false`. `dav_prefix` stays, since the `nextcloud` skill still uses it for the bot's own Nextcloud files. The previous file is kept as `config/config.toml.pre-localize`.
5. Writes `MOVED.md` into each user's bot folder in Nextcloud. It tells them their files now live in the web UI and that the folder is a frozen copy. This is the only change made to the Nextcloud files, and it happens only once the config no longer names the mount. A user who already has a `MOVED.md` there keeps theirs and gets no note; the verb names them. A failure here is a warning and the move goes on.
6. Sets `STORAGE=local` in `host.env` and runs `provision.sh`, which stops and disables `mount-nextcloud.service`. Before it stops the mount, it waits up to two minutes until rclone has uploaded every file written through it, `MOVED.md` included. A file still waiting after that is named in a warning, and uploads only if the mount is started again.
7. Starts the stack, then rebuilds the memory search index on the new paths and removes the entries that still name `/mnt/shared`.

## istota-stack on the Mac

The [command-line install](../how-to/install/install-on-a-mac-from-the-command-line.md) puts a Mac-side `istota-stack` and `istota` into `~/.local/bin`. Run them as yourself, never with `sudo`. The VM is the Lima instance `istota`, or `ISTOTA_LIMA_INSTANCE`.

```bash
istota-stack create [--workspace DIR] [--port N] [--cpus N] [--memory GIB] [--disk GIB] \
    ([--tag TAG] [--signing-key KEY] | --repo DIR [--tag TAG] | --appliance DIR [--signing-key KEY]) [--adopt] \
    [--terminal-setup | --no-setup | --web-setup-in-app]
istota-stack start | stop | status | shell
istota-stack set-port N                     # move the web UI to port N (1024 to 65535) on this Mac
istota-stack size                           # this Mac's resources, create's defaults and bounds, the recorded size
istota-stack set-size [--cpus N] [--memory GIB] [--disk GIB]   # change a made VM's size; a disk only grows
istota-stack open [--files]                 # the web UI; --files the workspace in Finder
istota-stack autostart on|off               # limactl autostart enable|disable
istota-stack allow-host-port N | deny-host-port N
istota-stack setup [--web] [--force] [setup's options]   # the VM's setup; --web opens the page once it answers
istota-stack update [TAG]                   # the VM's update, then the Mac scripts from its checkout
istota-stack update --appliance DIR         # a VM made with --appliance: the release in DIR
istota-stack destroy [--force] [--purge]    # refuses without the master key in the Keychain;
                                            # --purge also deletes the folder, the key and the saved settings
istota-stack restore [--date YYYY-MM-DD] [--force] [--no-start] [create's options]
istota-stack import-standalone [--from DIR] [--config FILE] [--dry-run] [create's options]
istota ...                                  # the istota CLI in the daemon container, as uid 10001
```

A release `create` with no `--tag` installs the newest `vX.Y.Z` tag in the repository (read with `git ls-remote`), and with no `--signing-key` verifies it against the project's release key. A re-run takes the tag and key the first run recorded. `create` sets the stack up in the browser: it runs the VM's `setup --web --local` and opens the page once the setup server answers. `--terminal-setup` runs the terminal wizard instead, `--no-setup` stops before either, and `--web-setup-in-app` prints the page's address as `ISTOTA_SETUP_URL=<url>` and opens nothing. `--appliance DIR` makes the VM from an unpacked release directory (the Mac app's): the VM boots that release's disk and installs it from the releases directory, mounted read-only, with no network; `update --appliance DIR` later installs a newer release from the same releases directory. A new VM has 4 CPUs, 4 GiB of memory and a disk of up to 40 GiB unless an option or an earlier run says otherwise.

The command keeps `create`'s options and the tag the VM last deployed in `~/.config/istota-stack/<instance>.env`, under `$XDG_CONFIG_HOME` when that is set.

`setup` writes the VM's `LOCAL_FORWARD_PORT` first when it differs from the port this Mac forwards, then runs the VM's `setup`. With `--web` it runs `setup --web --local` with the other arguments (`--force` to change a configured stack), prints the address, and on a terminal opens the page once it answers `locked`, giving up after 120 seconds. Ctrl-C ends it through the VM's `setup-cancel`. It returns the VM's exit status.

Every other verb is passed to the VM's `istota-stack` as root, with its arguments and exit status unchanged; `apply <plan>` (with its `--secrets-file`) and `import-bare-metal <dir>` take a path on the Mac. Exit codes: a forwarded verb's own, else 64 for a usage error, 65 for an appliance release whose signed manifest does not match, 69 when `limactl` is missing or older than 2.0, 78 for a refused folder, port, machine or Keychain item.

The Mac CLI also drives five [VM verbs](#istota-stack-on-the-vm) itself: `host-env` (`create` sets `STORAGE=host-folder`, `INGRESS=local`, the loopback block and `LOCAL_FORWARD_PORT`; `setup`, `restore` and `import-standalone` rewrite `LOCAL_FORWARD_PORT` when it differs), `stage [--daemon] PATH` and `unstage PATH` (a root-only, or uid 10001's, directory under `/srv/app/istota/staging/` for a file from the Mac), `restore` and `import-standalone`. The Mac's `restore` deletes the VM, makes a new one with `create --no-setup` and runs the VM's `restore`; its `import-standalone` makes the VM with `create --no-setup` when there is none, stages `~/.istota` into it and runs the VM's `import-standalone`, leaving `~/.istota` as it is.

### Create options

`install.sh --local` takes the same options and passes them on.

| Option | Default | Effect |
|---|---|---|
| `--workspace DIR` | `~/Istota` | The workspace folder |
| `--port N` | `8080` | The Mac port of the web UI, from 1024 to 65535 and not 6080 or 9223, which the browser uses in the VM |
| `--cpus N` | `4` | The VM's CPUs, at most the Mac's |
| `--memory GIB` | `4` | The VM's memory in whole GiB, leaving macOS at least 2 |
| `--disk GIB` | `40` | The most the VM's disk grows to, in whole GiB, at least 10 |
| `--tag TAG` | the newest release | The release to install |
| `--signing-key KEY` | the project's key | The key releases are verified against |
| `--adopt` | off | Accept a folder that already holds files |
| `--terminal-setup` | off | Ask the setup questions in the terminal |
| `--no-setup` | off | Stop before the setup questions |
| `--web-setup-in-app` | off | Print the setup page's address and open no browser |
| `--repo DIR` | none | Install from a checkout, mounted read-only |
| `--appliance DIR` | none | Install from an unpacked release directory with no network. Refuses a release older than the one the stack last ran |

### What create refuses

Before it creates anything, `create` refuses:

- a folder in iCloud Drive or a cloud storage provider's folder (`~/Library/Mobile Documents`, `~/Library/CloudStorage`), where files can be placeholders that the VM reads as empty
- a folder under `~/Documents`, `~/Desktop` or `~/Downloads`, which macOS lets an app read only with a grant that Lima does not have
- `~/.istota`, the standalone install's folder
- the home folder, `/`, a folder that contains `~/.lima` or `~/.ssh`, and a folder inside either
- a folder that holds files and no `.istota-workspace` marker, without `--adopt`
- a port that something on the Mac listens on
- a new VM with less than 25 GiB of free disk space

A link is followed first, and upper and lower case are treated as the same. A folder on an external volume is allowed.

### What create does

1. Creates the folder and its marker file, `.istota-workspace`.
2. Creates and starts the VM, which verifies the release tag and runs `host/provision.sh` from it.
3. Writes the VM's `host.env`: `STORAGE=host-folder`, `INGRESS=local`, `HOST_LOOPBACK_BLOCK=1`, `HOST_GATEWAY_ADDR=192.168.5.2` and `LOCAL_FORWARD_PORT`.
4. Builds the images with the VM's `istota-stack update`.
5. Runs the setup, then starts `istota-stack.service`.
6. Replaces the Mac scripts with the copies from the VM's verified checkout, copies the master key into the login Keychain (service `istota.local`, account `secret-key-<instance>`), and prints a one-use link for setting the password.

A failed step is printed with its command, its exit status and its last 20 lines, and nothing is retried. A second `create` continues from the first step whose effect is missing, and keeps the deployed tag unless `--tag` is given again. It stops with exit 78 when the Keychain holds a different key for the instance.

### Start, port and size

- `start` refuses with exit 78 when another program holds the web port. It warns about 6080, 9223 and 32768, which Lima also forwards.
- `stop` gives the stack at most 60 seconds, then stops the VM.
- `set-port N` refuses a held port, 6080 and 9223 (exit 78), and anything outside 1024 to 65535 (exit 64). It runs setup again with every other answer kept.
- `size` prints `KEY=VALUE` lines and changes nothing.
- `set-size` refuses more CPUs than the Mac has, memory that leaves macOS under 2 GiB, and a smaller disk (exit 78).
- `set-port` and `set-size` stop a running VM and start it again, and leave the stack running or stopped as it was. `set-port` starts a stopped VM for the change and stops it again; `set-size` leaves it stopped. Both are safe to run again after a failure.

### Restore

`restore` checks the marker, the backups, the Keychain item, `create`'s options and the free disk space before it touches anything, and that the key is the running VM's own. It then deletes the VM, after its name is typed, and makes a new one with the key, the settings and the databases. It takes `create`'s options, uses the recorded ones without them, and installs the tag the VM last ran.

- `--date YYYY-MM-DD` restores a given day's backup.
- `--force` restores a snapshot that looks empty.
- `--no-start` leaves the stack stopped, off at the VM's next boot, and held off the network until `istota-stack hold off`. `create` turns it back on at boot.
- `--port` other than the backed-up stack's is refused.

### Destroy

`destroy` deletes the VM after its name is typed. The folder and the Keychain item stay. It refuses when the Keychain has no copy of the master key, or, while the VM runs, a copy that is not the VM's own; `--force` deletes regardless.

`--purge` also deletes the folder, the Keychain item and the saved settings, and asks for the name even with `--force`. It keeps the folder when its marker is missing, when it is reached through a link, or when another VM uses it, the Mac app's included. A folder it keeps keeps the key too, and so does another install of the same instance name.

### Import a standalone install

`import-standalone` copies `~/.istota` into the VM. It backs up each database with `sqlite3`, writes a new `config.toml` from the old settings with the sandbox on and email sign-in in place of `auth = "none"`, moves every credential in `istota.env` into the stack's files, and copies the user's files into the workspace folder without replacing any. The first `ISTOTA_SECRET_KEY` line in `istota.env` becomes the master key; with none, a new key is made unless the database holds credentials encrypted under one. On a VM that exists, it refuses a `create` option that differs from what the VM was made with. Exit codes: 78 refused on the Mac, 1 refused in the VM, 2 partial, and running it again continues.

## `istota` on the machine (host wrapper)

`host/provision.sh` installs an `istota` command on the machine. It runs the CLI inside the running daemon container as uid 10001, with every capability dropped (`istota-stack exec istota ...`), so a CLI call cannot leave a root-owned file under `/data` that locks the daemon out of its own database. Run it as root; arguments pass straight through.

```bash
istota repl -u alice            # interactive REPL
istota list                     # any istota subcommand works
istota task "..." -u alice -x
```
