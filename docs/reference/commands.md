# Commands

Commands prefixed with `!` are intercepted before task creation and handled synchronously — no Claude Code invocation; they execute immediately. They are **surface-agnostic**: the same set works in Nextcloud Talk, web chat, SMS and WhatsApp. SMS and a one-to-one WhatsApp chat each have a room, so a command sent from either runs against that room, and its reply is recorded there beside the command. A command sent in a WhatsApp group acts on the group's room and is answered in your own chat with the bot. The `istota repl` terminal session takes only `!stop` and `!confirm` (with its aliases); any other line starting with `!` is sent to the model as a prompt. `commands.dispatch(...)` runs each handler over a `CommandContext` and delivers the result via the resolved transport. On a push surface (Talk) the result is delivered as a new message; on a stream surface (web) it is returned inline and rendered as a text card.

## Available commands

| Command | Description |
|---|---|
| `!help` | List all available commands |
| `!stop [#ID]` | Cancel the task running in this room, or the one named by id (sets `cancel_requested` flag + SIGTERM to worker; a held task is declined instead) |
| `!steer TEXT` | Send a note to the running task without restarting it (alias: `!inject`) |
| `!retry [#ID]` | Re-run a failed or cancelled task from scratch |
| `!resume [#ID]` | Re-run a failed or cancelled task, continuing from its captured progress |
| `!status` | Show running/pending tasks and system stats |
| `!usage` | Show token usage; adds a by-brain split and the Claude Code plan's rate-limit windows for admins (hidden alias: `!limits`) |
| `!room` | Show this room's standing model/effort default, its provider and the brain it runs; `!room model ALIAS` / `!room effort LEVEL` set the first two, `!room provider ID` (admin, native rooms) the provider, `default` clears |
| `!room host` | Take over a shared room that has lost its host |
| `!room guests [off\|held\|direct]` | Show how guests are answered here; the host sets it |
| `!room speak [mention\|classifier\|off\|default]` | Show [when the bot answers](../features/shared-rooms.md#when-the-bot-speaks) a message nobody addressed to it here; the host sets it, `default` follows the deployment |
| `!room disposition [reserved\|friendly\|default]` | Show or set the classifier's [disposition](../features/shared-rooms.md#when-the-bot-speaks) for this room; the host sets it, `default` follows the deployment |
| `!room group [ID\|none]` | Show or set the [group](../features/groups.md#linking-a-room-to-a-group) this room is linked to; the host sets it |
| `!room notes [ROOM]` | In your private chat: list your shared rooms, or show [your notes](../features/shared-rooms.md#my-notes) about one by name or list number; refused in a shared, group or incognito room |
| `!<bot name> off` / `!<bot name> on` | [Switch the bot off](../features/room-veto.md) in a shared room, or ask for it back; anyone in the room, guests included |
| `!brain` | Show which brain this room runs and why; `!brain KIND` pins one (admin, and only where the operator allows it), `!brain default` clears |
| `!memory user` | Show USER.md contents |
| `!memory channel` | Show CHANNEL.md contents |
| `!memory facts [ENTITY]` | Show knowledge graph facts, optionally filtered to one subject |
| `!models` | List available model aliases and what they resolve to |
| `!cron` | List scheduled jobs with status, and `tz: <zone>` for a job with its own timezone |
| `!cron enable NAME` | Re-enable a disabled job |
| `!cron disable NAME` | Disable a job |
| `!export [markdown\|text]` | Export conversation history to a file |
| `!skills` | List available skills (grouped: available, unavailable, disabled); a skill from a plugin is tagged with its distribution |
| `!skills NAME` | Show details for a specific skill |
| `!more #TASK_ID` | Show execution trace for a completed task |
| `!search QUERY` | Search conversation history via memory index + Talk API |
| `!trust [EMAIL]` | List trusted email addresses, or add one — trust runs in both directions (see below) |
| `!untrust EMAIL` | Remove a runtime trusted email address, in both directions |
| `!flagged` | List email senders flagged for suspected prompt injection, and which are held (private conversations only) |
| `!unflag EMAIL` | Clear the suspected-injection flags on an email sender (private conversations only) |
| `!drafts` | List outbound mail held for your approval, with ids |
| `!drafts send ID` | Release one held draft (id optional when exactly one is waiting) |
| `!drafts discard ID` | Bin one held draft |
| `!confirm [#ID] [no\|trust]` | Answer a task parked in `pending_confirmation` — approve it, discard it with `no`, or approve and trust the sender with `trust` (hidden aliases: `!yes`, `!y`, `!approve`, `!no`, `!n`, `!decline`, `!reject`) |
| `!relay reply RELAY_ID TEXT` | Answer a [relay question](../features/relay.md) with exactly TEXT, from the room, WhatsApp or SMS conversation it reached you in |
| `!relay list` / `!relay show RELAY_ID` | List your relays, or show one with its approval and any retained answer |
| `!relay cancel RELAY_ID` | Cancel a relay question you asked that has not been answered |
| `!relay block USER_ID` / `!relay unblock USER_ID` | Stop or allow again relay questions from that user; blocking closes their unanswered ones |
| `!relay blocked` | List who you have blocked |
| `!arr search film\|show\|album TITLE` | Look a title up in the [arr stack](../features/servarr.md#requesting-from-a-command) and list each result with the id to add it by |
| `!arr add film\|show\|album ID [MONITOR]` | Request a film (TMDB id), show (TVDB id, optional monitor mode) or album (MusicBrainz id) with the stack's defaults |
| `!arr add film\|show\|album N [MONITOR]` | Request result N of your last search of that kind in this room |

## Answering a held task

A task held for your approval — inbound mail from an unknown sender, or a question the model asked mid-run — is answered with `!confirm`, from any surface, the `istota repl` session included. It replaced a Talk-only path where a plain "yes" was intercepted before task creation: typing "yes" in web chat just started a new task, so a gated email was unanswerable there.

`!yes` / `!no` and the rest are aliases on the same handler, so a decline is not a different command to learn. The verb can come from either half: `!no 41` and `!confirm 41 no` are the same thing.

A bare `!confirm` acts only when **exactly one** question is open. With several it lists them and does nothing — the held task is untrusted inbound mail, and approving the wrong one is the misfire the gate exists to prevent. A contradiction is refused rather than resolved: `!no 41 trust` says two different things and gets an explanation, not an approval.

The same items appear behind the [notification bell](../features/notifications.md) in the web UI, and answering in one place closes them everywhere.

## Cancelling a task

A bare `!stop` is **room-scoped**: it cancels your most recent active task in the room you typed it in, the same rule `!steer` follows. It used to take your newest active task anywhere, which on a deployment running scheduled jobs is a race you cannot see — a background task queued between your message and your `!stop` wins, and cancelling it is invisible because it is in no room.

When nothing is active in the room, `!stop` lists your other active tasks with their ids rather than reaching for one. `!stop <task-id>` (a `#` prefix is fine) cancels that task wherever it is running, which is how you kill a runaway background job; it is your own tasks only, unless you are an admin. A non-numeric argument gets the usage line — `!stop please` cancels nothing.

A task held for confirmation is **discarded** rather than flagged, since a parked task has no worker to receive a cancellation.

`!stop` works in the `istota repl` session too. The session does not read a line while its own turn runs, so that turn is stopped with Ctrl-C; `!stop` there is for a held task or for one running elsewhere.

## Steering a running task

`!steer <text>` (alias `!inject`) is the additive counterpart to `!stop`: instead of cancelling, the note reaches the model at its next loop boundary as an extra user turn, so it adjusts course without discarding work in progress. The steer is written to the room transcript (display-only) and to the running task's live event log, so a reconnecting web client sees that it landed.

It is room-scoped — it targets your most recent `running`/`locked` task in the room you send it from. A task awaiting confirmation is not steerable (reply normally instead). Steering needs a brain that can accept a mid-run turn: only the **native** brain is wired for it today, and `!steer` refuses with an explanation for `claude_code` (its stdin is closed once the prompt is sent). At most 10 pending steers may queue on one task.

## Retrying a failed task

`!retry` re-runs the most recent `failed` or `cancelled` task in the room from scratch; `!resume` re-runs it with the failed attempt's captured execution trace (tool calls and intermediate text) prepended, framed as "continue from where you left off". Both accept an explicit `!retry #1234` / `!resume #1234`. Own tasks only, unless you are an admin.

On a failed scheduled job or briefing, `!retry #1234` runs the job again from its current definition rather than copying the failed task, so a job fixed since it failed runs the fixed version. It is refused while another run of that job is queued or running, and within five minutes of the last one; `!resume` on such a task runs it from the start. A bare `!retry` only looks at the room's interactive tasks. In web chat, a failed turn has Retry and Continue buttons that do the same as `!retry` and `!resume`, and a job that fails for good puts a Run now button in the notification bell.

Each creates a **new** task rather than re-queueing the old row, so the failed attempt stays intact in history and out of the automatic backoff. Delivery fields (`output_target`, model, effort, skill) are copied; attachments are not. A task that is still running is rejected (`!stop` it first), as is one that already completed. `!resume` degrades to `!retry` with a note when no usable trace was captured.

## Usage and plan limits

`!usage` reports what the deployment has been consuming, in up to three blocks. Everyone gets a **Token usage** block, headed `fleet` for an admin and with your own user id for anyone else, carrying rows, tokens, cache hit rate and cost over the last 24 hours and the last 30 days. The other two blocks are admin-only: **By brain**, the 30-day split that answers which brain is spending, and **Claude Code subscription**, the plan's rate-limit windows drawn as 20-character bars with their reset times. A non-admin's Token usage block is filtered to their own rows and the other two are simply absent, with nothing saying they were withheld, the same way `!status` omits its `**System:**` block. The subscription is one credential for the whole deployment, so on a multi-user install the fleet totals and the plan are the operator's business.

The plan block is the answer to the dash in the cost column above it. A currency figure appears only where the cost is real money (see [cost basis](../features/usage.md#cost-basis)), so on a subscription deployment `!usage` reports tokens and no dollars, and the windows underneath supply the budget that column cannot. They render from the same cached reading as the `/admin` card and the `runtime.subscription_usage` doctor check — the handler issues no request of its own, and within the cache TTL no request happens at all. Reset times are absolute and in your own timezone, resolved live from your profile rather than from the zone the daemon booted with; a missing or unreadable timezone falls back to UTC and the line says so. An `Extra usage:` line appears only when pay-as-you-go credits are enabled on the account. A `_Reading is … old._` footer appears whenever the number is more than a minute old, which with a shared thirty-minute cache is most of the time — it is there so an admin deciding whether to start a long run can tell a live percentage from a half-hour-old one, and it does not mean anything is wrong.

That block appears when a reading is available, not when `brain.kind` is `claude_code`. A `native` deployment with a `claude_code` fallback burns the same plan and is the case that most needs the number, and a `source_type_overrides` entry makes the configured brain a poor proxy in the other direction too. With no reading the block is omitted silently: a chat reply is not where an unreachable diagnostic endpoint gets reported, and `istota doctor` says so properly. `!limits` is a hidden alias for the whole command rather than for that one block — it runs the same handler and filters nothing, because the token totals directly above the windows are half the answer to "how much headroom is left".

## Room model default

`!room` shows the room's standing model/effort default; `!room model <alias>` and `!room effort <level>` set it, and `default` clears it. The default lives on the shared room registry, so it applies to every message in that room on Talk, web and, for an SMS or WhatsApp room, texts, and to every participant. Precedence: an inline `!model` prefix wins over the room default, which wins over the instance `model` config.

`!room provider` shows which provider a native room runs on and the providers it may use; `!room provider <id>` moves it to one `[brain.native] providers` lists, and `!room provider default` back to native's default. It is admin-only, because the provider decides whose key the room is billed to. The room keeps its model only if the new provider has it; a move that would leave the room with no model and no default model for that provider is refused. An admin's `!room model <provider>/<id>` sets the provider and the model together; anyone else picks a model of the room's current provider. See [Models and providers](../configuration/models.md#a-rooms-provider).

## Shared rooms

`!room share` and `!room unshare` are retired: a member's turn in a shared room uses everything they can reach, and the commands say so.

`!room host` claims a room whose host has left; until someone does, the room records and answers nobody. `!room guests` shows whether a guest's message is answered directly, held for the host's approval, or not answered; `!room guests <off|held|direct>` changes it and is the host's. `!room speak` shows whether the bot answers only when addressed (`mention`), when a small model judges the conversation calls for it (`classifier`), or on every message (`off`), and whether that is the room's own setting or the deployment's; `!room speak <mode>` sets it for this room, `!room speak default` returns it to the deployment's, and both are the host's. An email thread room has no such setting. `!room disposition` does the same for the classifier's disposition (`reserved` or `friendly`), under the same rule, and says when the room is not on the classifier, where the setting does nothing. `!room group` shows the room's group link and `!room group <id>` / `!room group none` sets or removes it, also the host's. `!room notes` lists, numbered, the shared rooms you are in and any room you have notes about; `!room notes <name or number>` shows your notes for that room. A number is the room's place in that list, which is ordered by when each room was created, so it stays the same until your list changes; only `!room notes` accepts one. It only reads: write notes from the web room menu (My notes) or by asking the bot in your private chat. In a shared room, a group's room or an incognito room, on any surface, it answers only "Use your private chat with me for your notes." and shows nothing. In a shared room the room-wide settings (`!room model`, `!room effort`, `!brain`) are the host's too, and other members see them read-only.

`!<bot name> off` uses the bot's name lowercased without spaces (`!istota off`), as the whole message. Anyone in a shared room can send it, and a guest's other commands are ignored. See [switching the bot off](../features/room-veto.md) for what it takes to come back on. While a room is off every other command there is ignored.

`!stop`, `!steer`, `!retry` and `!confirm` act only on your own tasks.

A command whose reply is about you rather than the room is refused in a shared room, in a group's room even while you are its only member (the group's later members read its history), and in an incognito room, with "Use your private chat with me to see …": `!confirm`, `!status`, `!usage`, `!memory user`, `!memory facts`, the `!cron` list, `!search`, the `!trust` list, `!drafts`, `!flagged` and `!unflag`. `!memory channel`, `!cron enable` and `!cron disable` still work there. `!more`, `!retry` and `!resume` reach a task from another room, or one from before someone in a shared room joined, only from your private chat. Every `!relay` command needs a verified private conversation.

## Room brain

`!brain` on its own reports which brain the room's turns run under and how that was decided — the room's own setting, the rule for this surface, the instance default, and what happens if the brain is unavailable. Anyone in the room can read it.

`!brain <kind>` pins the room to one brain and `!brain default` clears the pin. Both are admin-only, and the kinds on offer are whatever the operator listed under `[brain] room_selectable`, which is empty by default — so on a deployment that has not opted in, `!brain <kind>` says so and names no kinds. A pin applies to every participant's turns in that room, the way the model default does, and to Talk, web and texted turns only: mail threaded into the room, and scheduled work delivering into it, run the deployment's own answer. A scheduled job can name its own brain instead, with a `brain` field in CRON.md rather than here — same allowlist, same admin gate, and the same no-failover rule. See [scheduling](../features/scheduling.md).

Two consequences the set reply names, because neither is obvious. **A pinned room does not fail over.** If the brain it names is unavailable, a turn fails with the real reason instead of quietly being answered by the deployment's backup brain; `!brain default` restores both the inherited brain and its failover. And **switching to a brain that reads model names differently clears the room's model default**, since the stored name would not resolve under the new one — the reply says what it dropped. Switching between two brains that share a namespace keeps the pin.

Settable from the web room settings too, under the same admin gate and the same allowlist.

## Model override prefix

`!model <alias> <prompt>` is a per-task model override parsed before task creation on Talk and web chat. It is not a `!command` — it resolves the alias, sets the model (and optionally effort) on the task row, and passes the remaining text as the prompt. If the alias is unknown, it replies with usage help instead of creating a task.

Aliases are base names: role tiers (`fast`, `general`, `smart`, `classifier`, plus any operator-defined custom aliases from `[models.aliases]`), provider shortcuts (`opus`, `sonnet`, `haiku`), and `default`. Bare `opus` resolves to the current-latest Opus. Effort is an orthogonal `:effort` modifier appended to any name — `opus:high`, `smart:low`, `opus:xhigh`, with `:effort` ∈ `low|medium|high|xhigh|max`. A prior-version pin is the canonical id plus the modifier (`claude-opus-4-7:high`). Use `!models` to see the resolved alias table.

## Export

`!export` creates a conversation history file in `{bot_dir}/exports/conversations/`. First run exports all messages; subsequent runs incrementally append new messages.

Formats: `markdown` (default) or `text`.

## Trust

`!trust` manages runtime trusted email addresses (stored in the database, checked alongside config-time `trusted_email_senders` patterns). One list, two meanings: mail **from** a trusted address is processed without asking, and mail **to** it is sent without waiting for your approval under the `untrusted` outbound policy. `!untrust` reverses both. See [email](../features/email.md) for the full confirmation gate flow and [what trusting a sender means](../features/email.md#what-trusting-a-sender-means).

## Flagged senders

Mail that looked like a prompt injection attempt is recorded per address, and an address with enough flags has its mail held for your approval, even when a pattern in your trust list matches it. An address you named as trusted is not held. See [flagged senders](../features/email.md#flagged-senders).

`!flagged` lists each address with a counted flag: how many, the last flag's date, the reasons, and whether its mail is held now. `!unflag <address>` deletes all of that address's flags. Mail already held still waits for your answer. An argument with no `@` gets the usage line, and an address with no flags is told so. Approving a held mail with `!confirm` does not clear anything. Both commands refuse in a shared room, since the reply names your correspondents.

## Drafts

`!drafts` is the composer-surface half of the [outbound approval gate](../features/email.md#the-outbound-approval-gate) — mail to a recipient you have not authorized is held as an editable draft rather than sent. `!drafts` lists what is waiting with ids and recipients (Bcc by count, not by address, since even a private room's transcript can be forwarded or exported), `!drafts send <id>` releases one and `!drafts discard <id>` bins it. With exactly one draft pending the id may be omitted; with several it is required.

The command lists `pending` rows only. A draft left marked `sending` — the process died between claiming it and recording the send — is terminal and appears on the web surface alone, shown with no action offered because nobody can tell from the outside whether the mail went out. Web chat shows the same drafts as cards; see [answering a held draft](../features/email.md#answering-a-held-draft).

## Search

`!search` queries the memory search index for matching messages, and on Talk the Talk search API as well. Returns results with timestamps and conversation context.

Flags: `--since YYYY-MM-DD`, `--week`, `--memories` (memory files only), `--all` (search every room, not just this one), `--room <token>` (scope to one room; a leading `#` is stripped). Anything else is treated as query text.
