---
sidebar_label: istota
---

# istota

`istota` is the command for an operator's work inside an install: tasks, users, credentials, checks and the data of each module. It is not a boundary between users: whoever can run it can read and change every user's data. The machine and the containers have their own command, `istota-stack`, [on the VM](istota-stack.md) and [on a Mac](istota-stack-on-the-mac.md).

## Where to run it

| Where | How |
|---|---|
| On the server | `sudo istota …`. `host/provision.sh` installs it |
| On a Mac with a local install | `istota …`, without `sudo` |
| In a checkout | `uv run istota …`, with the configuration file that is found there |

On an install, the command runs inside the running daemon container, as the daemon's own user (uid 10001). The stack must be up. A path you give is a path in the container: `/data` is `/srv/app/istota/data` on the machine. The configuration directory is read-only there, so a command that writes to it has a form of `istota-stack` of its own, named below.

## Options before the command

```bash
istota [-c PATH] [-v] [--version] [-h] COMMAND …
```

| Option | Effect |
|---|---|
| `-c PATH`, `--config PATH` | The configuration file. On an install it is set already |
| `-v`, `--verbose` | Debug messages on the terminal and in the log file. Without it, a command shows only warnings and errors on the terminal; `run` and `serve` follow [`[logging] level`](../configuration/core.md#logging) |
| `--version` | The release and its commit |
| `-h`, `--help` | After a command, that command's options |

Put these before the command. `istota migrate` is the exception: `migrate` comes first, and its own options after it.

## Exit codes

0 is success, 1 is a refusal or a failure with the reason on stderr, and 2 is a usage error. A command that uses them otherwise says so below. Of the money commands, a refused change also exits 2.

## The STATE line

`user ensure`, `resource ensure`, `briefings schedule ensure`, `secret ensure`, `mail-account ensure`, `nextcloud provision-rooms` and `bot-icon` compare what you ask for with what is stored, write only a difference, and end with one line:

```
STATE: created|updated|noop
```

`secret remove`, `mail-account remove` and `mail-account clear-password` print `removed` or `noop`. `auth` prints `state=created`, `updated` or `unchanged`. A tool that manages the install can read whether anything changed from it.

## Commands

| Command | For | Section |
|---|---|---|
| `istota task` | Submit a task | [Task execution](#task-execution) |
| `istota list`, `show`, `run`, `job` | Look at tasks and run them | [Task management](#task-management) |
| `istota egress` | What a user's scheduled work may reach | [Network access for scheduled work](#network-access-for-scheduled-work) |
| `istota traffic` | Other limits, tried against the record of traffic | [The record of traffic](#the-record-of-traffic) |
| `istota usage` | Tokens and cost | [Usage and cost](#usage-and-cost) |
| `istota repl` | A session in the terminal | [Interactive REPL](#interactive-repl) |
| `istota session` | Transcripts of the native brain | [Session logs](#session-logs) |
| `istota user` | Users | [User management](#user-management) |
| `istota auth`, `web` | Email sign-in | [Web login identities](#web-login-identities) |
| `istota group` | Groups | [Groups](#groups) |
| `istota resource` | Linked folders | [Resources](#resources) |
| `istota apply`, `snapshot`, `config-request` | Settings as a document | [Settings plans](#settings-plans) |
| `istota secret` | A user's stored credentials | [Secrets](#secrets) |
| `istota briefings`, `briefing` | Briefings | [Briefings](#briefings) |
| `istota tasks-file` | `TASKS.md` files | [TASKS.md](#tasksmd) |
| `istota email` | The bot's own mail | [Email](#email) |
| `istota alias` | Alias addresses at the bot's domain | [Aliases](#aliases) |
| `istota mail-account` | Mail accounts that users connected | [Connected mail accounts](#connected-mail-accounts) |
| `istota whatsapp` | The WhatsApp session and its spending stop | [WhatsApp](#whatsapp) |
| `istota push` | iOS push | [Push notifications](#push-notifications) |
| `istota calendar` | Calendars the bot can use | [Calendar](#calendar) |
| `istota nextcloud` | The connected Nextcloud | [Nextcloud](#nextcloud) |
| `istota kv` | Values that jobs store | [Key-value store](#key-value-store) |
| `istota chat` | Old Talk messages in web chat | [Web chat maintenance](#web-chat-maintenance) |
| `istota memory` | The search index, and a review of old facts | [Memory index](#memory-index) |
| `istota local-models` | Speech and memory-search models that run on the machine | [Local models](#local-models) |
| `istota bot-icon` | The bot's picture in the web UI | [Bot icon](#bot-icon) |
| `istota experimental` | Feature flags | [Experimental features](#experimental-features) |
| `istota money` | Accounting | [Money](#money) |
| `istota doctor` | Check the install | [Doctor](#doctor) |
| `istota init` | The database | [Database](#database) |
| `istota setup`, `serve` | First setup, and the development server | [Setup and serve](#setup-and-serve) |
| `istota cli-auth` | The `claude` program's credentials file | [Claude CLI credentials](#claude-cli-credentials) |
| `istota devbox` | The devboxes' part of the stack | [Devboxes](#devboxes) |
| `istota workspace` | A workspace that moves to local storage | [Workspace](#workspace) |
| `istota migrate` | Moves from an older kind of install | [Migrations into the stack](#migrations-into-the-stack) |

## Task execution

```bash
istota task "PROMPT" -u USER [OPTIONS]       # queue a task for the daemon
istota task "PROMPT" -u USER -x              # run it now, in this process
istota task "PROMPT" -u USER --dry-run       # print the prompt it would send
```

| Option | Effect |
|---|---|
| `-u USER`, `--user USER` | Whose task it is. Required, and a name that is not a configured user exits 1 |
| `-x`, `--execute` | Runs it here and prints the answer. Exits 1 when the task fails |
| `--dry-run` | Puts the prompt together and prints it. No task is created and no model is called |
| `-t TOKEN`, `--conversation-token TOKEN` | The room, with its messages as context |
| `--source-type NAME` | Where the task claims to come from. The default is `cli`, or `talk` with `-t` |
| `--no-context` | Leaves out the room's earlier messages |

Without a prompt, it reads one from stdin.

## Task management

```bash
istota list [-s STATUS] [-u USER] [-n N]     # newest first; 20 without -n
istota show TASK_ID                          # one task, with its prompt and result
istota run [--once] [--briefings] [--dry-run]   # work through the pending tasks in this process
istota job run USER NAME [--briefing]        # queue a scheduled job now, or a briefing
```

`show` exits 1 when there is no such task.

`run` takes pending tasks until none is left, or one with `--once`. `--briefings` queues the briefings that are due first.

`run --dry-run` changes nothing. For each pending task it prints the prompt, or the command or skill of a job, and leaves the task pending for the daemon. No model is called, no job runs, nothing is sent, and `--briefings` queues nothing. A briefing is named and not put together. In a room with a long history the prompt shows every recent message, where a real run may leave out some. Audio and image attachments are read, which can take a while and leaves temporary files. A prompt holds what Istota remembers about the user, so mind where the output goes.

`job run` queues the job as it is defined now and leaves its schedule alone. The daemon runs it. It exits 1 while another run of the job is queued or running, within five minutes of the last run, for a job named `_module.*`, and for a `once` job that waits for approval.

## Network access for scheduled work

```bash
istota egress list USER [--json]                      # each job and assignment, its text, approvals and refusals
istota egress grant USER SUBJECT HOST                 # approve one exact host
istota egress grant USER SUBJECT skill:NAME           # approve one external skill
istota egress grant USER SUBJECT open|public|mail --digest DIGEST   # approve the job's text as you read it
istota egress revoke USER SUBJECT ENTRY               # take an approval away
```

This is the one place where another user's approvals can be changed. A user has the same for their own work under Settings.

`SUBJECT` is `cron:<job>` or `assignment:<id>`, as `list` prints it. `list` also prints each job's text with a digest, and spells out as `\u{…}` any character that a terminal would not show. A `chat` line names the sites an admin approved for the user's own chats. A `site` line names one [allowed or blocked site](../sandbox.md#allowed-and-blocked-sites) that applies to the user, such as `site tracker.example blocked for everyone`. With `--json` these are under `chat_hosts` and `sites`. `grant` and `revoke` do not change them.

| Entry | Approves | Refused |
|---|---|---|
| A host | One exact host | With `--digest` |
| `skill:NAME` | One skill that reaches out | With `--digest` |
| `open` | Any host, for this text | Without the digest that the text has now |
| `public` | Reading public addresses, for this text | The same, and when the job's `reach` is not `"public"` |
| `mail` | Mail under the user's own Sending mail setting, for this text | The same, and when the job's `send_mail` is not `"policy"` |

A stored credential (`credential:NAME`) is listed and can be revoked here, and only its owner can approve one, [on the page](../credentials.md#assignments-and-jobs-without-a-room).

An approval of `open`, `public` or `mail` ends when the job's text changes. `revoke` takes an entry as `list --json` prints it, with its digest. The job does not ask again for what you revoked. An unknown subject and a refused entry exit 1.

See [Network access of a job](../files/cron-md.md#network-access) and [What each task may reach](../sandbox.md#what-each-task-may-reach).

## The record of traffic

```bash
istota traffic try-limits [--limit PATH=BYTES]... [--allowance PATH=BYTES]... [--refusals N] [--hosts N] [--json]
```

`try-limits` runs the rules behind the [findings](../sandbox.md#findings) over the stored rows with other limits, and compares the result with what admins marked as expected or as a problem. It changes nothing: no limit, no finding and no row. The [how-to](../../how-to/operate/review-task-traffic.md#try-another-limit) says when to use it.

| Option | Effect |
|---|---|
| `--limit PATH=BYTES` | From this size on, a send to a site nobody asked for is found. Repeatable |
| `--allowance PATH=BYTES` | What each contact may send without counting, such as a handshake. Repeatable |
| `--refusals N` | How many refusals within six minutes are found |
| `--hosts N` | How many different hosts must be among them |
| `--json` | The whole result. The text lists at most 20 findings under a heading |

`PATH` is the way out of the task, such as `web_fetch`, `browser`, `shell`, `broker`, `mail` or `share`. The limit for `share` is a number of shares. At least one value has to differ from the one in use. An unknown path and a value below 0 exit 2, and the message names the paths there are.

```
Limit for web_fetch: 512 bytes, now 256

Problems it would miss: 1 of 3
  #41  drop.example, nora, web_fetch: 300 bytes
Expected ones it would drop: 4 of 6
New ones it would raise: 0
Open findings it would not raise: 2 of 5

Rows from 2027-01-01 to 2027-01-15. Nothing was changed.
Not tried: other_key, too_many_destinations, stopped_url.
```

- **Problems** are findings marked as a problem, also when they happened again since.
- **The totals** count every finding of the two rules that have a limit. The rules under "Not tried" have none.
- **New ones** are sends that the limits in use do not find. A site counts as known only if the user named it in an earlier task, so a site that an admin marked as expected can be listed here. Something made public is never known.
- **A finding whose rows were deleted** is judged by the numbers it keeps, which are those of its newest hit.
- **Refusals** are compared only for findings that exist. The record does not say when each refusal was, so how many new findings a lower number would raise is not known, and the six minutes cannot be tried.
- **The checks on addresses** cannot be tried, because no address is stored.

## Usage and cost

```bash
istota usage [--days N | --since DATE [--until DATE]] [--by GROUP] [OPTIONS] [--json]
```

| Option | Effect |
|---|---|
| `--days N` | The last N days. 30 by default |
| `--since DATE`, `--until DATE` | A period of its own, as `YYYY-MM-DD`. The last day is included |
| `--by day\|user\|model\|source\|brain\|origin` | One line for each |
| `-u USER`, `--brain KIND`, `--model MODEL`, `--source TYPE`, `--origin ORIGIN` | Only what matches. They combine |
| `--json` | For a program, with `cost_by_basis` |

The cost column shows money that was charged, and `—` when none was. [Token usage and cost](../usage.md) says what each basis means and which origins there are.

## Interactive REPL

```bash
istota repl [-u USER] [-t TOKEN] [--workspace cwd|standard|PATH] [--model ALIAS] [--effort LEVEL]
```

A session in the terminal. Each line is a task, run in this process, and the answer appears as it is written. It works while the daemon is stopped, but on an install the `istota` command itself needs the running container.

| Option | Effect |
|---|---|
| `-u USER`, `--user USER` | Who you are. Without it, the only user, or the admin. A name that is not a configured user exits 1 |
| `-t TOKEN`, `--token TOKEN` | Continues a conversation. Letters, digits, `-` and `_` only |
| `--workspace` | The working directory: `cwd` (the default) is the one you are in, `standard` the user's temporary directory, or a path |
| `--model`, `--effort` | For the turns of this session |

`!stop` and `!confirm`, with its other spellings, work as [commands](../commands.md). Any other line that starts with `!` is a prompt. `/help` lists the session's own commands. Ctrl-C stops the running turn. A `CLAUDE.md` in the directory is not loaded; ask for it to be read if it should count.

## Session logs

```bash
istota session list  [-u USER] [-t TASK_ID] [-n N]         # newest first; -n 0 lists all
istota session show  TARGET [--attempt N] [--no-thinking] [--full] [--max-chars N]
istota session tail  TARGET [--attempt N] [-n LINES] [--no-follow] [--interval SECONDS]
istota session stats [--days N]                            # count and size for each user
```

The transcripts of the native brain, one file for each attempt of a task. A transcript holds the whole prompt, with what the user has in memory. No task can read these files. A task reads the finished transcripts of its own user through `istota-skill tasks transcript`.

`TARGET` is a file or a task id. With an id, the last attempt is shown unless `--attempt` names one.

`show` prints up to 200,000 characters. `--full` and `--max-chars 0` lift that limit. `--no-thinking` leaves the thinking out. `tail` prints the last 20 lines, or all with `-n 0`, and follows the file until Ctrl-C, looking every half second. `--no-follow` prints and stops.

## User management

```bash
istota user list                             # the users
istota user lookup --email ADDRESS           # whose address it is
istota user show --name USER                 # the stored profile as JSON, with full numbers
istota user status USER                      # which of the user's folders exist
istota user init USER [--init-memory]        # make the folders; --init-memory also writes USER.md
istota user ensure --name USER [OPTIONS]     # create a user, or change the given fields
istota user remove --name USER               # take the user out of the install
```

**`user remove` asks for no confirmation and there is no command that undoes it.** It signs the user out everywhere, stops their work, deletes their credentials, and moves the rest into an archive that it prints. It exits 1 when there is no such user, and 2 when a step could not finish. After a 2, run it again, and it goes on with the same archive. [What removing a user keeps](../user-removal.md) lists both halves.

### Options of user ensure

Only the options you give are written. A repeatable option replaces the stored list.

| Option | Sets |
|---|---|
| `--display-name NAME` | The name the bot uses |
| `--full-name NAME` | The name on mail written as the user. Empty uses the display name |
| `--tz ZONE`, `--timezone ZONE` | The time zone, such as `Europe/Berlin`. Unset is read as UTC |
| `--timezone-follow-location`, `--no-timezone-follow-location` | Whether the time zone follows the user's position once they settle somewhere else. Off by default; needs the location module |
| `--language TAG` | The language of Istota's own messages, such as `pl` or `pt-BR`. `''` is English. See [Languages](../languages.md) |
| `--document-language TAG` | Repeatable, up to 3, the most common first. The [languages of the user's pictures and scans](../languages.md#document-languages). `''` clears them |
| `--email ADDRESS` | Repeatable. The addresses the user's mail comes from. Not their sign-in, which is [`istota auth`](#web-login-identities) |
| `--sms-number NUMBER`, `--clear-sms-number` | One phone number in the form `+15550100`. **Whoever holds the number can start tasks and answer held questions as this user.** Clear it when the number changes hands. See [SMS](../messaging/sms.md) |
| `--whatsapp-number NUMBER` | The user's WhatsApp number. The same warning holds. A new number clears what was learned about the old one |
| `--whatsapp-bsuid ID` | WhatsApp's own id for the user, for someone whose number is not visible. Can be given with `--whatsapp-number` |
| `--confirm-whatsapp-number` | Ends the hold on a number that was [set up on another phone](../messaging/whatsapp.md#a-number-on-another-phone). Only if you know that it is still the user's |
| `--reset-whatsapp-identity`, `--clear-whatsapp` | Forget what was learned and keep the number, or remove the connection. See [WhatsApp](../messaging/whatsapp.md) |
| `--default-destination DESTINATION` | Where messages go when nothing else says: `talk` (the default), `email`, `ntfy`, `web`, `talk:TOKEN`, or a list with commas |
| `--default-room TOKEN` | The room for a destination that names none. `''` clears it |
| `--route PURPOSE=DESTINATION` | Repeatable. A destination for `reply`, `alert`, `log`, `briefing` or `notification`. See [Delivery routing](../delivery-routing.md) |
| `--log-channel TOKEN`, `--alerts-channel TOKEN` | The Talk rooms for logs, and for alerts and questions |
| `--trusted-sender PATTERN` | Repeatable. Mail from these addresses is answered without asking, and **mail to them is sent without approval** under the policy `untrusted`. `*` matches any text |
| `--quiet-sender PATTERN` | Repeatable. Mail from these is filed and starts no task |
| `--outbound-approval POLICY` | Which mail waits for approval: `off`, `outside_threads`, `untrusted`, `all`. `""` follows `[email] outbound_approval_default`. A value weaker than `outbound_approval_floor` has no effect. See [the approval gate](../messaging/email.md#which-outgoing-mail-waits) |
| `--answer-unknown-senders on\|off` | Whether a stranger's first mail is answered without asking the user. `""` follows the install. See [answering people you don't know](../../how-to/chat/let-istota-answer-people-you-dont-know.md) |
| `--correspondent-user-md on\|off` | Whether `USER.md` is read when the bot answers someone else's mail. `""` is the default: on, unless strangers are answered |
| `--mail-model MODEL` | The [model for this user's mail](../messaging/email.md#the-model-for-mail), as `model` or `model:effort`. `""` is the model of the install |
| `--correspondent-scope NAME`, `--clear-correspondent-scopes` | Repeatable. A skill, or `web`, that someone else's mail may reach beyond the default. `files`, `memory`, `recall`, `memory_search` and `developer` are refused. See [what it can reach](../messaging/email.md#what-somebody-elses-mail-can-reach) |
| `--answers-to HOLDER` | For an account nobody signs in to: who receives what it reports and may answer for it, `user:<user id>` or `group:<group id>`. `""` is a normal account. Refused for an admin, and for a holder who could receive nothing |
| `--answers-to-room TOKEN` | With a group in `--answers-to`: one of that group's own rooms, for notes about the account's mail. `""` is none |
| `--send-from-own-address`, `--no-send-from-own-address` | With `--answers-to`: what the bot writes to others for the account leaves from the account's own address, in its name. Needs `[email] send_as`. Off by default |
| `--external-turn-display full\|collapsed\|hidden` | How much of a mail from outside is shown in web chat. `collapsed` is the default |
| `--briefing-email-html`, `--no-briefing-email-html` | Whether briefings by mail are HTML. On by default |
| `--disabled-module NAME` | Repeatable: `feeds`, `money`, `location`, `health`, `briefings`. `''` turns all on |
| `--disabled-skill NAME` | Repeatable. A skill the bot does not choose for this user |
| `--max-foreground-workers N`, `--max-background-workers N` | How many tasks run at once for them. 0 follows the install |
| `--grant PERMISSION`, `--revoke PERMISSION` | Repeatable. The one permission is `develop`: the bot may [write code](../skills.md#repositories) for this user. Admins have it already. Revoking stops the user's running tasks. Cannot be combined with `--seed` |
| `--managed` | Records the fields of this call as managed. The web UI then refuses to change them. A field that a later `--managed` call leaves out is released |
| `--seed` | Writes a new user in full. On an existing one it fills only an empty SMS number or WhatsApp connection, and releases every managed field |

`--managed` and `--seed` cannot be combined. Without either, what is managed stays as it is.

`--default-briefings` and `--no-default-briefings` are refused. Use `istota briefings migrate`, or each user's own choice under Briefings.

## Web login identities

```bash
istota auth list                             # each user: address, password set or not, last sign-in
istota auth add USER --email ADDRESS [--create-user] [--send-invite | --print-link | --password-stdin]
istota auth set-password USER [--password-stdin]   # asks for it, or reads it from stdin
istota auth invite USER [--send | --print-link]    # a link to set the first password
istota auth reset USER [--send | --print-link]     # a link to set a new one
istota auth sign-in-code USER                # a code for the sign-in the user has open
istota auth step-up-code USER                # a code for the admin action the user is confirming
istota auth disable USER [--force]           # refuse sign-in and end the sessions
istota auth enable USER
istota auth logout-all USER                  # end the sessions, of a Nextcloud-only user too
istota auth remove USER [--force]            # take the sign-in away; the user and their data stay
istota web login-code [--user USER]          # a one-use code for the Mac app
```

Sign-in with an email address, for an install whose `[web] auth` has it. `invite` and `reset` send the link by mail unless `--print-link` prints it. **Whoever has the link can set the password**, so give a printed one to the user directly.

`add` also changes the address of a user who has one. That ends their sessions, and the old address gets a mail about it where mail is set up.

`disable` and `remove` refuse the last admin with an enabled email sign-in, as the Users page does. The message names the admin, and the exit code is 1. `--force` does it anyway. `istota auth enable USER` undoes a `disable`.

`sign-in-code` is for a user whose mail does not arrive. The code works only in the browser that asked for it. Anyone can ask in a user's name, so compare the time it prints with the user before you read the code out.

`step-up-code` is the same for an admin who asked the web app for a mailed code to confirm an admin action, such as a configuration change or a backup with credentials. It prints which action waits and since when. The code works only in the session that asked. It prints none for exports and other actions on a user's credentials.

A password from a short list of common ones is refused, here as in the web app.

`web login-code` exits 1 unless `[web] auth` has `local_code`. See [how to set up sign-in](../../how-to/operate/set-up-sign-in.md).

## Groups

```bash
istota group create ID --owner USER [--name NAME] [--kind LABEL]   # --owner is repeatable
istota group list [--all]                    # --all shows archived ones too
istota group show ID                         # revision, members and history, as JSON
istota group update ID --revision N [--name NAME] [--kind LABEL]
istota group add-member ID USER --revision N [--role owner|member] [--acknowledge-history] [--replacement-owner USER]
istota group remove-member ID USER --revision N [--replacement-owner USER]
istota group archive ID --revision N --confirm
istota group ensure-storage ID               # make the group's folders again
istota group kv-get ID NAMESPACE KEY         # one stored value, and who wrote it
istota group kv-list ID NAMESPACE
```

An id has 2 to 64 lowercase letters, digits, `.`, `_` and `-`, and starts with a letter or a digit. `none` is not allowed. An id is never used again, and a group cannot be deleted, only archived.

`--revision` is the number that `show` prints. A change based on an older one is refused. A new member can read what the group wrote before, so adding one needs `--acknowledge-history`. The last owner who can sign in cannot leave while other such members remain, unless `--replacement-owner` names a new one.

If `create` says that storage is unavailable, the group exists. Run `ensure-storage` when the workspace is back. See [Groups](../groups.md).

## Resources

```bash
istota resource list   -u USER
istota resource ensure -u USER -t folder -p PATH [-n NAME] [--permissions read|readwrite] [--extras KEY=VALUE | --extras-json JSON] [--extras-clear]
istota resource add    -u USER -t folder -p PATH      # the same, but fails when it exists
```

A resource is a folder outside the workspace that the user's tasks can open. `folder` is the only type. **The folder is readable by everything the user's tasks run**, so name the smallest one that does. `--permissions` is `read` unless you give another. `--extras` is repeatable, and `--extras-clear` removes the stored ones.

## Settings plans

```bash
istota snapshot [-o FILE] [--format toml|json|ansible] [--user USER] [--no-meta] [--patch SOURCE=DEST]
istota apply -f PLAN [--dry-run] [--format text|json] [--user USER] [--patch SOURCE=DEST] [--actor USER] \
    [--input-format plan|role-vars] [--secrets-file FILE] [--continue-on-error] \
    [--prune [--prune-secrets]] [--backup N]
istota apply -f PLAN --check [--json]        # look at the plan alone; read no configuration
```

`snapshot` prints the settings of the install as a plan, without the values of credentials. `apply` makes the install as the plan says. **`--prune` and `--prune-secrets` delete what the plan leaves out.** Without `--backup N`, no copy of the replaced `config.toml` is kept.

`apply` exits 0 when nothing changed, 2 when something did or would, and 1 when it refused or failed. `--check` exits 0 or 1.

On the stack use [`istota-stack apply`](istota-stack.md#settings-and-credentials), which can write the configuration and restarts what needs it. [Settings plans](../settings-plan.md) describes the document and each option.

```bash
istota config-request take --out DIR         # claim the oldest change from the web editor
istota config-request mark --id N --status building
istota config-request finish --id N --status applied|unchanged|refused|failed --output-file FILE
```

The machine's half of the [configuration editor](../config-editor.md). `istota-stack config-apply` runs these. You do not.

## Secrets

```bash
istota secret list      -u USER              # service, name and the time of the last change; no values
istota secret ensure    -u USER --service SERVICE --key KEY (--value VALUE | --value-stdin)
istota secret remove    -u USER --service SERVICE --key KEY
istota secret vault-new -u USER --slug SLUG [--username NAME] [--url URL] [--length N] [--no-symbols]   # make a password and store it
istota secret retire    -u USER --name NAME --yes   # delete one that was made
istota secret export    -u USER --out FILE   # write a KeePass file
istota secret import    -u USER FILE [--include-changed] [--keyfile FILE]   # read one
```

Prefer `--value-stdin`. Other processes on the machine can read a value on the command line. It takes the whole input, up to 1 MiB, without one line ending at the end. `ensure` knows a fixed set of services and names, listed in [Credentials](../credentials.md), and those of [loaded plugins](../../how-to/extend/install-a-plugin.md#give-it-its-credentials).

`vault-new` prints the name and never the password. `remove` refuses a credential that was made this way; `retire` deletes it. **`retire` cannot be undone.** A KeePass file you exported earlier keeps its copy.

`export` needs a terminal, because it prints the file's password, once. It does not write over a file. `import` needs one too, asks for the password, and shows what it will do. Without `--include-changed` it adds what is new and leaves what differs. [How to import and export credentials](../../how-to/connect/import-and-export-credentials.md) has the steps.

## Briefings

`istota briefings` holds everything about [briefings](../briefings.md). The schedule and the destination are apart from the content, which is a list of blocks with sources.

```bash
istota briefings list -u USER                # every briefing the user has, with its blocks and last edition

istota briefings schedule list   -u USER
istota briefings schedule ensure -u USER --name NAME --cron CRON [--title TITLE] [--conversation-token TOKEN] [--output DESTINATION] [--disabled]
istota briefings schedule delete -u USER --name NAME

istota briefings blocks list    -u USER [--briefing NAME]
istota briefings blocks add     -u USER --briefing NAME --title TITLE [--directive TEXT] [--render-mode synthesis|structured] [--options JSON] [--sources JSON]
istota briefings blocks set     -u USER --id BLOCK_ID [--title TITLE] [--directive TEXT] [--render-mode MODE] [--options JSON | --merge-options JSON]
istota briefings blocks reorder -u USER --briefing NAME --ids 3,1,2
istota briefings blocks remove  -u USER --id BLOCK_ID

istota briefings sources list    -u USER --block BLOCK_ID
istota briefings sources add     -u USER --block BLOCK_ID --kind KIND --config JSON
istota briefings sources set     -u USER --id SOURCE_ID [--config JSON | --merge-config JSON] [--enabled | --disabled]
istota briefings sources reorder -u USER --block BLOCK_ID --ids 3,1,2
istota briefings sources remove  -u USER --id SOURCE_ID

istota briefings archive list      -u USER [--briefing NAME] [--limit N]
istota briefings archive show      -u USER --id ARCHIVE_ID [--blocks]
istota briefings archive read      -u USER --id ARCHIVE_ID    # show it and mark it as read
istota briefings archive mark-read -u USER (--all | --briefing NAME)
istota briefings archive delete    -u USER --id ARCHIVE_ID --confirmed

istota briefings shared list                 # blocks that every user can have in a briefing
istota briefings shared ensure --name NAME --cron CRON [--title TITLE] [--directive TEXT] [--render-mode MODE] [--trusted | --no-trusted] [--enabled | --disabled] [--source-json JSON]
istota briefings shared run    --name NAME
istota briefings shared remove --name NAME

istota briefings group list --group-id ID --actor USER
istota briefings group save --group-id ID --actor USER -f FILE --revision N
```

- `--output` is `web`, `talk`, `email`, `ntfy`, a list with commas, or `surface:channel`. With `talk` it needs `--conversation-token`. Left out, an existing briefing keeps its destination and its room. A new one goes to `talk` when `--conversation-token` is given, else to `web`, or to `talk` where the web app is off.
- `schedule delete` takes away the schedule alone. The blocks and the past editions stay, and the briefing is still listed under Briefing settings, where the user can delete it for good.
- `--options` and `--config` replace the stored value. `--merge-options` and `--merge-config` change the given names and keep the others; `null` deletes a name.
- `KIND` is `rss`, `email`, `browse`, `markets`, `calendar`, `todos`, `reminders`, `notes` or `shared_block`.
- `blocks add --sources` makes the block and its sources in one step, and nothing when one source is refused. `shared ensure --source-json` is repeatable.
- `archive delete` without `--confirmed` only says what it would delete.
- For a group, `--actor` is an owner, or an admin for All users. `--revision 0` makes a new briefing, switched off.

```bash
istota briefings migrate report   --actor ADMIN [--name NAME] [--producer-user USER]
istota briefings migrate import   --actor ADMIN --name NAME (--timezone ZONE | --producer-user USER -f FILE)
istota briefings migrate review   --actor ADMIN --name NAME --timezone ZONE --revision N [--dispositions FILE] [--accept-source-changes]
istota briefings migrate cutover  --actor ADMIN --name NAME --revision N [--producer-user USER --confirm-cutover [--dispositions FILE]]
istota briefings migrate rollback --actor ADMIN --name NAME --revision N [--producer-user USER]
```

The move of an old default briefing, or with `--producer-user` of one user's own, to a group. [How to migrate group briefings](../../how-to/install/migrate-group-briefings.md) has the steps.

```bash
istota briefing list|ensure|delete -u USER [--name NAME] [--cron CRON] [--conversation-token TOKEN] [--output DESTINATION] [--disabled]
```

The older form of `istota briefings schedule`. It still works and says that it is deprecated.

## TASKS.md

```bash
istota tasks-file poll   [-u USER]           # read the files now and create tasks from them
istota tasks-file status [-u USER] [-n N]    # the files, and the last 20 tasks from them
```

See [TASKS.md](../files/tasks-md.md).

## Email

```bash
istota email list [-n N]                     # the newest messages in the bot's folder; 20 without -n
istota email poll                            # fetch mail now and create tasks from it
istota email test --to ADDRESS --subject TEXT --body TEXT   # send one message from the bot
istota email probe [--json]                  # test what the mail server does with other addresses at the bot's domain
```

`list` and `poll` exit 1 when email is off.

`probe` sends up to four messages from the bot's mailbox to addresses at its own domain, waits up to two minutes for them, and deletes them. It changes no setting. It says whether mail to an address nobody has reaches the mailbox, which header names the recipient (for [`recipient_headers`](../configuration/messaging.md#emailalias)), and whether the server lets the bot send from another address at the domain. A question it cannot answer reads "Could not tell". The mailbox writes to itself, so the test says nothing about MX, SPF or DKIM. It does not run while the bot's address is at a domain shared with other people, such as gmail.com, and only one runs at a time. The last line is `RESULT: ok` or `RESULT: failed`, and it exits 1 on a failure. The same test is in Admin > Configuration, under `catchall_domain`.

## Aliases

```bash
istota alias new --service NAME [--user USER] [--purpose notify|discard] [--label TEXT]   # prints the address
istota alias list [--user USER | --all]
istota alias show    ADDRESS                 # with every domain that wrote to it
istota alias inbox   ADDRESS [-n N]          # the mail sent to it, newest first
istota alias reply   MESSAGE (--body TEXT | --body-file FILE)   # answer one, by its number in inbox
istota alias revoke  ADDRESS                 # mail to it is dropped from now on
istota alias restore ADDRESS
```

An alias is a random address at the bot's domain, made for one service. All of these need [`catchall_domain`](../configuration/messaging.md#emailalias) and refuse without it. `NAME` is lowercase letters, digits, `_` and `-`. `--user` may be left out where there is one user. With `discard`, mail is counted and not kept.

`revoke` ends with `STATE: revoked` or `noop`, and `restore` with `STATE: restored` or `noop`. An alias made for a stored credential is turned off by removing the credential, and both refuse it. `inbox` spells out characters that would act on the terminal.

`reply` writes from the alias to the message's Reply-To address, or to its sender. It needs [`send_as`](../configuration/messaging.md#emailalias) and follows the owner's approval policy. The last line is `STATE: sent`, or `STATE: held` when the mail waits as a draft. `show` lists what was sent as the alias.

## Connected mail accounts

```bash
istota mail-account list USER [--json]
istota mail-account ensure USER SLUG [--rename-to SLUG] [--label TEXT] [--permission read|read_send] [--enabled | --no-enabled] \
    [--imap-host HOST] [--imap-port N] [--imap-security tls|starttls] [--imap-username NAME] [--default-folder NAME] \
    [--smtp-host HOST | --no-smtp] [--smtp-port N] [--smtp-security tls|starttls] [--smtp-username NAME] \
    [--smtp-same-login | --no-smtp-same-login] [--from-address ADDRESS] [--from-name NAME] [--sent-folder NAME]
istota mail-account set-password   USER SLUG (--imap | --smtp) < FILE
istota mail-account clear-password USER SLUG (--imap | --smtp)
istota mail-account test   USER SLUG         # sign in to IMAP, and to SMTP when it may send; sends nothing
istota mail-account remove USER SLUG         # with its passwords and waiting drafts
```

The accounts that a user connects under Settings > Email. `SLUG` is the account's short name. An option you leave out keeps its value, and a renamed account keeps its passwords. A password is read from stdin only. `test` exits 1 when a sign-in fails. The user must be configured.

## WhatsApp

```bash
istota whatsapp pair [--reset]               # link the number by scanning a code
istota whatsapp restore-session --list       # the sessions that were moved aside
istota whatsapp restore-session [--date STAMP]   # put one back, the newest without --date
istota whatsapp billing-status               # whether sending stopped because Meta charged for a message
istota whatsapp billing-unblock              # send again
```

The first three are for `provider = "baileys"`, the last two for `whatsapp_cloud`.

`pair` shows a code and replaces it when WhatsApp does. While the daemon runs, it asks the daemon to pair and starts nothing itself. When no daemon answers, it starts the sidecar program itself. A sidecar that runs as a service of its own must be stopped first, because two programs on one session damage it.

**`--reset` disconnects a session that works.** It then asks you to type a phrase, in a terminal. It moves the old session aside and deletes nothing. A session that WhatsApp has already unlinked needs no `--reset` while the daemon runs.

`restore-session` refuses while the daemon answers. Stop it, and any sidecar, first. If a session is there already, it is moved aside too, after you type the phrase.

Look at Meta's billing page before `billing-unblock`: it deletes the record of the message that `billing-status` shows. See [WhatsApp](../messaging/whatsapp.md).

## Push notifications

```bash
istota push test --user USER [--message TEXT]   # send a test to the user's devices
istota push keygen [--force]                    # make the key that private previews are signed with
istota push import-key [--force] < FILE         # put a saved key back
```

`test` exits 1 when push is off, the user has no device, or a device did not get it.

`keygen` writes the key to `[push] signing_key_path` with mode 0600, and the public half beside it as `.pub`. It prints the key's id and never the key. Neither command replaces a key without `--force`. **After `--force`, every device has to enroll again before it shows private previews.** `import-key` takes an Ed25519 key as unencrypted PKCS8 PEM, from stdin only.

On the stack neither can write there. Use [`istota-stack push-key`](istota-stack.md#settings-and-credentials). See [push notifications](../notifications.md#push-delivery) and [Private push v1](../protocols/private-push-v1.md).

## Calendar

```bash
istota calendar discover                     # the calendars the bot can see, and their addresses
istota calendar test URL [--test-write]      # read today's events
```

`--test-write` also creates an event 30 days ahead and deletes it.

## Nextcloud

```bash
istota nextcloud capabilities [--raw]        # what the server supports
istota nextcloud capabilities --check NAME,NAME   # exit 1 when one is missing
istota nextcloud provision-rooms --user USER [--room NAME] [--no-seed | --reseed] [--json]
istota nextcloud provision-rooms --user USER --adopt NAME=TOKEN
```

[Nextcloud](../nextcloud.md) has the names for `--check`.

`provision-rooms` makes the Talk rooms `general`, `logs` and `alerts` for a user and sends the logs and alerts to them. The stack does this for the first admin when it starts, and keeps trying while Nextcloud does not answer: after 30 seconds, then at longer intervals up to an hour. It is safe to run again.

| Option | Effect |
|---|---|
| `--room NAME` | Repeatable. Only this room |
| `--no-seed` | Makes the rooms and does not change where logs and alerts go |
| `--reseed` | Points logs and alerts at these rooms, even when the user has others or turned the log off |
| `--adopt NAME=TOKEN` | Repeatable. Records an existing room as this one and does nothing else |
| `--json` | For a program |

A room is remembered by its token, so one that was renamed is not made a second time. When the user has left a room, it is reported as `user not a member`, and they are not invited again unless the last invitation had failed. To have a room invite the user again, forget it first, and run the command again. It then looks for a room with that name:

```bash
istota kv delete _provisioned_rooms general --user USER
```

## Key-value store

```bash
istota kv get NAMESPACE KEY -u USER [--shared]
istota kv set NAMESPACE KEY VALUE -u USER [--shared]         # VALUE is JSON
istota kv set NAMESPACE KEY -u USER --value-file FILE        # from a file
istota kv list NAMESPACE -u USER [--keys-only] [--max-value-chars N] [--shared]
istota kv delete NAMESPACE KEY -u USER [--shared]
istota kv namespaces -u USER [--shared]
istota kv shared-status -u USER              # whether this user may write the shared store
```

The answers are JSON. A key that is not there gives `{"status": "not_found"}` and exit 0.

`--shared` is the store that all users read and only admins write. `--max-value-chars` cuts long values and `--keys-only` leaves them out. Use `--value-file` for a value over 128 KiB, which the system refuses on a command line. On the stack, the file must be one the container can see.

A namespace that starts with `_` belongs to Istota. Change one only where a page tells you to. See [How to publish shared briefing content](../../how-to/operate/publish-shared-briefing-content.md).

## Web chat maintenance

```bash
istota chat backfill-history [-t TOKEN]      # bring earlier Talk messages into web chat
```

For every Talk room, or one with `-t`, it copies the messages that Istota still has from Talk into the room's history. It is safe to run again.

## Memory index

```bash
istota memory purge-program-output [--samples N]           # count, and show a few
istota memory purge-program-output --apply                 # delete
istota memory compact                                      # how much of the database is empty space
istota memory compact --apply                              # give it back, with nothing using the database
istota memory review-facts -u USER --plan FILE [--limit N] # have a model propose which old facts to end
istota memory review-facts -u USER --apply FILE            # end the ones left in the file
```

Older releases put the output of skill and command jobs into the memory search. This finds it. Read the counts and the samples before `--apply`, which cannot be undone. Output that is older than the kept tasks and does not come from the feeds job is not found.

### memory compact

What is deleted from the memory search leaves empty space in the main database, `istota.db`, and the file does not shrink by itself. `compact` prints how much there is, and changes nothing. It can run while Istota does.

| Line | What it says |
|---|---|
| `database file` | The size of the file, and the pages in it that are free. SQLite uses free pages again |
| `vectors` | How many places for a passage's vector are in use. The empty ones are not used again |
| `text index` | The size of the word index. How much of it is left over from deleted entries is not known before `--apply` |
| `free space` | What `--apply` needs on the database's disk, and what is free. It needs twice the size of the pages in use, plus 64 MiB |

The last line says whether `--apply` would run now, and why not. When there is little to give back, it says that too.

`--apply` packs the vectors and the word index, checks both, and rewrites the file without its empty pages. No memory is lost or changed. The daemon and the web process must be stopped first. **On the stack, use [`istota-stack compact`](istota-stack.md#compact)**, which stops and starts them: from inside a container, this command cannot see a daemon that runs in another one.

| Exit code | Meaning |
|---|---|
| 0 | Done, or reported |
| 1 | Failed. The database can still be used, and the command run again. When something still has the database open, the message says so |
| 2 | Refused, and nothing was written: the daemon is running, there is too little free space, the vectors cannot be read because `sqlite-vec` does not load, or another `compact` is running |

### memory review-facts

Goes through a user's [facts that nobody has confirmed for a while](../memory.md#the-review-of-old-facts), in two steps with a file between them.

`--plan` sends them to the model in batches of 60, the oldest first, and writes the ends it proposes to a new file. No fact is changed. `--limit` stops after that many facts. A file that exists is refused.

```json
[
  {
    "apply": true,
    "id": 58,
    "fact": "alice works_on garden shed",
    "confirmed": "2026-05-04",
    "source": "extracted",
    "reason": "finished in June",
    "replaced_by": {"id": 91, "fact": "alice completed garden shed"}
  }
]
```

Read the file. Set `apply` to `false`, or delete the entry, where a fact should stay. Leave the other values as they are, since they are compared with what is stored. On the stack, `--plan /data/facts.json` is `/srv/app/istota/data/facts.json` on the machine.

`--apply` ends the facts that are left, as of today, and keeps them as history. There is no limit on the number, and it also ends a fact the user stated, since you have read it. An entry is skipped, and its number printed with the reason, when the fact:

- is not a current fact of that user
- has another text than the file, or its replacement has
- was confirmed again after the plan was made
- has not begun yet

**The file holds personal facts.** Only its owner can read it. Delete it when you are done.

When a plan stops halfway, the file has the ends proposed up to then and can be applied, and the message says how far it came. If it stopped before the first batch was through, there is no file. When `--apply` fails, nothing is changed.

| Exit code | Meaning |
|---|---|
| 0 | Done. Skipped entries do not change the code |
| 1 | Refused, failed, or stopped halfway, with the reason |
| 2 | Wrong arguments |

## Local models

```bash
istota local-models list [--json]            # each model: installed or in use, size, memory
istota local-models download NAME            # download it and check its checksum
istota local-models remove NAME [--force]    # delete its files
istota local-models prune [--json]           # what nothing uses, with sizes
istota local-models prune --yes              # delete it
```

These are the models that the machine runs itself: the two built-in models for [speech transcription](../transcription.md) and the one in `[transcription] model` when it is another, a detector of the spoken language, and the model for memory search. `list` gives the names. Istota pins the exact files of each model, and `download` refuses a file with another checksum. The daemon downloads the speech model it is set to, and the detector, by itself.

| State | Meaning |
|---|---|
| `in use` | The settings pick it. `not downloaded yet` after it means that the daemon still has to get it, or memory search on its first use |
| `installed, not in use` | It is there, and nothing uses it |
| `not installed` | Nothing uses it |

`remove` refuses a model in use without `--force`, and says what happens without it.

`prune` marks as unused the speech models and the detector when transcription is off, the memory search model when `[memory_search]` is off, other revisions of a model's repository, and files that an earlier release used. A model that is only not in use is listed as kept, and only `remove` deletes it.

### Where the files are

The files are in the Hugging Face cache: `/data/home/.cache/huggingface` in the stack's containers, and `HF_HOME` or `~/.cache/huggingface` in a checkout. The daemon uses the same one. Other programs on a developer's machine may share it. `remove` and `prune` touch only the repositories in the list, but another program that uses the same repository may have to download its files again.

## Bot icon

```bash
istota bot-icon set FILE                     # JPEG, PNG, WebP, GIF or HEIC
istota bot-icon show                         # type, size, digest and time
istota bot-icon clear                        # back to the Istota logo
```

The same as the Bot icon card under Admin. Until a picture is set, the bot has the Istota logo. The picture is cut to a square of 192 pixels and saved without its metadata. `[web] max_avatar_kb` limits the file. At `0`, which turns uploads in the web UI off, the default limit holds here. It does not change the bot's picture in Nextcloud.

## Experimental features

```bash
istota experimental list                     # each flag, on or off
```

See [Experimental features](../experimental-features.md).

## Money

Every command takes `-u USER`, and it is required. It is left out below. `--ledger NAME`, or `-l`, chooses a ledger where a command has it; without it the first one is used. See [Money](../modules/money.md).

### Ledgers and transactions

```bash
istota money users                           # the users of the money module
istota money list                            # the ledgers
istota money check [-l LEDGER]               # check a ledger with bean-check
istota money balances [--account ACCOUNT] [-l LEDGER]
istota money query "BQL" [-l LEDGER]
istota money report income-statement|balance-sheet [--year N] [-l LEDGER]
istota money add-transaction --date DATE --payee NAME --narration TEXT --debit ACCOUNT --credit ACCOUNT --amount N [--currency CODE] [-l LEDGER]
istota money edit-transaction --id ID [--date DATE] [--payee NAME] [--narration TEXT] [--old-account ACCOUNT --account ACCOUNT] [--old-position AMOUNT --position AMOUNT] [-l LEDGER]
istota money backfill-ids [-l LEDGER]        # give every transaction an id
istota money rename-account OLD NEW [--merge] [--all-ledgers] [--dry-run] [-l LEDGER]
istota money lots SYMBOL [-l LEDGER]         # needs the flag money_tax
istota money wash-sales [--year N] [-l LEDGER]   # needs the flag money_wash_sales
```

`rename-account` changes the account in the ledger and in everything the money module stores. Look at `--dry-run` first. `--merge` allows a new name that is already in use, and **two merged accounts cannot be told apart afterwards**. The flags are in [Experimental features](../experimental-features.md).

```bash
istota money ledgers list
istota money ledgers add --name NAME [--title TEXT] [--currency CODE] [--starter]
istota money ledgers order NAME NAME …       # the first is the default
istota money ledgers archive --name NAME
istota money ledgers unarchive --name NAME
istota money ledgers tax (--name NAME | --clear)       # the ledger that tax estimates read
istota money ledgers transfers --name NAME (--show | --hide)   # transfers on its Transactions page
```

### Importing

```bash
istota money import-file FILE [--source NAME] [--account NAME] [--map ACCOUNT=ACCOUNT] [--dry-run] [--yes]
istota money import-csv FILE --account ACCOUNT [--tag TAG] [--exclude-tag TAG] [-l LEDGER]
istota money review list [--flag FLAG] [--batch ID] [--limit N]
istota money review accept ID …
istota money import-accounts list [--source NAME]
istota money import-accounts add --source-account NAME [--source NAME] [--label TEXT] [--ledger-account LEDGER=ACCOUNT] [--starts-on DATE] [--ends-on DATE] [--replaces ID] [--monarch-account NAME] [--currency CODE] [--tag NAME | --no-tags] [--enabled | --disabled]
istota money import-accounts update --id ID [the options of add]
istota money import-accounts remove --id ID
istota money ledger-routes list
istota money ledger-routes set --ledger LEDGER --takes all|tagged|none [--tag TAG] [--default-contra ACCOUNT] [--hold-model-routing | --no-hold-model-routing]
```

`import-file` takes a Fidelity Full View export, a standard CSV, an OFX or QFX statement, or a file whose layout is saved. It prints a preview and imports nothing without `--yes`. It calls no model, so it refuses any other file. `import-csv` is for a CSV export from Monarch. `--account` names the account when the file does not, and `--map` is repeatable. See [files that can be imported](../modules/money-transactions.md#files-that-can-be-imported).

`review` is for imported rows that wait: `--flag` is `any` or one of `possible_duplicate`, `unmapped_account`, `split_unfit`, `source_changed`, `source_missing`, `held`, `model_unsure`, `uncategorized`, `model`, `diverged`. `import-accounts` connects the accounts of an export to accounts in the ledgers, and `ledger-routes` says what each ledger takes from imports. Rows before `--starts-on`, and on or after `--ends-on`, are not imported.

### Monarch

```bash
istota money sync-monarch [--dry-run] [--match-invoices | --no-match-invoices] [--tolerance N] [-l LEDGER]
istota money debug-monarch                   # check the connection
istota money run-scheduled [--dry-run] [--skip-monarch] [--skip-fx] [--match-invoices | --no-match-invoices] [--tolerance N]
istota money monarch switch-to-store [--cutover DATE] [--household LEDGER] [--dry-run]
istota money monarch backfill --since DATE [--until DATE]
istota money monarch profile list
istota money monarch profile add    --name NAME [--ledger LEDGER] [--lookback-days N] [--default-account ACCOUNT] [--recategorize-account ACCOUNT]
istota money monarch profile update --name NAME [the options of add]
istota money monarch profile remove --name NAME
istota money monarch account-map list  (--profile NAME | --global)
istota money monarch account-map set   (--profile NAME | --global) --monarch-name NAME --account ACCOUNT
istota money monarch account-map unset (--profile NAME | --global) --monarch-name NAME
istota money monarch category-map list  (--profile NAME | --global)
istota money monarch category-map set   (--profile NAME | --global) --category NAME --account ACCOUNT
istota money monarch category-map unset (--profile NAME | --global) --category NAME
istota money monarch tag-filter list   (--profile NAME | --global)
istota money monarch tag-filter add    (--profile NAME | --global) --kind include|exclude --tag TAG
istota money monarch tag-filter remove (--profile NAME | --global) --kind include|exclude --tag TAG
```

`run-scheduled` is what the daily job runs: the sync, exchange rates and due invoices. **`switch-to-store` cannot be undone.** `--dry-run` prints the plan and each check that fails. `backfill` then fetches the older months, and goes on where a stopped run left off. See [Monarch into the store](../../how-to/records/sync-with-monarch.md#move-an-older-install-to-the-store).

### Rules, categories and tags

```bash
istota money rules list [--source NAME] [--origin user|migrated|seed] [--search TEXT] [--enabled-only]
istota money rules add --source NAME [--when FIELD:OP:VALUE …] [--then TYPE[:ARG] …] [--name NAME] [--priority N] [--note TEXT] [--hint | --no-hint] [--disabled]
istota money rules update --id ID [the options of add] [--enable | --disable]
istota money rules remove --id ID
istota money rules test --ledger LEDGER --source NAME [--description TEXT] [--payee NAME] [--category NAME] [--subcategory NAME] [--type TYPE] [--account NAME] [--notes TEXT] [--ledger-account ACCOUNT] [--amount N] [--tag TAG]
istota money rules preview --source NAME [--when FIELD:OP:VALUE] [--since DATE] [--limit N] [--offset N]
istota money rules coverage [--field category|account] [--profile NAME] [--limit N]
istota money categories list [--active-only]
istota money categories add --name NAME --kind expense|income|transfer [--group NAME] [--account ACCOUNT] [--ledger-account LEDGER=ACCOUNT] [--note TEXT]
istota money categories update --id ID [the options of add] [--clear-ledger-account LEDGER]
istota money categories archive --id ID [--undo]
istota money categories delete --id ID
istota money categories import-accounts --ledger LEDGER --account ACCOUNT   # --account is repeatable
istota money categories convert-monarch [--check PLAN.json | --apply PLAN.json | --revert]
istota money tags list [--active-only]
istota money tags add --name NAME [--color neutral|danger|warn|success|info|partial] [--description TEXT]
istota money tags update --name NAME [--rename NAME] [--color COLOR] [--description TEXT]
istota money tags archive --name NAME [--undo]
istota money tags remove --name NAME
```

`rules` changes the [transaction rules](../modules/money-transactions.md#rules) that every import uses.

- `--when` is a condition, such as `amount:between:10..50`, and `--then` an action. Both are repeatable, and all conditions must match. On `update`, `--when` replaces every condition and `--then` every action.
- `--source` is the name of an importer, such as `monarch-api`. `''` is any.
- A rule with a lower `--priority` runs first, from 0 to 9999. The default is 100.
- With `--hint`, the rule only suggests, and the classifier may change what it set.
- Actions: `skip[:LEDGER]`, `rename:NAME`, `category:LABEL`, `notes:TEXT`, `tags:A,B`, `book:[LEDGER:]posting|contra:ACCOUNT` and `split:PART|PART…`.
- A part of a split is `50%`, `40.00` or `rest`, then optional `;category=LABEL`, `;tags=A,B` and `;skip=LEDGER,LEDGER`. Exactly one part is `rest`. A split cannot be a hint. See [Splitting a transaction](../modules/money-transactions.md#splits).

```bash
istota money rules add -u alice --source '' --when description:contains:GITHUB \
    --then "category:Business › Software" --then tags:business --then rename:GitHub
```

`test` classifies and books a transaction that you describe, and shows why. It imports nothing. Without `--amount` it uses -100.00. `preview` counts the stored rows that match. `coverage` lists the values that recent imports had and where each was booked.

A category or a tag that a rule uses cannot be deleted. Archive it: it goes out of the menus and the rules keep it.

`convert-monarch` without an option prints a plan that turns the rules for Monarch categories into categories. `--check` checks a plan you edited, `--apply` applies it, and `--revert` puts the rules back.

### Invoices and work

```bash
istota money invoice generate [--period PERIOD] [--client KEY] [--entity KEY] [--entry ID] [--dry-run]
istota money invoice list [--client KEY] [--all] [--active]
istota money invoice create CLIENT_KEY [--service KEY] [--qty N] [--description TEXT] [--item ITEM] [--entity KEY]
istota money invoice paid NUMBER --date DATE [--bank ACCOUNT] [--no-post] [-l LEDGER]
istota money invoice unpaid NUMBER
istota money invoice void NUMBER [--reason TEXT] [--replaced-by NUMBER] [--force] [--delete-pdf]
istota money invoice record-void NUMBER --client KEY --date DATE --total N --voided-on DATE [--entity KEY] [--reason TEXT] [--replaced-by NUMBER] [--was-paid]
istota money invoice match NUMBER [TRANSACTION_ID] [--tolerance N]
istota money invoice matches [--invoice NUMBER]
istota money invoice review list [--all]
istota money invoice review settle TRANSACTION_ID --invoice NUMBER
istota money invoice review dismiss TRANSACTION_ID
istota money work list [--client KEY] [--period PERIOD] [--uninvoiced] [--invoiced]
istota money work add --date DATE --client KEY --service KEY [--qty N] [--amount N] [--discount N] [--description TEXT] [--entity KEY] [--separate | --no-separate]
istota money work update ENTRY_ID [the options of add] [--invoice NUMBER]
istota money work remove ENTRY_ID
istota money work export [--format csv|json] [--year N] [--out FILE]
istota money work migrate [--dry-run]        # move entries from the old file into the database
istota money work backfill-ids
istota money fx sync [--backfill-days N]     # fetch exchange rates
istota money fx show [--source ECB|NBP] [--currency CODE] [--date DATE]
istota money revenue-register --entity KEY [--year N] [--format table|json|csv]   # the register of a Polish entity
```

```bash
istota money client list [--format table|json|toml]
istota money client add --key KEY [--name NAME] [--address TEXT] [--email ADDRESS] [--country CODE] [--tax-id ID] [--vat-id ID] [--is-business | --no-is-business] \
    [--entity KEY] [--currency CODE] [--vat-treatment NAME] [--invoice-language TAG] [--terms TEXT] [--ar-account ACCOUNT] \
    [--schedule NAME] [--day N] [--reminder-days N] [--notifications NAME] [--days-until-overdue N] \
    [--ledger-posting | --no-ledger-posting] [--separate-json JSON] [--bundles-json JSON]
istota money client update --key KEY [the options of add]
istota money client remove --key KEY
istota money company list
istota money company add --key KEY [--name NAME] [--address TEXT] [--email ADDRESS] [--logo FILE] [--jurisdiction CODE] [--tax-id ID] [--vat-id ID] \
    [--vat-status NAME] [--exemption-basis TEXT] [--vat-account ACCOUNT] [--number-pattern PATTERN] [--business-start DATE] [--currency CODE] \
    [--payment-instructions TEXT] [--bank-iban IBAN] [--bank-swift CODE] [--ar-account ACCOUNT] [--bank-account ACCOUNT] \
    [--payment-detection-enabled | --no-payment-detection-enabled] [--payment-detection-ledger LEDGER] [--payment-detection-income-account ACCOUNT]
istota money company update --key KEY [the options of add]
istota money company ensure --key KEY [the options of add]   # add, or update when it exists
istota money company remove --key KEY
istota money service list
istota money service add --key KEY [--display-name NAME] [--rate N] [--type hours|days|flat|other] [--unit NAME] [--income-account ACCOUNT] [--vat-rate RATE] [--pkwiu CODE] [--ryczalt-rate RATE]
istota money service update --key KEY [the options of add]
istota money service remove --key KEY
```

An `--item` is a text in quotes and an amount. For a Polish entity it can go on with the unit, codes and rates: `--item '"Licence fee" 300 unit=szt. pkwiu=58.29 ryczalt_rate=8.5 vat_rate=8'`. `invoice create` issues the invoice at once. `invoice void` cannot be undone. `invoice paid` books the payment in the ledger, and `invoice unpaid` and a forced `invoice void` take that entry out again. What each does is in [Invoicing](../modules/money-invoicing.md), and [Polish invoices](../modules/money-invoicing.md#polish-invoices) has the fields of `company`, `client` and `service`.

### Tax

```bash
istota money tax set [OPTIONS]
istota money tax accounts [--year N]         # which accounts count as self-employment, and which none counts
istota money tax pattern list
istota money tax pattern add    --kind se_income|se_expense --pattern PATTERN
istota money tax pattern remove --kind se_income|se_expense --pattern PATTERN
istota money tax rates list
istota money tax rates set --year N [--ss-wage-base N] [--ss-rate N] [--medicare-rate N] [--se-taxable-fraction N]
istota money tax rates remove --year N
istota money tax schedule list
istota money tax schedule set --year N --jurisdiction federal|STATE --filing-status STATUS [--standard-deduction N] [--brackets-json JSON]
istota money tax schedule remove --year N --jurisdiction federal|STATE --filing-status STATUS
```

| Option of `tax set` | Sets |
|---|---|
| `--filing-status` | `single`, `mfj` (married filing jointly), `mfs` (married filing separately) or `hoh` (head of household) |
| `--tax-year N` | The year |
| `--state CODE` | The state, such as `CA`. `""` is no state tax. An unknown code is refused |
| `--w2-income`, `--w2-ss-wages`, `--w2-federal-withholding`, `--w2-state-withholding`, `--w2-months` | Your own W-2. The wages for social security (box 3) are the same as the income (box 1) unless set; `--clear-w2-ss-wages` goes back to that |
| `--spouse-w2-income`, `--spouse-w2-ss-wages`, `--spouse-w2-federal-withholding`, `--spouse-w2-state-withholding`, `--spouse-w2-months`, `--clear-spouse-w2-ss-wages` | Your spouse's W-2. It counts only when you file jointly, and is kept otherwise |
| `--spouse-se-income-ytd N` | Your spouse's own net self-employment income. Yours comes from the ledger |
| `--federal-estimated-paid`, `--state-estimated-paid` | What you paid ahead this year |
| `--enable-qbi-deduction`, `--no-qbi-deduction` | The deduction for qualified business income |
| `--prior-year-federal-tax`, `--prior-year-state-tax` | Last year's tax, for the safe harbor |
| `--prior-year-agi`, `--clear-prior-year-agi` | Last year's adjusted gross income. Over $150,000 ($75,000 for `mfs`), the federal safe harbor is 110% of last year's tax and not 100%. Without it, 110% is assumed |
| `--prior-year-state-agi`, `--clear-prior-year-state-agi` | The same for the state, read for California, Iowa and Kentucky. Without it, the federal one is used |

```bash
istota money tax set -u alice --filing-status hoh --state CA \
    --prior-year-state-tax 6200 --prior-year-state-agi 140000
istota money tax set -u alice --w2-income 90000 --w2-ss-wages 85000 \
    --spouse-w2-income 60000 --spouse-se-income-ytd 12000
```

`tax rates` holds the payroll rates of a year. `tax schedule` holds the brackets and the standard deduction for one year, place and filing status, in place of the ones that ship with Istota. An option left out of `schedule set` stays as it is, `--brackets-json null` goes back to the shipped brackets, and `remove` to both.

```bash
istota money tax rates set -u alice --year 2026 --ss-wage-base 184500
istota money tax schedule set -u alice --year 2026 --jurisdiction NY --filing-status mfj \
    --standard-deduction 16050 --brackets-json '[[0, 0.04], [100000, 0.06]]'
```

### Portfolio

```bash
istota money portfolio import FILE [--source NAME] [--dry-run] [--replace SNAPSHOT_ID]
istota money portfolio snapshots
istota money portfolio summary [--snapshot ID] [--group NAME]
istota money portfolio history [--group-by total|group|account_type|asset_class] [--group NAME]
istota money portfolio diff OLDER NEWER
istota money portfolio symbol SYMBOL
istota money portfolio delete-snapshot ID --confirmed   # cannot be undone
istota money portfolio accounts [--set-group ACCOUNT GROUP] [--set-type ACCOUNT TYPE] [--exclude ACCOUNT] [--include ACCOUNT]
istota money portfolio classifications
istota money portfolio classify SYMBOL --asset-class NAME [--sub-class NAME] [--geography NAME]
istota money portfolio autoclass
istota money portfolio unclassify SYMBOL
```

### Money settings as a file

```bash
istota money config show   [--section invoicing|tax|monarch] [--format toml|json]
istota money config export [--section NAME] [--file FILE]
istota money config diff   --file FILE [--section NAME]
istota money config import --file FILE [--section NAME] [--dry-run] [--replace] [--strict]
```

**`import --replace` empties the collections of the file's sections first**, so what the file leaves out is lost. Look at `diff` or `--dry-run` before it. `--strict` refuses a name it does not know. The income figures are three tables:

```toml
[tax.w2]                  # always your own W-2
income = 90000
ss_wages = 85000          # optional; without it, the same as income
federal_withholding = 12000
state_withholding = 4000
months = 12

[tax.spouse.w2]           # the same names
income = 60000

[tax.spouse.se]
income_ytd = 12000
```

## Doctor

```bash
istota doctor [--only PREFIX] [--scope image|deployment] [--json]
istota doctor --deep                         # with the checks that start a sandbox
istota doctor --live                         # with the check that calls the model, which costs a call
istota doctor --live --only runtime.model_execution   # that call alone
```

Each check answers `ok`, `warn`, `fail` or `skip`, with a remedy unless it is `ok`. `--only` is repeatable. It exits 1 when one fails. [Doctor checks](../doctor-checks.md) lists them.

## Database

```bash
istota init                                  # create the database, or bring it up to date
istota init --check-schema                   # whether this release can run it; writes nothing
istota init --relocate-rooms --scheduler-stopped
```

The stack runs `init` when it starts. It exits 3 and writes nothing when a newer release has changed the database. `--relocate-rooms` belongs to [the upgrade from an old release](../../how-to/operate/upgrade-from-an-old-release.md#if-rooms-still-have-their-old-identities). **Stop everything that writes first.** `--scheduler-stopped` is your word that you did.

## Setup and serve

```bash
istota setup --vm-dir DIR [OPTIONS]          # the questions in the terminal
istota setup --web [--local] [--force] --vm-dir DIR   # in a browser
istota setup --desktop-app --vm-dir DIR      # hand a local install to the Mac app
istota setup --forwarded-port N --vm-dir DIR # move a local install to localhost:N, nothing else
istota setup --public-address NAME --public-front cloudflare|proxy --vm-dir DIR   # a public name, nothing else
istota setup --no-public-address --vm-dir DIR   # take it away again
istota setup --snapshot DIR --vm-dir DIR     # copies for a browser setup that does not finish
istota setup --restore DIR --vm-dir DIR
```

**On an install, run [`istota-stack setup`](istota-stack.md#setup) instead.** It runs this command in the image and does what has to follow. Outside the image, `istota setup` refuses and writes nothing.

[Setup questions](../setup-questions.md#in-the-terminal) lists the options that answer a question: `--bot-name`, `--user`, `--display-name`, `--timezone`, `--user-email`, `--hostname`, `--ingress`, `--upstream-proxy`, `--listen-addr`, `--listen-port`, `--tls-cert-source`, `--nextcloud-url`, `--nextcloud-public-url`, `--nextcloud-user`, `--nextcloud-dav-prefix`, `--no-nextcloud-auto-share`, `--no-talk`, `--oauth-client-id`, `--brain`, `--native-provider`, `--native-provider-kind`, `--native-base-url`, `--native-model`, `--native-model-fast`, `--native-model-general`, `--native-model-smart`, `--anthropic-model-listing-key-file`, `--email`, `--email-provider`, `--imap-host`, `--imap-port`, `--imap-user`, `--smtp-host`, `--smtp-port`, `--bot-email`, `--authserv-id`, `--caldav-url`, `--caldav-username`, `--location`, `--no-money`, `--no-health`, `--no-feeds`, `--no-briefings`, `--developer`, `--speech-model`, `--profile`, `--vpn-provider`, `--vpn-address`, `--vpn-use`, `--vpn-host`, `--vpn-direct-host`, `--vpn-when-down`, `--vpn-country`, `--vpn-city`, `--vpn-relay`, `--vpn-endpoint`, `--vpn-public-key` and `--no-vpn`. The others:

| Option | Effect |
|---|---|
| `--yes` | Asks nothing. Takes the options and, for the rest, the defaults or the present answers |
| `--force` | Changes an install that is set up. The old `config.toml` is kept as `config.toml.bak.<time>`, the newest ten |
| `--workspace mount\|local` | With a Nextcloud: whether the workspace is in the bot's Nextcloud files (the default) or on the server |
| `--storage local\|host-folder` | Without one: the server's disk, or the folder that a Mac shares. A later run keeps it |
| `--no-email-login` | No sign-in with an email address |
| `--data-dir DIR` | The state directory. `/data` in the image |
| `--public-address NAME` | Writes the [public name](../configuration/core.md#site) of a local install and changes nothing else. Exits 0 when it was so already, 3 when it changed, 78 when it was refused and 1 when it failed |
| `--public-front cloudflare\|proxy` | With it: whether the stack runs a Cloudflare tunnel, or a front of your own is there |
| `--no-public-address` | Takes the public name away, with the same exit codes |
| `--shape container` | Which kind of install to set up. The image sets it, and there is no other |

```bash
istota serve [--host HOST] [--port N] [--env-file FILE]   # the scheduler and the web server in one process
```

For [development on a checkout](../../development/setup.md), not for an install. It listens on `127.0.0.1` and the port of `[web]`. The file with environment variables is `istota.env` beside the configuration file unless you name another.

There is no `istota update`. The stack is updated with [`istota-stack update`](istota-stack.md#update-and-rollback).

## Claude CLI credentials

```bash
istota cli-auth sync-credentials-file        # make ~/.claude/.credentials.json match the settings
```

The daemon's container runs this when it starts. With `auth = "subscription"` and a token it writes the file with mode 0600. Otherwise it deletes the file. It prints which it did, and never the token. See [`auth`](../configuration/models-and-brain.md#brainclaude_code).

## Devboxes

```bash
istota devbox compose-file [--state-dir DIR]   # print the compose file of the devboxes
```

`istota-stack` runs this for [the devboxes](../stack.md#devboxes) in `[devbox] users`. It also makes each user's repository folder. `--state-dir` is the machine's folder behind `/data`. It exits 1 when a socket folder or `repos_dir` is outside `/data`.

## Workspace

```bash
istota workspace localize --from DIR --to DIR --scheduler-stopped [--resume] [--dry-run] [--check] [--report FILE]
istota workspace localize-config [--workspace DIR] [--check]
istota workspace moved-note --from DIR [--remove]
istota workspace reindex --forget-root DIR
```

**Use [`istota-stack localize-workspace`](istota-stack.md#what-localize-workspace-does)**, which runs these four in order with the stack stopped. `--scheduler-stopped` is your word that nothing writes to the workspace.

| Command | What it does | Exit codes |
|---|---|---|
| `localize` | Copies the workspace. `--resume` continues and keeps a file of equal size and time. `--check` only says whether it would start. The report is a JSON file beside the copy | 0 copied, 1 refused, 2 copied with some left out, 3 stopped by a disk error |
| `localize-config` | Points `config.toml` at the copy, `/data/workspace` by default. The old file stays as `config.toml.pre-localize` | 0, or 1 refused |
| `moved-note` | Puts a `MOVED.md` into each user's old folder, or takes them out. Refused while the configuration still names that folder | 0, 1 refused, 2 when a user's own `MOVED.md` was left alone or a note could not be written |
| `reindex` | Builds the memory index on the new folder and forgets the old one. Refused while the workspace is a mount that is not there | 0, 1 refused with nothing deleted, 3 when the mount went away or a file could not be read partway. Fix that and run it again |

## Migrations into the stack

```bash
istota migrate workspace-paths [-c FILE] [--map OLD=NEW] [--old-home DIR] [--dry-run]
istota migrate role-vars --old-vars FILE -o FILE [--config FILE] [--host-env FILE] [--stack-env FILE] [--rclone-conf FILE]
istota migrate role-vars --host-env FILE [--stack-env FILE] -o FILE|-
istota migrate import-bare-metal --source DIR --ingress direct|proxied|local [--config FILE] [--secrets-dir DIR] [--rehearsal] [--rewrite-workspace] [--emit-plan FILE] [--dry-run | --list]
istota migrate restore-workspace [--date DATE] [--force] [--workspace DIR] [--config-dir DIR] [--data-dir DIR] [--vm-dir DIR]
istota migrate import-standalone --source DIR --hostname HOST [--config FILE] [--vm-dir DIR] [--secrets-dir DIR] [--dry-run]
```

You run the first two. `workspace-paths` changes the old machine's paths in the users' `CRON.md`, scripts and prompts, and keeps each file it changes as `.pre-migration`. `role-vars` is for an install that Ansible manages: with `--old-vars` it writes the variables of the new role from those of the old one, **with the credentials in it**, to a file with mode 0600. Without it, it prints only the machine's settings, which hold no credentials.

`istota-stack` runs the other three, in a container of their own while the stack is down: [`import-bare-metal`](istota-stack.md#moving-an-install-in), `restore` and `import-standalone`. The last two read the master key, or the old `istota.env`, from stdin. They exit 0 when done, 1 when refused with nothing written, and 2 when a part is missing. See [How to move from bare metal](../../how-to/install/move-from-bare-metal.md) and [the bare-metal import](../bare-metal-import.md).

## Used by

- [How to manage users](../../how-to/operate/manage-users.md)
- [How to manage the stack](../../how-to/operate/manage-the-stack.md)
- [How to apply and snapshot settings](../../how-to/operate/apply-and-snapshot-settings.md)
