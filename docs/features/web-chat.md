# Web chat

An always-on, in-app chat surface in the web UI. It is a full-page console at `/chat`, the first nav tab, with Discord/Slack-style rooms in a sidebar. It complements Nextcloud Talk rather than replacing it: an in-app companion for talking to the bot without leaving the dashboard.

## Rooms

Each room is a persistent conversation backed by its own channel token, recorded in the `rooms` table with its members in `room_members`. A room gets its own `CHANNEL.md` and its own channel sleep-cycle handling, exactly like a Talk channel.

- **Create / select** — rooms live in the sidebar; selecting one loads its history.
- **Per-room settings** — a kebab (⋮) on each room opens a settings modal that renames the room (the token stays the same), copies its token (to paste into a `web:<token>` output route), sets the room's colour, chooses its notification mode, sets its model/effort default and (for an admin, where the operator allows it) pins its brain, and on the native brain its provider, promotes a web-origin room to a real Nextcloud Talk conversation and binds the two, and removes the room (see [Removing a room](#removing-a-room)). On an email thread room the thread's host also sees **Mail without approval**, which lists the thread's [grants](email.md#threads-you-are-part-of) and revokes them.
- **Room colour** — a choice from a fixed palette of eight, tuned separately for the light and dark themes, that tints the room's row in the sidebar. It is per-user and web-only: two members of a shared Talk room can tint it differently, and there is no `!room color` command, since Talk has nowhere to show one.
- **Deep links and browser history** — selecting a room or the All, Unread or Starred view updates the address bar and adds a browser history entry. Back returns to the previous selection, including after a search result opens another room; Forward opens the result again. Reload restores the URL selection. `/chat/?room=<token>&task=<id>` opens a room at a turn, and `/chat/?view=unread` opens a view. An unknown room silently falls back to an available room. Opening chat without a selection uses the saved room or view, without adding a history entry.
- **Reading in All, Unread and Starred** — a message you have looked at in one of these views counts as read, and its room's unread count goes down. A room is never marked read past a message you have not seen, and the Unread view opens at its oldest message so you can read down through it. Unread messages carry a small dot until then. Turn this off in Settings → Preferences; then only opening a room marks it read. The details are in [the web interface page](web-interface.md).
- **SMS and WhatsApp rooms** — your [SMS](sms.md) conversation and your one-to-one [WhatsApp](whatsapp.md) chat each appear as a room, marked with a phone or chat-bubble icon. They are read-only here: you read the whole conversation, including your own texts marked "Sent by SMS" or "Sent on WhatsApp", and you answer by text. The server refuses a message sent to one from web chat, and a confirmation or decline of a question you answer by text. A question SMS may not approve, such as a relay question or a purchase, is answered from the notification bell instead (see [SMS](sms.md#approvals)). Settings show the connection and offer no way to unbind it. A WhatsApp group room has no composer either, since nothing sent from web chat reaches the group; you write in the group on WhatsApp. Unlike a one-to-one room, its waiting questions can still be confirmed or declined here, and it can take members.

- **Email rooms** — an [email thread room](email.md#what-the-thread-room-shows) and your [private email room](email.md#your-private-email-room) show each message as a mail card, and neither has a composer: the server refuses a message, a `!command` or a reply sent into one. Ask about a thread from your private chat instead, where its notes arrive. Thread rooms are not in the main room list: they sit in a collapsed "Email threads" group below it, their unread messages are left out of the Unread total, and their messages stay out of the All, Unread and Starred views. "Show in room list", in a thread's settings or its menu, moves one thread into your main list, for you only.

### Removing a room

The settings modal offers one of three actions, and the server decides which:

- **Delete room**, for a room that is yours: a web room you created, your SMS, WhatsApp or email rooms, or a WhatsApp group's room registered to you. It deletes the room and its messages for every member, after you type the room's name. The next message from the phone, the group or the mail makes a new, empty room.
- **Leave room**, for a room that is someone else's. You are taken out of its members, and the room and its messages stay for the others. The creator can add you again. In a WhatsApp group's room, your next message in the group brings you back.
- **Hide room**, for a room that is on Nextcloud Talk, including a web room that was opened in Talk. It goes from your list only. The conversation stays in Talk, and the room comes back when you post in it.

A [group room](groups.md#group-rooms) offers none of these, since you leave it by leaving the group. None of them works while a task of yours in the room is running, queued or waiting for an answer, and a delete also waits for the other members' tasks.

Deleting a room is a hard, token-scoped cascade across the room's tasks and their `task_events`, its messages and stars, its membership, read-state, policy and binding rows, and `channel_sleep_cycle_state`, plus a best-effort removal of the `Channels/<token>/` workspace folder. (Channel `memory_chunks` are a documented residual.)

## Incognito rooms

The icon beside New room creates an incognito room. This is decided when the room is created and can't be changed afterwards. The dialog and the room's settings both say so.

A turn in an incognito room loads the room's own conversation and its `CHANNEL.md`, and none of the user's memory: no `USER.md`, dated or recalled memories, knowledge facts, playbooks, pinned files or group notes. Nothing said there reaches long-term memory: neither sleep cycle reads the room, conversations are not indexed, and a reindex leaves the room out.

Asking the bot to remember something writes to the room's `CHANNEL.md`, the one thing the room keeps. From inside the room the `memory` CLI answers only for `--channel`, and `memory_search`, `kv`, `relay`, `room`, `rooms` and `assignment` are refused, as are `!memory user`, `!memory facts`, `!search`, `!status` and the other personal commands. `tasks status`, `tasks recent` and `tasks transcript` read only that room from inside it, and no other room can read its tasks. `!more` follows the same rule. `rooms list` and room lookups by name in other rooms leave it out, and `!confirm` and `!drafts` elsewhere don't list its held questions or drafts. The room is left out of the search dialog. It stays in the Unread and Starred views and in push previews, and the room's push setting controls the previews.

An incognito room has one member and stays in web chat: adding a member, opening it in Talk and linking a group are refused.

Deleting the room removes its conversation, tasks, task logs, session transcripts, the files uploaded in it, held mail drafts, inbox rows, its `Channels/<token>` folder and any index entries for that folder. Nothing expires on a timer. Copies in existing database backups stay until those backups age out, and token counts in the usage tables stay, since they hold no text.

The room never receives deliveries: it can't be a default room or a route, and alerts and notes from elsewhere don't land in it. Its tool activity is not sent to your log route, and an alert the model writes from inside it is dropped.

It is a rule about memory, not a limit on tools. Files, calendar, email and other tools work as they do elsewhere, and a file the bot writes to your workspace stays there after the room is deleted, as does anything saved with `!export`. The workspace is still mounted, so the model could read or write `USER.md` as a plain file; the room's standing instruction tells it not to, and the sandbox does not stop it. An operator can still see the room's task logs in the admin views until the room is deleted.

## Sharing a room

The room's creator can add other Istota users under **Members** in the room settings. The add dialog says how many messages the new member will see, since they get the whole transcript. Only the creator adds or removes members; any other member can leave. A room bound to Talk takes its members from Talk instead.

A room with more than one person is a [shared room](shared-rooms.md): the bot always answers when addressed (`@name`, its name as the first word, or a reply to one of its messages), and by default a small model decides whether any other message is meant for it ([when the bot speaks](shared-rooms.md#when-the-bot-speaks)). Each member's turn runs with everything that member can reach except their personal memory, and settings that change the room for everyone are the host's. A shared room's menu offers Room notes, which everyone in it reads, and [My notes](shared-rooms.md#my-notes), which only you see. A message the bot sent you privately about a shared room carries a "re: <room>" chip that opens that room; replying to it links your turn to the room ([private replies](shared-rooms.md#private-replies)). A room someone has switched off says so in a banner above the conversation, naming who switched it off.

## Sending a message

**Enter** sends and **Shift+Enter** writes a newline; **Cmd/Ctrl+Enter** still sends, and so does the send button. On a phone or tablet the return key keeps inserting a newline — there is no cheap Shift there and the send button is already under your thumb. The key does nothing while a voice message is recording, while an attachment is still uploading, or while this room's send queue is full (see below), and never sends the Enter that commits an input-method candidate.

A sent message becomes a `source_type="web"` task with `output_target="web"`. It is an interactive task — it loads conversation context, the room's `CHANNEL.md`, and the `guidelines/web.md` channel guidelines. Because `web` is a stream surface, the result and progress are not pushed anywhere; they live in the `task_events` log, which the `/api/chat/tasks/{id}/stream` SSE endpoint tails.

The live view streams:

- **Tool use** — a single activity chip showing the active tool while it runs and a "✓ N tool calls" summary when done; expand it for the full list.
- **Real reasoning** — the model's thinking surfaces as its own activity-chip segment.
- **Answer text** — streamed token-by-token, by the native brain and by the Claude Code brain (through `--include-partial-messages`). Short lead-in narration ("Let me check…") is held back by the narration gate (`scheduler.stream_text_gate_chars`) so it can't leak into the answer area.

If the SSE stream falls back to polling, the client recovers without flashing an error; a terminally-failed task surfaces a terminal frame instead of hanging on "Working…".

## Sending while the bot is working

Send while a turn is still running and the message is queued rather than refused. It appears in the transcript straight away as your own message, dimmed and marked **Waiting to send**, and goes out as the next turn once the current one finishes and you are still in the room. Several messages queued behind one turn go out together as a single message, their texts joined by a blank line and their attachments kept, so the bot answers the whole thought once rather than each line in turn. A command, a held message, a reply to a different message than the ones before it, a file still waiting for a connection, or a message that would take the combined one past the server's length limit starts a new send instead. Leave the room and its queue waits there for you: it sends on your return, not while you are reading somewhere else. Turns here are agent tasks that routinely run for minutes, so waiting for one to end before you can type the next thing was the cost this removes.

Your message is not sent until it drains, which is what makes a queued one still yours: **Edit** puts the text and its attachments back in the composer, **Remove** drops it. Edit waits until the composer is empty, so it never replaces a message you have started; send or clear that one first. (Attachments themselves are uploaded when you pick them, as they always were, so removing a queued message leaves its files behind on the server.) The send button is always Send, and a separate **Stop** button appears to its left while a turn runs, so Send never moves under your thumb mid-tap.

A queued message goes out only when the turn it was written behind finishes normally. Press Stop, or hit a failure, or leave a turn parked waiting for you to confirm something, and everything queued behind it switches to **Held — not sent** with a Send button on each row. Nothing is lost and nothing fires against work you have just abandoned; one tap releases a held message when you are ready for it. Releasing one that sits behind another held message marks it ready rather than sending it — the queue still goes out in the order you wrote it.

Queued messages are stored in the browser, like drafts, so a reload keeps them. One that was waiting behind a running turn comes back **Held — not sent**, because a page load must never send anything by itself; one that was waiting for a connection comes back ready to go, unless it has been sitting there for more than a day (see below). Ten messages per room is the limit; past it the composer says so and keeps your text in the field. A queue is dropped when you delete its room, and an entry that never goes out expires after a week.

A command typed while a turn is running is answered straight away rather than queued, so `!stop` and `!steer` still reach the turn in progress. That covers the short aliases too (`!inject`, `!yes`, `!no`, `!y`, `!n`, `!approve`, `!decline`, `!reject`, `!limits`): the browser reads them from the same endpoint as the commands themselves, so it can tell one from an ordinary message without them appearing in `!help` or in the `!` popover, which is what they are kept out of those for.

## With no connection

Chat is the one part of the web UI built to work without a server to talk to. Everything else — the map, money, health — renders whatever its fetches give it, which with no connection is an error.

**You are told, once, where it matters.** A warning in the band under the app bar reads "Offline — messages will send when you’re back" for as long as the app cannot reach your server. It sits there rather than on the composer, because it is a statement about the app rather than a caption on the text box — and the band floats over the page, so the conversation is as long with no connection as with one. It is not an ordinary toast either: it stays for as long as it is true rather than expiring after a few seconds, which for something you cannot act on is the whole difference. If something else needs reporting it steps aside and comes back once that has been read. What decides it is what requests actually did, not what the browser thinks of its network interface — a captive portal that answers every request with its own login page reads as offline, because your server was never reached.

**Recent messages are kept on the device.** After a room loads, its last fifty messages are saved in the browser, and the live stream keeps that copy current for every room you are in rather than only the one on screen — so a room you have not opened for an hour still has its recent messages when you open it with no connection. Twenty rooms are kept, the ones you looked at most recently, and a room's copy expires after a month. Offline the transcript paints from that copy, "Load older" is withheld (there is nothing to fetch), and a room with nothing saved says so rather than looking empty. The All, Unread and Starred views are a question only the server can answer, so offline they are empty.

**What you write is kept and sent later.** See "Sending while the bot is working" above for the queue itself; offline it behaves the same way with one difference in wording — a message waiting for a connection reads "Waiting for a connection", and it goes out by itself when your server is reachable again rather than waiting for a tap. A voice note or any other attachment written offline is held with its message and uploaded first when the connection returns. Messages waiting in a room you are not looking at show as a count beside that room's name; the drain runs for the room on screen, so opening the room is what sends them.

**A message waiting more than a day comes back held.** If you close the app and open it a day or more later, anything written offline waits for you to press Send. A message written five minutes ago in a lift is one you still mean; one written last week arrives in a conversation that has moved on.

**The iOS app opens offline; a browser does not.** The app installs a copy of itself on the phone, so a cold start in airplane mode boots into the cached rooms and transcript instead of the "cannot connect to the server" page. It needs one launch with a connection first, and a first-ever launch offline still shows an error page with a line saying the app will try again. In a desktop browser none of this is installed, deliberately: this app deploys continuously, and a saved copy of it is the one thing that can pin a browser to a version that no longer exists.

**Clearing it.** Settings → "Clear offline data", in the app only. It removes the saved copy of the app and everything kept for reading offline, and both are fetched again. It is the way out of a phone holding a bad copy of something, where reloading cannot help because the reload comes from that copy. Messages waiting to send survive it; a file held with one does not, and that message then reports the file as gone rather than sending without it.

**What the app never saves.** Nothing you have not seen, and no reply from the server beyond the messages themselves — the saved copy of the app is the app, and the saved messages are read only by the code that knows what a stale message is. Storage on iOS is not permanent: the system reclaims a site's saved data after a long enough spell without use, so a phone left alone for weeks may come back to an empty cache and refetch. Nothing is lost that the server does not already have, with the one exception of a message still waiting to send.

## Message actions

Hovering a message (or tapping it, on a touch screen) reveals a row of actions under it: **copy**, **star**, **reply**, **delete**.

- **Copy** puts the whole message on the clipboard as its original markdown — headings, lists and fenced code come across ready to paste, and the activity chips and tool traces are left out. It is unavailable while a reply is still being written, since half an answer is not an answer.
- **Star** marks the message so it shows up in the Starred view, which shows how many messages are starred across your rooms. Unlike copy it works mid-reply, because it marks the message rather than its text. A starred message keeps its star visible without hovering.
- **Reply** answers one specific message rather than the room in general — see below. It is absent in the aggregate views (All, Unread and Starred), which have no composer for a staged reply to go to, and in the read-only phone and email rooms.
- **Delete** asks first, then removes the message for good — from the room, from the aggregate views, and from the conversation the bot remembers. A note the bot had already written to its memory files from that conversation stays until you remove it. In a room that is also open in Nextcloud Talk the confirmation says so, and the message is removed there too where the server allows it. A turn that is still running can't be deleted until it finishes. A reply that failed or was interrupted can be deleted like any other.

Deletion is not private to you: rooms are shared, so a message you delete is gone for everyone in the room. Anyone with an open tab sees it disappear straight away. A failed or interrupted reply is the exception: only you see it, and your other open tabs drop it when they next load the room.

A turn that failed or was cancelled shows **Retry** under it, which runs the request again as a new turn, as `!retry` does. When the turn had already run tools, **Continue** sits beside it and picks up from the steps it took. Both wait while another turn in the room is running, and the turn then reads "Retried as #N".

## Replying to a message

**Reply** stages the message you picked as a chip above the composer, showing the first 200 characters of it. Send, and the turn is recorded as a reply: the transcript renders the quoted excerpt above your message, and the bot is given the parent's text as the thing you are responding to — so a bare "yes, do that" lands on the right referent. The quote is read from the stored message server-side; nothing the browser sends can put words in it.

- **The chip is part of the unsent message.** It rides in the draft, so leaving the room and coming back keeps it. Clearing the composer drops it, Escape dismisses it (after any open autocomplete menu has had the key first), and a `!command` clears it on send, since a command returns inline with no turn for a citation to attach to.
- **The rendered quote is a link back.** Clicking it jumps to the message being replied to, when that message is loaded in the current view.
- **A deleted parent still reads as a reply** — the quote renders as "Original message deleted" rather than the turn silently becoming an ordinary message.
- **Replying to a message that is already gone fails the send**, and your text and attachments go back into the composer with the dead citation dropped. This is the one failure that repopulates the box: retrying would only re-send the same missing parent, and a reply delivered without its referent is not the message you wrote.
- **The bot quotes too.** An answer cites the message it answers when anything else was posted in the room after that message, your own follow-up included. An answer to the latest message cites nothing.
- **Talk works both ways.** In a room bound to a Nextcloud Talk conversation, a web reply posts as a real Talk reply (falling back to a plain post if the parent never reached Talk), and a reply made in Talk shows up as a reply in web chat.

## Commands and model override

`!commands` and the `!model <alias> <prompt>` prefix work identically in web chat and in Nextcloud Talk — both route through `commands.dispatch(..., surface=...)`. On a stream surface like web the handler result is returned inline (`inline_result`) and rendered as a text card, rather than delivered as a separate push message. The per-user rate limit counts `source_type='web'` rows.

## Confirmations and attachments

- **Confirmations** — an action that needs approval parks correctly and renders a Confirm/Cancel card; staged side effects wait until you confirm. When the assistant named the one action it is asking about, the card shows it ("Approval asked for: …"), and so do the bell entry and the question on Talk, SMS and WhatsApp. That line is the assistant's own words, no more reliable than its answer, and Confirm runs the task again told that this action was approved. Approving keeps the record of what the task had already done before it stopped to ask — the tools it ran, the steps it took — and the resumed run appends to it. That first pass used to be erased on approval, so a finished task showed only what happened after you said yes; approving the same task from a Talk room never did this.
- **Attachments** — drag, paste, or use the `+` button. In a browser that opens the file picker; in the iOS app it opens a menu offering your photo library, the camera, or a file. A message can only reference files you uploaded.
- **Voice messages** — the microphone button in the composer records, shows the elapsed time, and lets you discard or keep the take. The recording is attached like any other file and transcribed on arrival. It needs a secure connection to reach the microphone at all, so the button is simply absent over plain http, and transcription needs the optional speech extra.
- **Sending only a file** — a message with attachments and no text is accepted; the transcript shows what was sent in place of the missing text.
- **Chips** — each attachment appears as a chip that survives leaving and re-opening the room, and links to the file itself, served from inside your own session. A file the browser cannot serve you — one attached in Talk, or another member's upload in a shared room — stays a plain label rather than a link that would fail.

Size and type limits are the server's: the browser checks against the numbers the server publishes and refuses early with the real figure, and the server rejects anything that gets past it. See **Configuration** below.

## Held outbound mail

Mail the [outbound approval gate](email.md#the-outbound-approval-gate) holds appears as a card under the assistant turn that composed it (for a reply on an email thread, under the thread's note in your private chat; the thread room itself shows only the held mail's card and a link to the note), showing the recipients, the subject, the whole drafted body verbatim, and anything else that task did — so declining does not quietly leave a calendar event behind. Send, edit the body, or discard from the card; recipients and threading are not editable. A draft whose task has no room of its own (a cron job mailing an external address), or whose turn has scrolled out of the loaded history, falls to a list above the transcript, so nothing is reachable only from a room you never open.

A draft stuck in `sending` is shown with no action offered — nobody can tell from outside whether the message went out, and one of the actions would send it twice. Answering the same draft from Talk (`!drafts`) or another device removes the card here on the next stream frame.

## Turns from outside the room

A message from someone outside the room is shown as a turn, marked with its origin and sender so a bot answer never appears without the question above it. In an email room every message is a mail card instead (see above), and this setting does not apply there. Elsewhere, how much of the body shows inline is a per-user setting, `external_turn_display`:

| Value | Inline body |
|---|---|
| `full` | the whole message |
| `collapsed` (default) | a single clipped line, expandable in place |
| `hidden` | none; header, origin marker and sender still render |

Set it with `istota user ensure --external-turn-display <value>`. Every field on such a turn is attacker-supplied and renders as plain text, never markdown.

## Web chat as a delivery surface

`web` is also a *routable delivery surface* (`WebTransport`). Alerts, the verbose execution log, and any notification routed to `web` are appended to a room as unsolicited system messages — `role='system'` rows in the canonical `messages` store, distinct from task-backed turns — merged into room history by time and pushed to an open client by the room stream (below). Because it is user-routable, web appears automatically in every routing selector (default destination, alert route, briefing output) alongside Talk, email, and ntfy. Route to it with a bare `web` (the user's general room) or `web:<token>` for a specific room. See [per-user delivery routing](../reference/delivery-routing.md).

## The live room stream

The per-task stream above only ever covers a task the client itself started. Everything else — a turn that arrived from Talk, a routed alert, an unread badge, a room renamed on another device — comes over a second SSE endpoint, `GET /istota/api/chat/stream`.

One connection per open tab carries **every room you are a member of**, so room switching is a client-side filter and background rooms get real content rather than a periodically refetched count. It tails the canonical `messages` store, cursored on `messages.id`: because a turn writes its rows whether or not anyone is watching, a Talk turn that starts and finishes in a fraction of a second is still delivered — timing stops mattering.

Frames are `message` (one history-shaped row plus its room), `gap` (the delta was too large to replay — reload instead), `room` (a rename / model / effort change, or a room appearing or disappearing), `message_deleted`, and a periodic keepalive comment.

Deletions need a cursor of their own. The stream is cursored on `messages.id`, and a deleted row is gone — it cannot carry a frame — so removals are recorded in a small ledger with its own monotonic id, and the `message_deleted` frame carries that cursor in its payload rather than as the SSE id. The client passes it back as `since_deletion_id`, on the polling fallback as well as the stream; without it, reconnecting after a delete would quietly bring the message back. Ledger rows are pruned after 30 days.

Recovery is split between the two ends, because neither can see the other's variable: the server decides on **cost** (a row cap and a byte budget — an assistant row carries its full tool trace, so row count alone measures the wrong thing), the client on **age** (past about a minute of silence it has probably missed state the stream does not carry, such as a star toggled elsewhere). Both converge on the same routine — reload the room list and the open room, then adopt the server's cursor.

If SSE is unavailable (a buffering proxy, say), the client falls back to polling `GET /istota/api/chat/events`, the same snapshot-endpoint pattern the task stream uses, and periodically re-probes the stream. The admin dashboard reports the number of live room-stream connections.

## Configuration

The surface is always enabled when the web UI is on. Tune limits and streaming cadence under `[web.chat]`:

`max_attachment_mb` is the binding limit: the stack's nginx is given a generous ceiling (`NGINX_CLIENT_MAX_BODY_SIZE`, 512M), so raise the application's own 25 MB in `config.toml`. A proxy in front with a lower `client_max_body_size` refuses the upload with its own HTML error page, which the browser client cannot parse into a message.

```toml
[web.chat]
max_prompt_chars = 32000
max_attachment_mb = 25          # application default
# attachment_extensions defaults to images (incl. heic), documents, text and audio
rate_limit_messages = 30
rate_limit_window_seconds = 300
sse_poll_interval_ms = 200
client_poll_interval_ms = 1500
# Live room stream
room_stream_poll_interval_ms = 1000
room_stream_keepalive_seconds = 20
room_stream_max_batch = 500
room_stream_max_bytes = 2000000
room_stream_room_check_seconds = 10
```

See the [configuration reference](../reference/configuration/core.md#webchat) for the full table.

## Related

- [Web interface](web-interface.md) — auth, pages, deployment.
- [Talk](talk.md) — the other interactive messaging surface.
- Transport abstraction — `.claude/rules/transport.md` (`WebTransport`, the stream surface class, delivery routing).
