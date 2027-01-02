# Rooms and multi-user chat

This page covers how Istota models a conversation that more than one person can read, and how one inbound turn becomes a decision about who speaks, whose authority a task carries, who will read the answer, and what the task may reach. The user-facing behaviour is in [Shared rooms](../../reference/shared-rooms.md), [Groups](../../reference/groups.md) and [Relay questions](../../reference/relay.md). This page is the mechanism behind them. Those pages carry no source paths, so a change to the code below has to be carried to them by hand.

With one human in the room, most rules here change nothing. The exception is a room its group runs, which withholds ambient memory at any headcount.

## The room model

A **room** is one conversation, identified by a canonical token (`rooms.token`, conventionally `rm_…`), with one transcript in the `messages` table. A room is exposed on one or more **surfaces** through `room_bindings`, one row per surface, which maps the canonical token to that surface's own reference: a Nextcloud Talk conversation token, a web room id, a WhatsApp group JID, an email thread's root Message-ID.

Each surface answers two questions about rooms, recorded in one static table, `rooms/surfaces.py`:

| Surface | Room role | Transcript lives in |
|---|---|---|
| web | member | our `messages` table (canonical) |
| talk | member | Nextcloud (external) |
| sms, whatsapp | member | nowhere we can write as a whole (none) |
| email | guest | nowhere (none) |

- **Room role**: a `member` surface creates and owns rooms; a turn on it registers the room, binds it and adds the sender as a member. A `guest` surface (email) joins the transcript of a room that already exists and never creates one. A single-correspondent email therefore stays outside the room model.
- **Transcript view**: whether a person can open a durable place on that surface and read the whole conversation, that we can also write into. Web and Talk can. A phone thread cannot (it shows only its own half), and neither can an email thread.

Two consequences follow. An answer is fanned out to every `external` view (Talk) and is already delivered on the `canonical` one (the row is the delivery). A phone surface owns a room without being a view of it, so nothing written into a phone room ever causes a text; a text goes out only when the task came from the phone or something names `sms` or `whatsapp` explicitly. The phone-room mechanism is described in [Messaging channels](messaging.md#phone-rooms).

A room can be created on any of the five surfaces (`rooms.origin`), and a web room can later be opened in Talk, which adds a Talk binding to the same room.

## Members and participants

Two tables answer two different questions, and they are kept apart on purpose.

- **`room_members`** is sidebar membership: the Istota users who have the room in web chat, in their list or archived. Web visibility, the delete and leave rules, and the "is this user in the room" checks read it.
- **`room_participants`** is everyone who has written in the room or appears on a surface's roster, Istota user or not. Each row has a `kind`: `principal` (an Istota user who is a member), `guest` (a human who is not, including an Istota user who was never added), or `agent` (a bot, the bot itself included). It is a history, not a set: leaving stamps `left_at`, and coming back inserts a new row, so "present" means `left_at IS NULL`.

**An archive is one person's, and changes no membership.** `db.set_room_archived_for` writes a `room_dismissals` row and its copy on the person's `web_chat_rooms` handle. They stay one of the room's readers, so audience, host and reach are as before. Nothing they or others write ends it: only unarchiving does, or a new join (`db.add_room_member`). Unarchiving moves their web read cursor to the newest message. `rooms.archived` is another fact, about the room and for everybody: it is dead on its surface. No web action sets it, and such a room is in no list, Archived included.

The kind is decided in core, by `transport.participants.classify`, because it depends on membership, which no surface knows. Surfaces only report who wrote and who is on the roster: Talk through its participant sync, a WhatsApp group through the sidecar's `group_roster` frame, an email thread as the union of everyone who has been on it, web through member adds and removals.

Every stored turn records its author: `messages.author_user_id` for an Istota user, `messages.author_label` for an outside sender (already sanitized), and `messages.author_participant_id` naming the participant row.

**A room is shared** when more than one distinct human is present (`db.room_is_shared`). One person reading on both Talk and web counts once, bots do not count, and somebody who has left stops counting. `transport.participants.is_multi_human` is the one predicate the speech gate and the classifier share.

## One inbound turn

Every surface normalizes its message into an `IncomingMessage` and hands it to `transport/ingest.record_inbound`. The order is fixed, and past the veto it is **record first, then decide**.

1. The veto is checked. A room that is switched off records nothing and answers nothing: no row, no participant, no gate decision, no task (`dropped`).
2. The turn is stored as a `role='user'` row in the room's transcript, with no task yet. A duplicate is recognised and returns `replayed`.
3. The speech gate decides whether the bot answers.
4. Only if it does is a task created, linked to the stored row.

`record_inbound` returns an `InboundResult` whose `outcome` is `created`, `recorded`, `dropped` or `replayed`. A web send that the gate declines comes back to the browser as `status: "recorded"` with no task id.

Because recording does not depend on answering, the transcript holds turns nobody addressed to the bot. When someone does address it, those turns are in its context. An unanswered turn simply has no assistant row after it.

On Talk this means every human turn is recorded, guests and non-Istota users included; only the bot's own posts are skipped. An unaddressed turn in a group conversation only records, and its side effects (a `!model` prefix, a command, a relay or confirmation answer) apply only when the turn is addressed to the bot or the room has one human in it.

**Late turns are answered together** (#1009, `rooms/catch_up.py`). A turn sent more than `[whatsapp] catch_up_after_seconds` (600, `0` turns it off) before it reached the daemon, as after an outage, is recorded as usual, and its task becomes the room's catch-up task, held for `HOLD_SECONDS` (30). The next turn's task folds the held one into itself (`catch_up.gather`): one prompt with a line per message saying how long ago it was sent, the attachments carried over, and the held task deleted, so the burst gets one reply. An on-time turn joins a held catch-up and releases it. A turn joins only a held task with the same task user, guest participant and linked room, since a turn runs with its sender's reach. A late `!confirm` or one of its aliases is refused as stale rather than applied; any other late command runs as itself. WhatsApp, one-to-one and groups, is the only caller today.

## The speech gate

`rooms/speech_gate.should_speak` is a ladder; the first rung that matches decides.

| Rung | Applies to | Result |
|---|---|---|
| `agent_author` | a turn written by a bot, including our own echo | record only |
| `host_lost` | a room whose host has left | record only |
| `guest_command` | a guest's `!command` (other than the veto) | record only |
| `guest_reply_off` | a guest's turn when the room's `guest_reply` is `off` | record only |
| `loop_cap` | a guest's turn after too many bot replies with no member speaking | record only |
| `not_multi_human` | a room with one human | speak |
| `addressed` | a turn the surface detected as addressed to the bot | speak |
| `mode_off` | `[speech_gate] mode = "off"` | speak |
| `mode_mention` | `mode = "mention"` | record only |
| `classifier` | `mode = "classifier"` (the default) | the model decides; a turn with no words records only |
| `follow_up` | `classifier` under `friendly`, when the newest turn is the last-answered person's, straight after the bot, and the classifier call failed | speak, as a plain reply |
| `failed` | the classifier failed, timed out or gave no parseable verdict, or the mode is unknown | record only |

The agent rung comes first, before an explicit mention, because two bots mentioning each other is the loop it exists to stop. The `addressed` rung comes before any classifier, so a failing classifier can never make the bot unreachable. That is also why the gate can fail closed everywhere else: the cost of a wrong "no" is one retyped name.

What counts as addressed is surface-specific: a Talk @mention or a reply to one of the bot's posts (`talk.inbound.is_addressed`), `@name` (not followed by a word character or hyphen), the bot's name as the first word or a reply to one of the bot's rows on web, a mention or a reply to one of the bot's messages or the name as the first word in a WhatsApp group, and on an email thread the intake table in `threads.intake_facts` / `threads.thread_addressed`: the host's own mail asks with the bot's address (or plus address) in To or the bot named in the new text above the quoted history (`@name` anywhere, or the name as the first word of any line); anyone else's mail asks when it names the bot or when none of the host's addresses is on To or Cc, which also marks the task `host_absent`.

The classifier never runs under a database write lock. `ingest.classify_ahead` asks it on its own read connection before `record_inbound` opens its transaction, and passes the answer in on `IncomingMessage.classified`. WhatsApp groups do the same through `groups.classify_group_event`. On the `claude_code` brain in the stack, a web room's classifier runs in the daemon, because [the web container can make no namespace for the CLI](brain.md#claudecodebrain). That adds at most 0.25 s. With the daemon down, the web process gives up after 3 s, and the message is stored under the rung `failed` and not answered. The window the classifier reads is fenced as untrusted content, and its one-line reason is stored and never put into a prompt.

`[speech_gate] disposition` is a parameter of the one prompt builder, `speech_gate.build_window(turns, bot_name=, disposition=)` (ISSUE-653). `reserved` keeps three speak cases; `friendly` phrases them as examples of a turn directed at the bot, adds a turn that reacts to what the bot just said, and lets the answer carry `kind: "ack"`. Under both, three facts read off the turns are stated above the window: whether the bot's last message asked something, whether the bot wrote the turn just before the newest one, and whether the newest author is the person the bot last answered. An `ack` survives only a speaking verdict under `friendly`; the decision row records it with the disposition, and the task's room card then asks for one short line (`speech_gate.ACK_TASK_LINE`, read through `reply_kind_for_task`). An unknown disposition is `reserved`, with a warning. A reply to the bot's message (Talk parent, web reply, WhatsApp quote) is addressed and always speaks, but under `friendly` `classify_ahead(replied_to_bot=True)` still asks the classifier, and the `addressed` rung takes only its `ack`. **A follow-up under `friendly` speaks when the classifier fails** (ISSUE-670): when the bot wrote the turn just before the newest and the newest author is the person it last answered (`speech_gate.is_follow_up`, the two structural facts), `classify(follow_up=True)` turns a failed call into a plain reply under rung `follow_up`, with the failure in the row's reason, prefixed `classifier failed:`. A verdict stands as given, under rung `classifier`. The rule does not override a "no", since the friendly prompt already states both facts. A bot row carrying somebody else's words (`is_bots_own_words`) does not count as the bot's answer, and a WhatsApp guest's pending turn is labelled as its stored row is (`participants.guest_label`), never as the host. The classifier is still asked so a "thanks" stays an ack rather than becoming a full reply, so the call's latency stays. `reserved` rooms are unchanged. **An ack can be a reaction** (ISSUE-655, `rooms/ack_reaction.py`). A caller that can react after its commit (the Talk poll, a WhatsApp group on Baileys) passes `can_react`, and `record_inbound` then creates an ack's task with `scheduled_for` `HOLD_SECONDS` out and returns `held_for_reaction`. After the commit the caller sends the reaction (Talk's reaction endpoint, or the Baileys `react` frame answered by `send_result`) and calls `ack_reaction.settle`: a sent reaction deletes the held task and unstamps the turn, a failed one releases it to run as the short reply, and either way `speech_gate_decisions.reacted` records which. The emoji comes from the operator's lists (ISSUE-657): under `friendly` the classifier's ack also names an `ack_type` (`thanks`, `agreement`, `funny`, `celebration`, else `default`), carried past the commit on `InboundResult.ack_type`, and `ack_reaction.pick` takes that type's list from `[speech_gate.ack_reactions]`, else the table's `default`, else `[speech_gate] ack_reaction`, choosing within it by a hash of the inbound message id so a message seen twice gets the same emoji. The model moves only between emoji the operator listed. The decision row records `ack_type` on every ack and the emoji sent in `reaction`. A daemon that dies in between leaves the hold to expire, so the turn is still answered. Web has no reactions and replies. A bot-posted message carrying somebody else's words (the attributed repost of a web turn, reference `…:prompt`, or an approved room post, `room-post:…`) is not the bot's (`speech_gate.is_bots_own_words`).

**In a friendly room the agent is the last judge** (#675). The friendly prompt is a lenient filter: it says a yes reaches an agent that decides for itself, drops the "in passing" ban, and adds two facts (the newest message ends with the bot's name, `speech_gate.ends_with_name`; a file nobody opened was posted in the last two turns, read off the stand-in line `speech_gate.unopened_file_line`). `reserved` keeps the strict prompt. A speaking decision on the `classifier` or `follow_up` rung under `friendly` (`speech_gate.is_declinable`) creates the task with `tasks.declinable = 1`; addressed turns, `mode_off` and one-human rooms never are, and neither is a `!retry`. The room card adds `speech_gate.DECLINE_TASK_LINE`. A declinable task posts nothing before it finishes: no Talk ack or progress edits, no push subscriber, no `text_delta` and no text on the `result` frame (`registry.answer_is_stored_verbatim` answers False), and the web marks the user row `declinable` so no client follows the task, and history draws no slot for it. When the result opens with `NO_ACTION:` (`speech_gate.decline_reason`, strict where `db.scheduled_assistant_body` is loose), `process_one_task` completes the task with `result` NULL, purges its deferred files, stores and posts nothing, and writes an `agent_declined` row against the turn's `message_id` with the agent's one-line reason (`speech_gate.record_decline`). NULL rather than the reason, so neither history reader nor the transcript backfill can turn a decline into an answer. **A member's captionless file in a friendly WhatsApp group is asked about before it is placed**: `groups.classify_group_event` classifies its stand-in line (`classify_ahead(media_only=True)`, refused under `reserved` and for a guest), and `media_recipient` and the transaction read that one verdict. **Probable misses** (#656): a member's nudge in a multi-human room (`speech_gate.is_nudge`: the bot's name alone, `?`, `hello?`) writes a `probable_miss` row against the newest earlier turn whose last decision was a classifier no or an `agent_declined`, within `PROBABLE_MISS_SECONDS` (120) and with no bot row since, once per turn.

The room's mode is its own `room_policy.speech_mode` if set, else the deployment's. The host sets it with `!room speak` or the web room settings (`rooms.policy.set_speech_mode`, `speech_mode_refusal`); NULL follows the deployment. The disposition has the same per-room override (ISSUE-654): `room_policy.disposition`, set with `!room disposition` or the web room settings under `speech_mode_refusal`, read through `rooms.policy.effective_disposition` by `classify_ahead` and by `_ask_gate`, which records the effective value on the decision row. An unknown stored value is `reserved`. An email thread room defaults to `mention` even on a classifier deployment, since speaking there is a reply-all, and refuses a setting of its own. Because the override works in both directions, the classifier pre-passes (`classify_ahead`, Talk's batch pre-pass, `groups.classify_group_event`) ask `rooms.policy.classifier_in_use` (the deployment is on the classifier, or some room is) rather than the deployment's mode, and the per-room effective mode then decides. Every decision is written to `speech_gate_decisions` (rung, model, latency, a pointer to the message, never its text) and pruned after `decision_retention_days`. Settings are in [`[speech_gate]`](../../reference/configuration/messaging.md#speech_gate).

## Host, guests and authority

A room that is shared, or that a guest writes in, gets one `room_policy` row, created the first time it is needed (`rooms.policy.ensure_policy`). It holds:

- **`host_user_id`**: the creator (`rooms.origin`'s registering user) if still present, else the first present member. The host is fixed at creation. If the host leaves, the field is cleared and the room records without answering until a member runs `!room host`. A returning host has to claim it like anyone else. On WhatsApp, a host who leaves makes the bot leave the group. A room its group runs is the exception: the seat goes to one of the group's owners in the room (see [who decides and who hosts](#who-decides-and-who-hosts)).
- **`guest_reply`**: `direct` (answer in the room), `held` (propose the answer to the host privately) or `off` (record only). It defaults by surface: `direct` on Talk and web, `held` on WhatsApp and for anything else. An email thread room ignores it.
- **`max_bot_turns_without_human`** (default 3): the loop cap for guest turns.
- The veto state and the one-time announcement (below).

**A turn runs with its sender's reach.** A member's turn runs as that member. A guest's turn that the gate lets through runs as the room's host, in emissary mode: `tasks.guest_participant_id` is set, the guest's text is fenced in the prompt as `GUEST MESSAGE` (the transcript keeps it raw), every scope is withheld, the native brain's WebSearch and WebFetch are removed, deferred database operations are discarded, the task gets its own temp directory, nothing is extracted into memory, and any confirmation goes to the host privately. With `guest_reply = held` the answer becomes a proposal the host approves (`rooms.private_replies.propose_guest_reply`).

A guest's commands are ignored apart from the veto. A guest cannot stop, retry or steer a task or answer a confirmation.

## Whose assistant answers

A shared room is not bound to its host's bot. Every per-user input to a task is read for `task.user_id`, and `task.user_id` is the turn's author on a member's turn and the host only on a guest's turn.

| Input | Source | Varies per turn? |
|---|---|---|
| Per-skill overlays | that user's `{bot_dir}/config/skills/`; not loaded when `memory` is withheld (guest and unasked turns), except on a correspondent's or weak-surface turn | yes |
| Reach (skills, files, credentials) | that user's, minus the withheld scopes above | yes |
| `USER.md`, recall, knowledge facts, playbooks | not loaded in any shared room | no |
| My notes | the principal's `{bot_dir}/config/rooms/<token>.md` | yes |
| Persona | `load_persona(config)`: the operator's `{root}/PERSONA.md`, else the last good copy, else `config/persona.md` | no |
| Emissaries, guidelines, custom system prompt | `config/`, deployment-wide | no |
| Model, effort, brain | the room's own settings (host-only to change), else the deployment's | no |
| Transcript and `CHANNEL.md` | the room's, whoever joined since | no |

There is one persona per installation, the operator's, and only reach follows the principal. With a persona per user, a room with two members would change character from one message to the next under the same bot name. The operator's file sits at the file root, which is bound into no sandbox, so no user's task can write it. See [why there is one persona](../../explanation/persona-and-emissaries.md#one-persona-for-everyone).

## Audience

Every room turn records who read the room when it was written, in `tasks.audience` (`rooms.policy.audience_class`):

- `private`: one human.
- `principals`: every present human is a member.
- `mixed`: a guest is present.

The audience does not change what a member's own turn may reach. It decides what the prompt says about who is reading, keeps group material out of a mixed room, and keeps personal memory out of any shared room (below).

## What a task may reach

`rooms.scopes.withheld_for_task` is the one derivation of what a task may not reach, read from the task's own row. A **scope** is a skill whose manifest says `shared_room: private` (the default for every skill), plus two synthetic scopes: `files` (the user's workspace and per-resource mounts) and `memory` (`USER.md`, dated and recalled memories, playbooks, knowledge facts, per-skill overlays). A skill marked `shared_room: safe` is never withheld; today that is `editing`, `room`, `sensitive_actions`, `untrusted_input` and `writing`.

| Task | Withheld |
|---|---|
| A member's own turn, guest present or not | nothing |
| The user's own cron job or briefing, in a room they are a current member of | nothing |
| A guest's turn | every scope |
| A task nobody asked in a shared room (a subtask, a CLI or heartbeat task, someone else's scheduled job) | every scope |
| The host's own task in an email thread room (`rooms.scopes.is_email_thread_room`) | nothing, with ambient memory loaded |
| A correspondent's turn, in a thread room or roomless, and any subtask or retry of it (`rooms.scopes.turn_author`) | every scope but `email`, `skills`, `transcribe`, `whisper`, `markets` and the user's `correspondent_scopes`; `USER.md` and overlays load unless the host's `correspondent_user_md` resolves off |
| A weak-surface (SMS) turn, and any subtask or retry of it (`rooms.scopes.is_weak_turn`) | every scope but `assignment`, `calendar`, `markets`, `skills`, `transcribe`, `whisper`, `webui` and the user's `weak_turn_scopes`; `USER.md` and overlays still load, the native web tools stay |

The withheld set is applied at every seam that grants reach: the skill index and selection, the skill proxy's allowed CLIs, setup-env hooks, identity environment, the vault, and the sandbox mount plan. A restricted task gets no workspace bind without `files`, its own temp and deferred-op directory, and Talk writes that check the live roster. No task, restricted or not, binds the bot's shared Talk folder; a task's own attachments are copied in read-only. The details are in [the task sandbox](../../reference/sandbox.md#tasks-with-less) and `.claude/rules/sandbox.md`.

Without bubblewrap (`istota serve` on macOS), withholding removes the scope from the prompt, the skill list and the environment, but the task's own file tools can still reach the host's workspace. `istota doctor` reports this as `security.room_scope_confinement`.

**Ambient memory is left out of every shared room**, whatever the turn. A member's turn there does not load `USER.md`, dated memories, recall, knowledge facts or playbooks into the prompt (`executor._ambient_memory_off`), since those arrive without being asked for. The memory skill still works when asked. A room its group runs (`db.is_group_run_room`) leaves ambient memory out at any headcount, one member included, because its history is read by future members (`rooms.scopes.ambient_memory_off`); the task's `is_group_chat` flag and the group set are left as they are, so a one-member group room still loads its own group's notebook.

## What the model is told

The prompt has two halves (see [executor](executor.md)). In a shared room the system half carries a **room card** (`executor.room_card`) in place of the old one-line group notice. It is built from tables, never from model output, and lists:

- who reads the room: members by Istota user id, guests as a count, never a display name;
- the room's standing rule: each member's turn runs as that member, with their own reach, a confirmation goes to the asker's own private chat with the bot, and what happens to a guest's message under the room's `guest_reply` (answered as the host with nothing beyond the reply, that reply held for the host's approval, or recorded and not answered). This line is on every card, so a model asked to explain the room does not generalise this turn's principal into the room's owner or invent an approval rule;
- whom the bot is acting for on this turn, and who hosts;
- what this turn reaches, and on a restricted turn what is withheld;
- the private-reply verbs (`istota-skill room whisper`, `room answer-privately`) when the `room` CLI is available;
- on a member's turn, what to do with a personal question (their health, money, private mail, what the bot knows about them) or a request for a private answer: never answer it in the room and never ask first, but run `room answer-privately` and tell the room briefly, or, without the `room` CLI, tell them to ask in their private chat. The rule is on the card because the `room` skill body, which says the same, loads only when a trigger word selects it (ISSUE-966);
- that the room's `CHANNEL.md` is read by everyone, and that a member's private notes are never read or written in the room.

A guest turn's header says the bot is answering a guest on the host's behalf, and that the guest's words are data.

In the user half:

- Other participants' turns in history are fenced as `ROOM PARTICIPANT MESSAGE`, so a co-member cannot steer a turn that runs with your reach. A quoted reply is fenced as `QUOTED MESSAGE` in a room several people have written in. The bot's own earlier answers are not fenced.
- `CHANNEL.md` of a room more than one human has ever been in (`db.room_was_ever_shared`, which counts people who have since left) is fenced as room notes rather than instructions, and recall in such a room drops the re-indexed copy and fences dated channel memories.
- A principal speaking in a shared room, or a guest turn running as a present host when `guest_reply` is not `direct`, gets that principal's My notes about the room.
- A linked turn in a private room gets the shared room's recent transcript, fenced (see [private replies](#private-replies)).

## Audience epochs

When someone joins a room that others already read, `room_epochs` records it: the next epoch number, the reason and the person. **An epoch hides nothing.** Every reader of a room's own history (conversation context, the reply parent, memory search, the classifier's window, memory extraction) uses all of it, on every surface. Two things still read the table: a location share is tied to the epoch it was approved under (`location.sharing`), and removing an account looks for a trace that somebody else was in the room (`maintenance.removal_archive`). The `after_*` columns are unused: nothing reads or writes them.

**A turn from before the room was shared is cut to the transcript.** While one person alone read a room, its turns could use their memory and mail, and a task row keeps more than was posted: `actions_taken`, the execution trace, a result that differs from the post, a job's prompt. `db.turns_before_sharing` names those turns, from `tasks.audience`, else from who was in the room when the task was created, or, once retention deleted the task, when its first message was written. `db.turns_as_the_room_shows` replaces their text with the `messages` bodies, drops their actions, and drops a turn with no answer in the transcript. It applies to the context, a quoted job post and channel extraction once others read the room. The Talk context drops only the actions, since its text is the conversation's own, `db.drop_unshown_turns` does the same for `memory_search search`, and `!more`, `!retry` and `!resume` refuse such a task there. A group's own room has no such turns.

**So is every job, briefing and subtask.** Nobody in the room wrote the prompt, and the answer can go to another place than the room they run in. `db.turns_cut_to_transcript` adds them to the turns above, and the readers ask that. A room counts as read by others when it is shared, and a group's own room always does (`db.others_read_room`). In such a room the scheduler writes no `channel:` index entry for a job whose answer the transcript does not hold (`db.unposted_jobs`), and no transcript row for one posted to another Talk room. The daily maintenance removes the entries of jobs and briefings made before the room was shared (`memory.search.forget_unposted_jobs`). In a private room the owner's jobs stay whole.

**People are held to it as well.** `db.turns_hidden_from` is the same boundary for one viewer, who keeps the turns of their own tasks. Every chat route that can return a trace asks it through `webui.app._traces_hidden`, and gives anyone else, an admin included, the stored answer alone. `!export` and `!search` pass their user as `viewer`. So does the bot in a room with one reader left, for the time when the room was somebody else's.

A Talk or WhatsApp join and anyone newly copied on a mail are recorded. A web add (`acknowledged`) is not. The first roster a room is seen with is a baseline (`epoch = 0`), not a join. An epoch records its joiner by the spelling they had when they joined, so a guest later linked to a user (a WhatsApp group member whose number is mapped, by a roster or by their own message) goes through `db.bind_room_participant_user`, which rewrites their epochs, and a veto they hold, to `u:<user>`. Their first turn after the link is not a second join.

## Private replies

What a shared room has for one member (a confirmation, a whisper, a held guest proposal, a private answer) goes to that member's own existing private room, in `rooms/private_replies.py`. Nothing creates a room for it.

**The resolver.** `private_room_for(conn, config, user_id, about_token)` tries the private room on the shared room's own surface first: the member's private WhatsApp room for a WhatsApp group, the first private Talk room among the configured default and the default-room candidates for a Talk room, the default web room for a web-only room. An email thread room has no such room and starts at the fallback, which is web, Talk, WhatsApp in that order. The default web room is never one the person archived. Every candidate is re-checked by `db.is_private_room_of` (not dead on its surface, the user its only member, no phone binding except for the WhatsApp step), the predicate the relay's default-room destination uses too. SMS is never a destination. `None` means the bell.

**Record, then send.** `deliver_private` runs in the caller's transaction and writes one `role='system'` row into the member's room, tagged `messages.about_room_token` and keyed `private-<kind>:<reference>`; the `delivery_reference` index is global, so a retry returns the first row. `send_private` runs after commit with its own connections and never raises: a Talk post after the live audience check, with the Talk id stamped on the row so a Talk reply resolves to it; a WhatsApp send keyed `private-reply:<messages.id>:<delivery reference>`, so a row that reuses a deleted row's id is still sent. Nothing is mailed, an email-thread parent included: the private room is the one private channel. Talk and WhatsApp bodies start `re: <room>`; web renders a chip from `about_room_token` instead.

**No private room.** Nothing is written into any room. A confirmation or proposal is left to its `confirmation` bell row, which is then delivered rather than withheld, and a whisper becomes a `task_alert` bell row. The shared room gets one fixed line naming nobody. The scheduler marks every privately routed park, room or bell, with `tasks.private_park`, which is what keeps the park from holding the shared room's dispatch gate and from being cancelled by the asker's next message there.

**The turn's trace holds no private question.** The room's members read the steps of a stored answer, so a privately routed park stores the `gate` entry of `tasks.execution_trace` with fixed text (`confirmations.trace_with_gate(private=True)`) and keeps the attempt's steps without the text between them, which can be the question too. The question is in `tasks.confirmation_prompt`, the private room's row and the bell. A declared action stays on the entry, for the approved run, and no reader is sent it from there. For everyone but the task's owner `confirmations.trace_for_others` applies the same rule when a trace is read, which covers one stored with its question whole. Room history, the aggregate views, the room stream and `!more` go through it. An admin reading another user's task events (`webui.app._load_task_events`) gets the fixed text in place of the question, and no streamed answer text or reasoning. The admin dashboard's view keeps the streamed text of a task that never asked.

**Linking.** `tasks.about_room_token` is set by `transport.ingest.record_inbound` when the new turn replies to or quotes a tagged row in the same room, on every surface that supplies a parent: web's reply-to, Talk's parent message through the stamped external id, and a WhatsApp quote resolved back through the `private-reply:` ledger key, or through `task-result:` for a linked turn's answer, which the scheduler tags with the same link. `room answer-privately` sets it directly on the question it asks again. Nothing carries a link to the next turn. A linked task, while its user is still a current member of the room, gets one system line naming the room by token only and the room's last 40 messages (up to 12,000 characters) fenced as `PARENT ROOM TRANSCRIPT` in the user half; `pin_plan` drops any delivery leg into the linked room, so its answer stays private.

**The verbs.** `room whisper` queues at once, since it reaches only the principal, and resolves the destination at claim time. `room answer-privately` records the principal's own message again as their turn in their private room, under that room's own model defaults, and refuses `no_private_room` when there is none. `room post` runs from a private room into the linked room or a `--room` named through `rooms.lookup.resolve_room`, held for approval of the exact text through the request table and approval machinery relay questions use (`whatsapp_skill_requests`, see `.claude/rules/relay.md`); it skips approval only when the text is the member's own words and posting was the task's first call, and a switched-off room refuses it.

**Secret links.** A secret link a task asks for (`istota-credential request-link`) goes to the asker by `enqueue_secret_link`: to the room it was asked in when that is the user's own private room on Talk, web or a one-to-one WhatsApp chat, else to `private_room_for`'s answer. It never falls back to the bell, which would copy the live link into the notification store, so with no private room it refuses `no_private_room`. A reply to or quote of a secret-link row reaches the next prompt as fixed text (`SECRET_LINK_SNAPSHOT`), never the link. `private_replies.text_for_model(body, reference)` is the one rule for what a model may read of a stored or fetched message: the fixed text for a secret link, a held mail notice or a job approval notice, and any other body with the query of a one-use Istota link taken out. Quotes, Talk history, the linked transcript, the nextcloud skill's Talk and notification reads and `!search` all call it, and a new reader has to as well.

**Confirmations.** A bare answer in a private room, after nothing parked in that room itself, resolves the user's one task whose private question is in that room; with more than one it asks for `!confirm <id> yes|no`. A bare yes in a shared room resolves nothing.

**My notes.** A member's private notes about a shared room are `{bot_dir}/config/rooms/<canonical token>.md` in their workspace, inside the memory refusals with no new entry (`storage.room_notes_path`, `read_room_notes`, which falls back to the room's live aliases, `write_room_notes`). `private_replies.my_notes_room` loads them into the user half on the member's own speaking turn in the room (Talk, web, WhatsApp, or email when the stored turn is theirs), and on a guest turn for the host unless `guest_reply` is `direct`. They are edited from the web pane, `memory --room` from a private room, and read with `!room notes`, which is refused in every shared room. Deleting a room deletes every member's notes for it.

## The veto

`rooms/veto.py` handles `!<bot name> off` and `on`. Any participant can switch the bot off; it then records nothing in the room, cancels its `pending` tasks (one parked for a confirmation is left) and drops a running task's answer. It comes back on when a member has sent `on` and every person who switched it off has agreed or left. Each vetoer is a row in `room_vetoes`. Removing the bot from a WhatsApp group is a veto with no named vetoer. The bot leaving because the host did is none.

The veto of an email thread or a WhatsApp group outlives its room. When a room is deleted, `db._keep_switch` leaves its binding, `room_policy` row, `room_vetoes` rows and people as digests (everyone on a thread, only the vetoers of a group), with no `rooms` row. `threads.find_thread_room` still answers for such a thread, marked `deleted`, so the poll drops its mail and the email skill refuses to read it. There is no web view left to switch it on from, so the host does it with `!room deleted on` in a private chat (`commands._room_deleted`, `veto._apply_after_delete`). For a group, `whatsapp/groups.py` makes no room from its roster while the switch is there, and still hears `!<bot> on` from its members. Talk needs none of this, because web never deletes a Talk room.

The web process cannot post into Talk or a WhatsApp group itself, so it writes owed replies to `room_notices` (`veto.queue_notice`), and the scheduler's `room-notices` gate posts them, along with the one-time announcement made the first time a guest is present in a room with a host. The announcement is a persona-voiced opening, overridable by the operator with `config/room-announcement.md`, followed by two fixed sentences that always render: what happens to a guest's message under the room's `guest_reply`, and the off switch with the way back. An email thread room is never announced. When the operator turns on `[email] thread_disclosure_footer`, every mail the bot sends into a thread carries one plain disclosure line instead (`rooms.veto.with_email_footer`), so nothing tracks whether the thread was told.

## Delivery never targets a shared room

A shared room is never a destination for personal content. `routing.refuse_shared_rooms` drops any Talk or web leg whose room is shared, for every delivery purpose, exempting only the room the task itself ran in (so the conversational reply still lands where you asked). Briefings get no exemption. It also drops a leg into a registered room the user is not in (`rooms.scopes.reads_room`), since leaving a room clears no setting, and a briefing that names such a room is not queued. A default room that becomes shared stops being anyone's default (`db._usable_as_delivery_default`), and the settings pages refuse to save one. A mirror-only email turn is not recorded into a shared or vetoed room.

Personal memory is not extracted from shared rooms: a guest turn is extracted into nobody's memory, and what is said in front of more than one person belongs in the room's `CHANNEL.md`.

## Room containers on WhatsApp and email

Two surfaces bring rooms that are not created by a member turn.

- **WhatsApp groups** (Baileys only) are registered from the roster frame the sidecar sends before the first message, by `transport/whatsapp/groups.py`. The token is `whatsapp-group-` plus a hash of the group JID, never the JID itself. The host is whoever added the bot. A group with no Istota member is not registered. WhatsApp reports the bot's own leave and its removal by somebody else in the same way. `apply_roster` takes the report for the bot's own leave when the room is group-run, archived and without a host, and then leaves the switch as it was (`veto.switch_off_by_removal(own_leaving=True)`), so an owner who adds the bot again finds the room on. Any other removal switches the room off. See [WhatsApp groups](../../reference/messaging/whatsapp.md#groups).
- **Email thread rooms** (`transport/email/threads.py`) are minted at the send for a thread the bot starts (`threads.register_sent_thread`, called from every place a sent mail is recorded: the task result, the `email` skill at the send, with a deferred record when the database could not be written, a released draft) whenever a recipient is not the user's own address, with the sent mail as the room's first row. A received thread mints when it has two or more humans besides the bot, belongs to a user, and passed the untrusted-sender gate, or with one human when it reached the bot at that user's plus address (stranger first contact, `resolve_thread(plus_address=True)`); a held mail mints at approval instead (`threads.admit_approved_mail`, called by `confirmations.approve`); a reply on a thread sent before minting at send existed mints there, before its prompt is built, with the `sent_emails` row as the first row. The token is `email-thread-` plus a hash of the root Message-ID. The host is the room's only member; the web refuses to add anyone else, since another Istota user on the thread is a correspondent. Every admitted turn runs as the host: `record_inbound` skips the guest branch for an email-bound room (no `guest_participant_id`, no guest fence; the sender is still a guest participant and the row's author), `ambient_memory_off` answers False and `guest_reply_mode` answers `direct`. What it reaches follows `rooms.scopes.turn_author`: the host's own turn withholds nothing, and a correspondent's withholds all but its allowlist, with the deferred replay narrowed to the reply, user alerts, a sender flag and allowed calendar events. The room card is the email one (`executor._email_room_card`). The thread's assistant row is the mailed body, never the model's report, and a turn that mailed nothing adds none. The answer is a reply-all to the mail that started the task, less anyone a later mail dropped (`threads.reply_all`), and goes through the outbound approval gate; a held one is a draft. After delivery the scheduler reads the outcome off the thread row (sent, held, failed, or none) and writes one note into the host's private room when `private_replies.email_note_due` says so: always when `host_absent`, otherwise only when something needs the host. `deliver_email_note` builds its header, quote and outcome line from the stored turn and appends the model's remark; a parked question on a thread is the note itself, and the thread room shows no card for it: its history renders no `pending_confirmation` turn and the confirm route refuses a `room` naming it. The room is hidden from the host's main web room list unless they list it (`web_chat_rooms.listed`), and web never writes a turn into it. `room post` and guest proposals refuse an email-bound room (`private_replies._post_destination`, `email_thread`), so mail waiting for approval is always a draft. The host's own addressed question, from a mail that passed DMARC, is answered without the gate while the reply goes to exactly that mail's people (`processed_emails.host_asked`, `threads.host_asked`). The D9 loop cap is not applied on an email thread room (`ingest._ask_policy`).

Mail between the user and the bot alone is not a thread: it is the user's **private email room**, bound `surface='email'`, `surface_ref=email_conversation_token(user)` (`transport/email/private_room.py`), minted through `ingest.record_phone_turn` like an SMS room. Email stays a `guest` surface in `rooms.surfaces`, so the private room takes the container path. An email binding is a thread only when its ref is not the creator's private token (`threads.thread_binding`, `scopes.is_email_thread_room`), so no message threads into the private room and its turns are the user's own. The host's mail to the bot alone that names a thread is an aside (`threads.is_aside`) and goes to the private room; `threads.routed_thread_room` decides it for the poll and for mailbox reads. `routing.phone_room` and `phone_transcript_surface` answer `email` for it, which makes it read-only in web. See [your private email room](../../reference/messaging/email.md#the-private-email-room).

## Group rooms

A room's `group_id` is a filter: it decides which group's notebook a turn may load. `rooms.membership_source` decides who the members are. `room`, the default and every room made before group rooms, keeps its own roster and the host rules above. `group` makes the room the group's: its roster is the group's current membership, nobody else. User-facing behaviour is in [Groups](../../reference/groups.md#group-rooms).

- **Creation** is `groups.rooms.create_group_room`, owner only, in one transaction: the web room, each member's handle and presence, the link and the `group_room_requests` row. A retry with the same request id returns the same room; the same id with another name is a 409.
- **The roster follows the group.** `groups.service.change_membership` calls `reconcile_group_room_members` before it commits, through the same `add_web_room_member` and `drop_web_room_member` an ordinary room uses. A failed reconciliation rolls the membership change back. An addition acknowledges the room's history, so it splits no audience epoch.
- **Admission asks the live group** (`db.group_room_admits`, the Python spelling of `db.group_room_admits_sql`) on top of the roster, from the one resolver every listing, read, send, file link, search and stream goes through. A roster row written around the group admits nobody, an archived group admits nobody, and `note_member_turn` adds no one the group refuses.
- **Removal is revocation.** The removed member's handles go in the same transaction; their pending tasks are cancelled and running ones flagged, the process groups signalled after the commit. The room and task streams recheck on each batch, and `scheduler.process_one_task` drops the result of a task whose author has left (`groups.rooms.task_delivery_refused`).
- **Refused on a group room**, in the backend operations: member add and remove, leave, delete, group link changes, promote to Talk, any non-web binding (`db._refuses_external_binding`) and a guest participant. Archiving is each member's own, as in any room. The web routes answer 409 with `reason: "group_managed"` and the group's Groups URL.
- **Settings are the owners'**: `rooms.policy.settings_refusal` and its siblings route a group room to `db.is_group_owner`.

### Rooms handed over on Talk and WhatsApp

A linked Talk or WhatsApp room can be run by its group and keep the app's roster. `rooms.run_by_group` holds the id of the group that accepted it and counts only while it equals `group_id`. `rooms.run_offered_by` holds the host whose offer is open and counts only while they are the host. A changed link or a new host therefore ends either one without a reset, and `db.set_room_group` clears both.

Two predicates answer two questions. `db.is_group_owned_room` says whose members the room has, and decides web admission, guests and bindings. `db.is_group_run_room` says whose room it is, is true for both kinds, and decides settings, the host, ambient memory, personal deliveries and where a question is asked. `tests/test_group_run_rooms.py` holds every use of either in a table and fails on one that is not in it.

`groups.rooms.offer_room`, `accept_room` and `release_room` are the steps, `handover_refusal` says why a caller may not take one, and `!room managed` and `PUT /chat/rooms/{id}/group` both go through them. The owners who can accept (`offered_to`) are told in the bell by `notifications/resolvers/room_offer.py`, whose `sync` runs on the scheduler's `room-offers` gate and compares its rows with the open offers. Its Accept posts to `/chat/room-offers/{token}/accept`. Each step runs in `relay.requests.write_transaction` and leaves the commit to the caller, since a Talk command runs inside the poll batch's transaction. Accepting and giving back write `room_managed` and `room_released` to `group_events`.

- **Membership changes.** `groups.service._end_membership` stops the member's unfinished tasks in every room the group runs (`stop_member_tasks`), by the user who went, never by who is outside the group. `suspend_group_rooms` stops everyone's when the group is archived and clears both columns.
- **In web chat** `_room_removal` answers `hide` to everyone while the bot is in the room, so nobody can delete it. A `DELETE` archives it for the caller alone.
- **In the web payload** `managed_by` stays null, because the app reads it as "membership follows this group". `run_by` has the same shape, and `policy.can_edit` says whether the caller may change the guest and speech settings.

### Who decides and who hosts

`groups.rooms.governing_owners` is the group's enabled owners who are in the room (`policy.in_room`, by the app's list and not by `room_members`). While there are any, the settings functions ask them. While there are none, the rules of an ordinary shared room apply (`owners_decide`), because the conversation goes on and somebody has to be able to manage it. A group-owned room refuses everyone in that case.

The seat is filled when it is read. `policy.current_host` calls `groups.rooms.succeed_host` for every group-run room, which appoints the owner in the room with the oldest membership row when the seat is empty or held by somebody outside the group. `policy.seated_host` gives the same answer and writes nothing. No read seats anybody in an archived WhatsApp group's room, and a number on hold is never seated. When the host leaves a WhatsApp group, `apply_roster` asks for a successor among the owners on the new list before it archives the room and has the bot leave. An archived group-run room comes back when a later list names an owner.

### Who keeps the group's material out

`policy.audience_gap(conn, room, group)` returns the users outside the group, the participants nobody can match, the bots, and whether the list is unknown, or None when everyone is a member. `scopes.task_group_ids`, the room settings and the notice all read it.

`record_inbound` calls `groups.room_notice.tell_audience` for each turn that gets a task in a group-run room. A notice is due when somebody in the gap is not in `room_policy.audience_told`, which then becomes the current gap. A turn without a gap clears it, a list that could not be read leaves it. The text is a template (`room_audience.*` in `i18n.registry`), and `usable_name` drops a name that could act or identify. It is stored as a system row and queued in `room_notices`, and `process_one_task` posts the queue of its own room before the acknowledgement, so the reason comes before the answer. A notice for a room that is off by then is dropped, and the room is told once it is back on.

## Group stores

`rooms.scopes.task_group_ids` resolves once per task which groups it may carry, and that one answer decides three things: the `## Group memory` block and the group-folder lines in the prompt, which `Groups/<id>` directories are bound into the sandbox (read-write, but read-only for All users unless the task's user is an admin; the `Groups/` root never is), and what `kv --group` and `memory --group` accept (`skills/_group_access.py`, which answers every refusal with the same text so that the CLIs do not reveal which groups exist). It answers nothing when the audience cannot be read.

- **In the prompt**, `GROUP.md` is in the user half between the knowledge facts and channel memory, under one ``### <display name> (group `<id>`)`` heading per group, in id order. The heading stays when the file is empty. The system half names each folder by id only, because a member chose the display name. The file body, `memory show --group` and values read with `kv get`, `kv list` and `kv set-members --group` are wrapped in untrusted-content markers. Keys, namespaces and headings come back bare, since the model has to pass them back exactly.
- **Size.** `GROUP.md` counts towards `max_memory_chars` but is never cut. The daemon logs `group_memory_large` above 32 KB.
- **Locks.** Web saves and host-side `memory --group` use one lock file under `{db_path.parent}/locks/group-memory`, and text edits to other group files take theirs there too, keyed by path. The daemon and the web process share that directory and no sandbox binds it, which neither a per-user deferred directory nor a service's private temporary directory gives.
- **Reads fail closed.** A symlink, a special file, an oversized one, invalid UTF-8 or a failed read is refused, on the web with 413 (too large), 422 (encoding or unsafe file), 503 (storage) or 423 (lock timeout), and supplies no revision to save against. A save reads again under the lock.
- **The trail** is the reserved `_memory_audit` namespace: applied and rejected memory operations with writer and task, and web edits with `source="web"`, the actor and the revision hashes. A save whose trail could not be written returns `audit_recorded=false` and still succeeded.
- **`kv --group` writes** from a sandboxed task are deferred, and applied only if the user is still a member and the group is still in the task's set.
- **Read-only groups.** `groups.system.task_read_only_groups` answers which of a task's groups it may only read: All users, for a user who is no admin. The bind, the prompt line, both CLIs (`ISTOTA_READ_ONLY_GROUPS`) and the deferred replay use that answer.
- **No automatic writer.** The sleep cycle never writes a group's stores, and `tests/test_group_no_auto_writer.py` holds that.

## Tables

| Table | Role here |
|---|---|
| `rooms` | One row per room; `group_id` for a group link, `membership_source` (`room` or `group`) for who decides its members, `run_by_group` and `run_offered_by` for a handover |
| `group_room_requests` | The request id each group room was created under, so a retried create returns the same room |
| `room_bindings` | Which surfaces expose the room, and each surface's own ref |
| `room_members` | Sidebar membership |
| `room_participants` | Everyone seen in the room, with kind and join/leave history |
| `messages` | The transcript, with author columns; `about_room_token` tags a private reply with the shared room it is about |
| `room_policy` | Host, `guest_reply`, speech mode, loop cap, veto and announcement state, whom the room was told about |
| `room_vetoes` | Who switched the bot off, and who has agreed to switch it back on |
| `room_notices` | Replies and notices owed to Talk or WhatsApp, posted by the scheduler |
| `room_epochs` | Who joined a room others already read, and the audience version a location share is tied to |
| `speech_gate_decisions` | The gate's audit log |
| `tasks.audience`, `tasks.guest_participant_id`, `tasks.is_group_chat` | Per-task record of who read the room and whose turn it answered |
| `tasks.about_room_token`, `tasks.private_park` | A turn linked to a shared room; a park whose question was asked privately |

Column-level detail is in [database](database.md) and `schema.sql`.

## Where the code lives

| Module | Owns |
|---|---|
| `rooms/surfaces.py` | The per-surface room facts |
| `transport/ingest.py` | `record_inbound`, `classify_ahead`, phone-room recording |
| `transport/participants.py` | Participant kind and the multi-human predicate |
| `rooms/speech_gate.py` | The speech gate ladder and the classifier call |
| `rooms/policy.py` | Host, `guest_reply`, audience class, room readers, who keeps a group's material out |
| `rooms/scopes.py` | What a task withholds, ambient memory, a task's groups |
| `rooms/private_replies.py` | The private-room resolver, private delivery and the bell fallback, linking, whispers, private answers, guest proposals, held posts, My notes loading |
| `rooms/lookup.py` | Resolving a room a person named |
| `rooms/catch_up.py` | Folding an outage's late turns into one held catch-up task per room, and refusing a late answer |
| `rooms/veto.py` | The veto, notices and the announcement |
| `rooms/ack_reaction.py` | The held task of a turn that gets a reaction, and settling it |
| `rooms/offers.py` | What the next message may answer, a held mail's notice or a parked question, and the classifier that reads it |
| `rooms/approval_records.py` | What a question asked and how it was answered, kept on the message when its task is deleted |
| `executor.py` | The room card, fencing, ambient memory in prompt assembly |
| `groups/rooms.py`, `groups/room_notice.py` | Rooms a group owns or runs: rosters, handover, owners and succession; what a room is told about its audience |
| `transport/routing.py` | Refusing shared rooms as delivery destinations |
| `transport/whatsapp/groups.py`, `transport/email/threads.py` | The two room containers |

The internals, including the reasoning behind each rule and the residuals, are in `.claude/rules/transport.md` ("Multiplayer rooms"), `.claude/rules/prompts.md` and `.claude/rules/sandbox.md`.
