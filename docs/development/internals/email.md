# Email

This page covers how a mail becomes a task, how the sender is judged, and how an outgoing mail is held, cleared and sent. The user-facing behaviour is in [Email](../../reference/messaging/email.md), [About trust in email](../../explanation/email-trust.md) and the how-to guides on [the bot's mailbox](../../how-to/connect/set-up-the-bot-mailbox.md), [connected accounts](../../how-to/connect/connect-your-own-mail-account.md), [held mail](../../how-to/chat/approve-or-discard-held-mail.md), [strangers](../../how-to/chat/let-istota-answer-people-you-dont-know.md) and [watching a mailbox](../../how-to/automate/watch-a-mailbox.md). Those pages carry no source paths, so a change to the code below has to be carried to them by hand. How a thread takes part in the room model is in [Rooms](rooms.md).

## The poll

`transport.email.inbound.poll_emails` reads `poll_folder` every `email_poll_interval` seconds. One poll takes the oldest unprocessed messages, at most `email_poll_batch_size`, and leaves the rest for the next tick, so a burst drains in arrival order. A full batch logs that a backlog remains.

**The ledger.** Every message it has settled has a `processed_emails` row keyed on `(uidvalidity, email_id)`. The key has both halves because IMAP UIDs restart when a mailbox is recreated, and new mail would otherwise look handled. On a changed UIDVALIDITY the cursor starts again from the beginning of the folder. On a first poll with no ledger it starts one batch back from the newest message. The ledger is kept at least one day longer than the mail itself (`processed_email_retention_days`), so a message still in the folder cannot lose its record.

Tasks are created inside the poll's own transaction, together with the ledger row. A failure re-polls rather than losing the message.

`routing_method` says what became of a message:

| Value | Meaning |
|---|---|
| `signup` | Stored for a signup address |
| `confirm_answer`, `drafts_answer`, `answer_refused:<reason>` | An answer by mail, taken or refused |
| `itip_reply` | A calendar's reply to an invitation |
| `thread_room`, `plus_address`, `sender_match` | Routed to a user by thread, recipient or sender |
| `room_veto`, `room_off` | The off switch, or mail to a room that is off. Nothing else is recorded |
| `quiet`, `throttled` | Filed without a task |
| `passed_on`, `spam`, `bulk`, `not_answered` | On an account that answers strangers: left for a person, or filed. `no_run_reason` says why |
| `auto_reply` | An automatic reply. No task and no question. `thread_id` is set when it is a message in a thread's room |
| `shared` | Sent to the shared address. No task, and every user can read it |
| `discarded` | No user found |
| `alias` | Sent to a live alias: stored, queued for the user's feeds or held when its purpose is `feed`, or only counted when it is `discard` |
| `alias_throttled`, `alias_revoked`, `alias_off`, `alias_orphaned` | Sent to an alias and not stored: over its hourly cap or with a full feeds queue, revoked, catch-all mode is off, or its user is gone |
| `alias_feed_unavailable` | Sent to an alias for feeds whose source is gone, or whose user has Feeds off. Not stored |
| `alias_unknown` | Sent to an address at the bot's domain that is nobody's, or to an alias that is not in use yet |
| `reserved` | Sent to an address the mail server keeps for itself |
| `own_domain` | From a sender at the bot's domain |
| `probe` | A message of Istota's own mail server test, which deletes it |
| `read_error` | Could not be read after repeated attempts |

A first mail answered without the user's yes has `answered_unknown` set, and the log has one line, `answered unknown sender user=<id> task=<id>`, with no address.

**Order matters.** The sender check runs before the quiet filter and the volume budget, since a quiet sender's mail is still evidence about the mail path. The budget counts a mail that the hold would stop as well, since that one costs a run once it is approved. The limits for strangers are asked before the budget, and the classifier last, when nothing else stops the mail. The budget is counted from recent tasks in the database, so a restart grants nothing. Over-budget mail is filed and not dropped, which is why this is not in the shared `ingest.py`: that path has no mailbox to leave a message in.

**Strangers' mail** (`mail/stranger_limits.py`). On an account that answers strangers, `first_mail_stop`, `later_mail_stop` and, for an unproved sender whom only a trust pattern lets in, `pattern_mail_stop` say what stops a mail, and the poll writes their `Stop` as the row's `routing_method` and `no_run_reason`. Nothing before them in the message's transaction has written, so the classifier's call (`mail/stranger_triage.py`) holds no lock.

- `processed_emails.stranger_run` is `first` or `thread` for a run that counts toward one of the limits for all strangers. `db.count_recent_email_tasks` leaves these runs out of the account's hourly budget.
- `no_run_reason` is set only on such an account. Without it, nobody is told of the mail and nobody can have it answered, as for any throttled mail elsewhere.
- `rooms.person_step_id` is the newest message of the thread when a person last stepped in. `db.answers_since_person` counts the answers sent after it and the runs under way. `db.note_person_step` moves it, from the poll (the host's own mail), the send (`outbound.py`, for an approved, asked-for or released answer), `settle_draft_mail`, the release of any draft (`drafts._record_provenance`) and `threads.register_sent_thread` (a mail sent from a chat).
- `inbound.stranger_refusal` is the strict check below, and `_aligned_dkim_pass` its one exception. A mail which only the exception would let through has the reason `sender_dkim_only` while the setting is off.
- `mail/filed_mail.py` reads the rows back: the one open notification for passed-on mail, the daily list (the `mail-digest` gate), and `request_answer`, which sets `released_by`. The next poll fetches such a mail by its UID beside its own batch and takes no cursor from it, and the row it writes replaces the first.

**Automatic replies.** `mail.marks` reads the headers and `mail.ownership.is_automatic_reply` decides. The subject and the text are never looked at, since a person can write "Automatic reply" too.

| Header | Counts |
|---|---|
| `Auto-Submitted: auto-replied`, a non-empty `X-Autoreply` or `X-Autorespond`, `Precedence: auto_reply` | Always. `Auto-Submitted: no` overrides the last three |
| `Auto-Submitted: auto-generated` | Only when the mail answers one that went out from the mailbox, and also has an empty return path or Exchange's `X-MS-Exchange-Generated-Message-Source: Mailbox Rules Agent` |
| `Precedence: bulk`, `List-Id`, anything else | Never |

`auto-generated` needs the other signs because notifications and help desks use it as well, and Exchange puts the same headers on mail that an inbox rule forwards. A delivery report is never an automatic reply, though mail servers mark it `auto-replied`.

The check runs after everything that takes a mail for another purpose (aliases, signup addresses, answers by mail, calendar replies, the room switch) and after the quiet filter. It runs before the volume budget, which such a mail neither uses nor is stopped by. In an existing thread room, mail that the hold would let through is recorded as a turn without a task (`IncomingMessage.record_only`) and no classifier is asked. Everywhere else, and for a sender the hold would stop, there is only the ledger row, and the mail stays in the mailbox. The row has no `recipients`, so `threads.reply_all` never takes an automatic reply for the newest word on who is on the thread.

Whether a mail answers one that went out is the caller's to say (`sent_here`). The poll looks in `sent_emails`.

`email watch` asks the same function for a job that answers as a correspondent, and its cursor moves past the mail. A job that runs with its owner's context is shown it. Sends from a connected account are not in `sent_emails`. On Gmail, which may replace a Message-ID, the watch searches the sent mail for the first five ids the mail names. On other accounts it knows the ids Istota makes, 32 hex digits at the domain of the account's address, so an answer to a mail the user wrote in another program does not count there. A program that answers without any of these headers is stopped by the volume budget alone.

**The queue.** Inbound mail runs on `email_task_queue`, `background` by default. Mail is the one surface where a stranger can create work, so it does not compete for the slots of a live chat. Briefings and jobs run at a higher priority. The rule of one turn at a time in a room holds on the foreground queue only, so a mail turn and a chat turn in one room can overlap.

**Signup mail.** `istota-skill email signup-inbox --slug SLUG` reads it, from the plus tag's store and the alias's, oldest first. Ordinary reads leave signup addresses out. The content is marked untrusted. The follow-up task's prompt is Istota's, its result stays in the task log, and the user gets a fixed notice with neither the mail nor the model's words. The address is looked up as a whole tag, so a user id with a `+` works. A mail addressed to a user and to an unknown or closed signup address is discarded.

**Deletion.** `cleanup_old_emails` searches server-side by date and deletes everything past `email_retention_days`, a bounded number per tick, logging how many are left. With `UIDPLUS` the sweep and the `delete` verb expunge exactly the messages they picked. Without it IMAP has only a folder-wide expunge, which also removes what another client has flagged for deletion, and Istota logs one warning that names the server. If the server refuses a scoped removal, the messages are unmarked again.

## Judging the sender

`_authentication_verdict` reads the receiving server's `Authentication-Results` headers for every message. Istota does not verify DKIM itself.

- With `authserv_id` set, only headers with that id are read, and a message without one is `unstamped`. Without it, the topmost header is read.
- Only a `pass` counts as a pass. `dmarc=none`, a header that cannot be parsed cleanly and a `header.from` that does not align with the From domain do not. A parent or child domain aligns. No `header.from` at all is not a mismatch.
- `dkim=` and `spf=` are reported beside the verdict and never change it.

Four readers use it, with different strictness:

| Reader | Rule |
|---|---|
| The canary, `_check_dmarc_canary` | Warns, and never blocks. It runs on mail that names a user's own address. One alert per sender and verdict in 24 hours; the log line comes every time |
| `confirm_sender_match = "verify"`, `_own_address_claim_counts` | A pass runs, and anything else, no verdict included, is held |
| Answers by mail, sender flags and answering a stranger, `_strict_dmarc_refusal` | The topmost header must be ours and pass, with a `header.from` that is present and aligned, and no other header of ours may disagree |
| `email read --headers`, `_authentication` in the email skill | The same rule, reported and never acted on. Without a header that is known to be the server's, there is no verdict. A lower header of ours that disagrees gives `conflicting` |

`confirm_sender_match` is one rule on every route. Which route a mail takes depends on the recipient, which the sender chooses, so the same claim has to get the same answer everywhere. `verify` without `authserv_id` fails the config load. The booleans of older configs still load: `false` is `off`, `true` is `gate`.

While `authserv_id` is empty, a clean pass logs the observed id once. An alert about a failing check never names an id, because the header under suspicion would be its source.

`istota doctor`'s `email.sender_match` and the canary do not look at the published DMARC policy. A policy weakened from `reject` to `none` shows only once a forged mail arrives.

## Holding incoming mail

The decision is made before the task is created, because it also decides whether the turn may enter a room's transcript. A held mail is a task in `pending_confirmation`. It mints no room and leaves no file: the prompt names the attachments, `processed_emails.attachments_held` marks the row, and the approved task fetches them.

On a thread, the question is whether the sender is one of its people. The Message-ID resolves the thread and proves nothing about the writer, since everyone who ever got the mail has it. On a thread from before rooms were made at the send, `mail.ownership.thread_reply_from_correspondent` compares the exact address with the recipients of the mail the bot sent. It never compares domains.

`confirmations.approve` calls `threads.admit_approved_mail`, which makes or joins the room and stores the mail as its row. `mail/correspondence.py` decides for a first mail whether the question is asked at all. It writes no trust and no grant. The room it opens has `rooms.answered_unknown`, which keeps the user's profile out after they turn the setting off, unless they chose to include it.

A held self-claim and a flagged sender are offered `yes` and `no`, not `yes trust`: trusting the address would switch off the check that asked. The flag wording stays out of `tasks.confirmation_prompt`, which the model reads back on the approved run. A count it could see would make its next flag more likely.

**Flags** (`mail/sender_flags.py`, table `email_sender_flags`). The model writes a deferred file with one field, the reason. The daemon takes the user and the sender from the task and its mail record, so the mail has nowhere to name somebody else. A row needs a correspondent's turn, a mail record of the task's own, an address that is not the user's, and the strict check. A hold reads the table and not this mail's verdict.

**Answers by mail** (`transport/email/answers.py`) are read before routing. A reply counts only when `In-Reply-To` or `References` names the Message-ID of the request that was sent.

## What a correspondent's turn reaches

`rooms.scopes.turn_author` and `reach_for_task` decide it, and every seam reads the result: the prompt, the environment, the skill proxy and the [sandbox](../../reference/sandbox.md). The user's widening is `user_profiles.correspondent_scopes`. On that turn the email skill makes only `output`; other verbs answer `not_owner_turn`. Deferred writes are dropped, except the reply, alerts to the user, a sender flag and, with `calendar` allowed, Istota calendar events. The turn is indexed under the thread's room only, and the nightly memory pass does not read it.

With `[security] skill_proxy_enabled = false` the skill CLIs do not learn who wrote the turn, and this refusal does not apply. The sandbox requires the proxy.

## Accounts nobody reads

`user_profiles.answers_to` names the user or group an account answers to, and `answers_to_room` one of that group's own rooms. `send_from_own_address` has its mail leave from its own address. `notifications/keepers.py` is the only reader of the three columns. The people named are the account's **keepers**, a word the interface and the user docs do not use. `is_kept` says whether an account has the setting in force, and `keeping_for` who its keepers are now. Both read the row and not the `config.users` snapshot, so a change counts at the next notice. An admin's account and a malformed value are normal accounts.

| Seam | What it does for such an account |
|---|---|
| `threads.intake_facts`, `reply_all` | Every admitted mail is addressed and `host_absent`. The account's own addresses are left out of the reply |
| `rooms.scopes._link_author`, `mail.support.addresses_speaking_as` | No mail is the account's own words. Every email turn is a correspondent's |
| `executor._email_room_card`, `_correspondent_line` | The prompt says that nobody reads the mailbox, that somebody will follow up, and that Istota keeps the log |
| `private_replies._tell_keepers` | One bell row on the account, and the note in a room as well: a person's private room, or the group's. A mail answered with `NO_ACTION:` is a quiet row, listed and not counted |
| `mail/note_answers.py` | A keeper's message in the note's room, passed on to a copy of the mail's own task. `tasks.keeper_answer` holds the words |
| `stranger_limits.sorted_stop`, `stranger_triage.sorted_for_person` | Mail the classifier sorted as `person` runs. The run is told so in the system half, and its note is never quiet |
| `filed_mail.tell_passed_on`, `tell_over_limit` | The note, the alert and the log entry for mail with no run. The poll sends them after its transaction |
| `private_replies.tell_mail_failed` | The note, the row and the log entry for a turn that failed for good. `scheduler.report_interrupted_mail` finds the ones a restart cut off, by the missing log entry |
| `keepers.alert_without_keepers` | A row for each admin when nobody is left, written where a person or group goes away and once a day in the cleanup |

**A keeper's answer in words.** The keeper's own assistant sees the notes in the room, with sender and subject fenced, and calls `istota-skill email answer-note <number>`. The command takes the words from the transcript and has no argument for them, so the assistant cannot add anything it knows about the keeper. The words reach the account's turn in the system half of the prompt and never beside the mail, where a sender could imitate them. `note_answers.releases` lets that one reply past the outbound gate while the person still answers for the account.

**Mail with no run.** `private_replies.post_unanswered` builds the note and escapes every word of the sender, whom often nobody proved. Its reference is `private-pass_on:mail:<uidvalidity>:<uid>`, and the log entry's key `passed-on:<uidvalidity>:<uid>`: the number of the `processed_emails` row is given out again once the table is empty, so it only names the mail to people. A mail whose log entry exists is not told again. `email_passed_on_hourly_limit` counts in the params of the account's `mail-passed-on` row, which also works where there is no room.

How the bell and the pushes reach several readers is in [Web](web.md#accounts-with-several-readers).

**The log** (`mail/account_log.py`). Entries are queued in `mail_log_entries` in the transaction that decides what they say, and the scheduler's `mail-log` gate appends them to `mail-log/YYYY-MM.md` in the account's bot folder. The row's key, `mail:<task>`, `draft:<draft>` or `passed-on:<uidvalidity>:<uid>`, stops a repeat. The file is never read to decide anything, since it holds text a sender chose, and it is opened through `sandbox.confined`, since the account's own tasks can write there. A mail with no Message-ID has no thread room. Its turn is logged too, and the note says that no reply could be sent. A run stopped with `!stop` is not logged.

## Sending

`mail.send.deliver` is the one function every outgoing mail goes through, whichever mailbox it leaves from. `tests/test_mail_send_seam.py` fails on a send around it. Its `origin` is one of three:

| Origin | |
|---|---|
| `user` | Mail the bot writes for a user. Goes through the gate |
| `approved` | A mail a person released |
| `system` | Istota's own: sign-in links, notifications, group briefings, `TASKS.md` notices, the operator's test. Not gated, and logged |

The gate (`mail/outbound_policy.py`) resolves the policy and checks every recipient. If the policy cannot be resolved, the check raises or the draft cannot be stored, the mail is refused. There are no partial sends. A task with limited network access runs under `all`; if its reach cannot be read, it is treated as limited.

The `send`, `reply`, `reply-all` and `forward` verbs reach the gate during the turn, so the model learns of a hold and can say so. A reply through `email output` is a deferred file that the scheduler sends after the task. A hold there raises a notification at once, since the model has already told the user that the reply went out.

A task with an email target that composed no mail sends none, since the model may have sent it during the run. Two source types are exceptions: a briefing's text is its mail, and a scheduled job's answer is mailed to its user (`outbound._job_mail`), unless it is blank or `sent_emails` has a mail from the same task to one of the user's own addresses.

**Forwarding.** A forward starts a new conversation. Its body is a note, the original's header lines and its plain text. Attachments are not copied: the bot saves them to the workspace and attaches them, so a held forward can still send them.

**Drafts** (`mail/drafts.py`, table `outbound_drafts`). A release sends the bytes that were held, with the recipients and headers of that time. If the process dies between claiming a draft and recording the send, the row stays in `sending`, and no surface offers an action. A draft holds one body, so a held briefing loses its HTML. A missing attachment in the workspace refuses the hold.

**The notice and the reply to it** (`mail/draft_answers.py`, `rooms/offers.py`). A small model reads the user's next message and nothing else: never the draft, its recipients or its subject. An exact word needs no model. Any later row in the room closes the offer. The link is a row in `secret_links`.

**Grants** (`mail/thread_grants.py`, table `email_thread_grants`). One address on one thread, written as `own_send`, `draft_release` or `inbound_admit`. Whether a grant is live is worked out when it is read, so raising `thread_grant_idle_days` brings lapsed grants back, and not revoked ones. An `own_send` grant is written after the task finished, against Istota's own record of the send. A grant hangs on a room's token or on Gmail's thread id. A connected IMAP account has no thread id that a server assigns, so it has none.

## Threads and notes

`transport/email/threads.py` makes a room when the bot sends to somebody else (`register_sent_thread`) or a received mail qualifies. `threads.intake_facts` and `thread_addressed` decide whether the bot is asked. `threads.new_text` cuts quoted text, with the patterns in `reading/quotes.py`: an attribution line in English, German, French, Polish, Spanish or Italian, lines with `>`, a forwarded block, Outlook's quoted header. In the last three languages the line also needs a digit or an email address. Any other form of quoting is read as new text. `transport/email/mail_card.py` holds what is stored for the card in web chat.

An answer to the host's own question goes out unheld only for the task that mail created, under a DMARC pass with `authserv_id`, and only to exactly the recipients of a reply-all to it (`threads.host_asked`).

The bot's plain-address mail: `email list --scope mine` finds mail to the plus address, mail from the user's own addresses, and replies to threads the user started. For the last, `list` looks back over about the last 25 sent mails, while `search` filters the whole window. Mail that is a user's only by the record, after they changed an address or deleted a thread's room, is not in what `--scope mine` asks the server for. The default scope lists it.

**Whose mail it is.** `mail.ownership.resolve_email_owner` answers this for the `email` skill and the `email` briefing source. What the poll recorded in `processed_emails.user_id` for the message itself comes first, since rooms, users and addresses can change while the mail is in the mailbox. The row is found by UIDVALIDITY and UID, or by Message-ID and sender for a copy in another folder and for a mailbox that was renumbered. A delivery report is the exception, below. Mail with no such row is placed by the poll's own rules. The rows of the mails it names in `References` and `In-Reply-To` count after those, since the sender writes those headers. For any one Message-ID the first mail that arrived under it decides, so mail sent later with a known id moves nothing. The poll files a mail it can route to nobody under the same recorded owner, which keeps a thread whose room is gone together.

Removing an account copies its rows to the archive and replaces the id in the live ones with `/removed`, which no account can have. A recorded owner who is not a user, and a plus tag that names none, give a private answer that is in no user's scope. So does a thread room whose host is no longer a user.

**Mail for more than one user.** `resolve_email_owner` answers `SHARED_OWNER` for mail to `[email] shared_address` (`shared_mail_address`), and None for mail to the bot that is nobody's. `owner_in_scope` lets every user read the first. The second is for whoever `reads_bot_mail` names, an admin, counting stored users as `Config.is_admin` does. Each reader is told whether it may read it: the skill asks for its user, `generate` for the user of a personal briefing, and shared blocks and group briefings leave `SourceContext.reads_bot_mail` off, since they run as no user and a config with one user would call that an admin. The poll files shared mail as `shared` and ends there. A row recorded with no owner is judged by the setting of today, so mail to a former shared address is mail to an address nobody has, which no scope holds. `[email] shared_address` is dropped at load when a user or an alias has the name (`_settle_shared_address`, `_drop_taken_shared_address`), and `user_id_refusal` and the alias mint keep it free.

**Catch-all mode.** With `[email] catchall_domain` on, `mail.ownership.classify_recipient` says first whom a mail was sent to, from To, Cc and the headers in `[email.alias] recipient_headers`, of which it reads the topmost occurrence each. `exact_recipient_users` names the users, the one in a server's header first, and knows a user's address in both spellings, `bot+alice@` and `alice@`. Mail to either is filed as `plus_address`, which the gate and the volume budget ask for. An alias wins wherever it is named. Then come a user's address in a header, the bot's or a user's address in To or Cc, a reserved address, and any other address at the domain. Mail to an alias, a reserved or an unknown address is in no user's scope, and neither is mail from a sender at the domain, apart from the server's delivery reports. Mail that names nobody at the domain in To or Cc is placed by sender and thread as usual, but is never shared. Mail to an address in `email_aliases`, and mail whose ledger row has an alias route, stays private with the mode off, since the server may go on delivering it.

The poll asks `classify_recipient` right after it has read a mail, before signup addresses, answers, invitations, threads and attachments. Mail that is not for the bot or a user ends there: `_file_alias_mail` stores or counts it, the ledger row is written with no user, and nothing below sees it. The first mail to a signup alias inside its window starts the follow-up task of a signup (`_signup_followup`). Mail to an address made for feeds goes to `feeds.alias_mail.receive` first, which queues it in the owner's `feeds.db` or says that it is held. Only held mail is stored here. A failure there leaves the message for the next poll, like any other. For any other stored mail `_alias_mail_notice` writes one bell row to the alias's owner, sent after the commit (`_feed_mail_notice` for held mail, and none for a receipt), and a failure there costs only the notice. The mail itself never becomes a prompt or a question, whoever sent it. All of this is in the message's own transaction, so a failure stores nothing and the message is tried again like any other. Before that, and without reading the mail, the poll drops one whose sender is at the bot's domain. Nobody has a mailbox there, so it is Istota's own mail come back or a forgery. Only `mailer-daemon` and `postmaster` are let through, by the address alone. In this mode `is_bot_address` is true for every address at the domain, so a reply to all, a thread's people and a thread grant leave all of them out. A ledger row names the address that decided and the header it was in (`recipient`, `recipient_source`), except for mail to a switched-off room.

**Reading aliases.** `mail/aliases.py` is the store. Its functions take the user's id and answer for no other user, except `get_alias_by_address` and `alias_owners`, which only the routing and `istota alias` use. `istota-skill email alias` is the user's half, and `istota alias` the operator's, with `show`, `restore` and `list --all` besides. Settings > Email has the user's half as a card, over `webui/alias_routes.py`. All of them leave out Istota's own sign-in mail (`without_sign_in_mail`), apart from the operator's terminal. An alias made for a credential is turned off with the credential, so `revoke_alias` and `restore_alias` refuse it. A restored alias counts against `max_aliases_per_user` like a new one. With catch-all mode off, `require_catchall` refuses every verb.

**Sending as another address.** `mail.send.deliver` settles From for the bot's mailbox before the approval gate. `mail.ownership.may_send_as` answers from the database: a user's own address and their live aliases, and nobody else's. A From other than `bot_email` with `[email] send_as` off, or with a database that cannot be read, is refused as `from_not_allowed`. The Message-ID is written to `sent_as` first, and a mark that cannot be written stops the send. A mail sent from an alias makes no room, participant or thread grant, and `match_thread` and `find_thread_room` drop its Message-ID, so an answer that quotes it can start no task. A release asks `may_send_as` again.

The bot's mail leaves from `bot_email`, whoever it is for. A caller names another address only for an alias, or for the user's own (`mail.ownership.user_address`) with `Sender.as_user` set. The user's own without the flag is `from_not_allowed`, so the bot's name never stands beside it.

For an account nobody reads with `send_from_own_address`, `deliver` turns the bot's sender into the account's own address with `as_user` set, when the mail has a recipient who is not the account and is not `system` mail. So the name, the envelope, the `sent_as` mark and a held draft follow the rules for mail written as the user. Nobody who calls `deliver` chooses this. Without an address to send from, or with a setting that cannot be read, the mail leaves from `bot_email`.

`Sender.as_user` marks a mail written as the user. `deliver` takes no name from its caller. It puts the bot's name beside `bot_email` and none beside an alias. With the flag it puts the user's `full_name`, or `display_name` when that is empty, beside their address, `<user> via <bot>` beside `bot_email`, and refuses an alias.

`bot_email` belongs to every user, so the seam also decides where an answer goes. It sets `Reply-To` to `per_user_address` on a mail written as the user from there, and on one the bot wrote (origin `user` or `approved`) with any recipient, Bcc included, who is not in the user's `own_addresses`. A `Reply-To` from the caller stays. An invitation goes to the user alone and gets none.

A held draft stores the name it showed (`from_name`), the flag (`as_user`) and the `Reply-To`, and `from_addr` even when that is `bot_email`. Its release passes on the flag alone, so `deliver` fills in the name again, and sets `Sender.as_shown`, so that a draft shown with the bot's address is not moved to the account's. `init_db` takes the user's own address off a waiting draft without the flag, which then leaves from `bot_email`.

**Delivery reports.** A report carries the text of the mail it is about, so `mail.ownership.resolve_email_owner` places it by that mail and never calls it shared. A `multipart/report` is placed before the sender is looked at, since a server may write one under a user's own address. The null return path and a `MAILER-DAEMON` or `postmaster` sender count only when the address is no user's: an automatic reply has the null path too. The Message-ID of the returned mail decides, looked up in `sent_emails`; the report's own `References` and `In-Reply-To` count only when it returns none. With no owner the answer is a private one that is in no user's scope.

## Connected accounts and watching

`mail/accounts.py` is the store and `mail/connect.py` the one place where an IMAP or SMTP connection is made: verified TLS, and for a host that a user typed, an address check with the connection going to the address that was checked. The daemon connects, never the web process. The account test goes through a queue in the database (`mail/account_tests.py`). `SSL_CERT_FILE` and `SSL_CERT_DIR` in a process's environment name a private CA. On the stack both come from `host.env`, for the daemon and the web service alike. `httpx` reads `SSL_CERT_FILE` alone when it is set, so the file has to hold the system's certificates too.

`mail/watch.py` walks Gmail's history or an IMAP folder's UIDs. The cursor is in the reserved `_email_watch` namespace; the verb reads it and the scheduler writes it, once the prompt has succeeded. `mail/job_posture.py` decides whether a watching job runs as a correspondent and binds it to its message.

| Reason | When |
|---|---|
| `watch_needs_job` | Run anywhere but as a precheck |
| `watch_not_for_bot` | On the bot's mailbox |
| `watch_position_unknown` | The server does not say where the folder ends |
| `posture_refused` | A verb, message, account or folder outside the job's one message |
| `posture_without_trigger` | A job that should run as a correspondent has no message. It fails before the model starts |
| `gmail_narrowing_refused` | Google issued no token for Gmail alone. Reconnecting Google is the remedy |

In a bound job, `thread` on Gmail shows the message being answered, the job's own mail, and what Gmail received from that sender's address after the job's first reply. It never shows the user's own mail. Times are Gmail's. On an IMAP account `thread` is refused, because headers the sender wrote decide what belongs to it. The answer is not indexed for recall. `read --headers` and `--raw` are refused there: the reply goes to the writer of the message, and headers name forwarding addresses and servers that the message itself does not.

The `google_workspace` skill neither sends nor reads Gmail. The email skill is the one way in and out, so its gate and the check below hold for every account.

## Istota's own auth mail

`mail/marks.py` decides whether a task may see a message. `MessageMarks` is built where a message is parsed (`marks_of` for MIME, `gmail_marks` for a Gmail payload) and carried on `Email` and `EmailEnvelope`. `is_auth_mail(conn, email)` is the one question, and every reader asks it.

`webui/auth_mail.send_auth_email` is the one sender of auth mail. It sets `X-Istota-Auth-Mail`, chooses the Message-ID and records it in `auth_mail_ids` before the send, so a new kind of auth mail is covered by going through it. There are two marks because a provider can lose either one: some relays and mail APIs write a Message-ID of their own, and some forwarders drop headers they do not know. Neither is a secret. A stranger who writes one hides their own mail and nothing else.

The check looks at the message, at what it answers (`In-Reply-To`, `References`) and at the messages it carries, a `.eml` file included, to a depth of three. It never looks at the text. Gmail does not open a `.eml` file, so `mail.gmail_message.gmail_full_email` fetches it before the message is shown, up to 2 MB and ten files, and `attachments` checks every file as it saves it. For `read --raw` the source is a second fetch from Gmail, while on IMAP it is the bytes the checked message was parsed from (`Email.source`). On every account `_refused_source` asks again of the source, with `marks_of_source`: it opens each part as a message whatever its name or type, to a depth of ten, because the source shows parts that no attachment list names. What lies deeper is refused. A quoted answer to a mail whose Message-ID a relay replaced carries neither mark. An id is not learned from a marked message, since a stranger could then mark somebody else's.

The library functions (`list_emails`, `search_emails`, `fetch_emails_full`) drop nothing, because the poller keeps its own cursor over them. The verbs and the briefing sources ask. `_shown` fetches further when mail was withheld, so a page is as long as `--limit` allows and its length says nothing. It stops after 200 messages more, because anyone can send marked mail. `tests/test_auth_mail_reads.py` lists every function that fetches mail and fails on a new one.
