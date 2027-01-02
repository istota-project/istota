---
sidebar_label: Email
---

# Email

How the bot receives, answers and sends mail. The settings are in [`[email]`](../configuration/messaging.md#email) and [`[scheduler]`](../configuration/scheduler.md), the commands `!confirm`, `!drafts`, `!trust` and `!flagged` in [Commands](../commands.md). Mail is read over IMAP and sent over SMTP; a user's Gmail goes through the Gmail API.

## Addresses

There are two modes. In the ordinary one, the bot has one mailbox and tells its users apart by what follows a `+`. In [catch-all mode](#catch-all-mode), it has a domain of its own and receives all mail there.

| Use | Ordinary, with `istota@example.com` | Catch-all, with `istota@bot.example.com` |
|---|---|---|
| Users write to the bot here, from their own addresses. Mail from anyone else is ignored, unless it answers a mail the bot sent | `istota@example.com` | `istota@bot.example.com` |
| The address of the user `alice`. Anyone can write to it | `istota+alice@example.com` | `alice@bot.example.com`. The one with the `+` works too |
| A signup address, used when the bot opens an account somewhere | `istota+alice+shop@example.com` | A random [alias](#aliases), such as `k7m2q9x4t8wd@bot.example.com` |

Mail the bot writes leaves as the bot's own address. In catch-all mode, mail written as the user can leave from their address, and mail for an alias [from the alias](#sending-as-another-address).

A **signup address** takes mail only while the credential it was made for exists. Such mail is stored and never read as a request. The first one starts one follow-up task, with a text that Istota wrote, if it comes within `signup_task_window_minutes` (30) of the address being opened. Others raise a notification. Mail to an unknown or closed signup address is ignored.

In catch-all mode a new signup address is an alias. The same rules hold for it. It counts against `max_aliases_per_user`, and when no alias can be made the bot stores no credential. A signup address made before the mode was turned on goes on as it was.

### The shared address

The operator can set one address for mail that is meant for everybody, such as newsletters: [`shared_address`](../configuration/messaging.md#email). There is none until then. Users see it in Settings > Email.

- Every user can read the mail sent there, by asking the bot. Any user can mark it as read or unread, and only an admin can have it deleted.
- It never starts a task and gets no answer.
- A delivery report sent there is not shared.
- Shared blocks and group briefings take their newsletters from this address alone. So does a user's own briefing, and an admin's also reads mail to the bot's address that belongs to nobody.
- When the setting is changed or removed, mail to the old address, new or already in the mailbox, is not read for anybody.

## Catch-all mode

[`catchall_domain`](../configuration/messaging.md#email) turns it on. **Istota then takes all mail for the domain of `bot_email`, whoever it is for.** The only exceptions are the addresses the mail server answers itself, such as `postmaster@` and `abuse@`. So nobody else may have mail at that domain: a colleague's `anna@bot.example.com` would arrive at Istota and be thrown away. A subdomain that is only for the bot is the usual choice.

Setup and Admin > Configuration offer the mode and never turn it on by themselves. The mail server has to deliver every address at the domain into the bot's mailbox, and [the guide](../../how-to/connect/set-up-the-bot-mailbox.md#give-the-bot-a-domain-of-its-own) says how to test that first.

| Mail to | What happens |
|---|---|
| The bot, or a user's address | It is handled [as in the ordinary mode](#which-user-a-mail-belongs-to) |
| An alias in use | It is stored for the alias's owner, made into a post in their feeds, or only counted |
| An alias that was turned off, or an address nobody has | Ignored. `istota doctor` counts it |
| The [shared address](#the-shared-address) | It is kept for every user to read |
| A name in `reserved_local_parts` | Ignored. The mail server should answer these itself |

Mail from a sender at the bot's own domain is ignored too, apart from the mail server's delivery reports, since nobody has a mailbox there.

When the mode is turned off, `alice@bot.example.com` stops working and the address with the `+` goes on. The aliases stay in the database with their mail, take no new mail, and cannot be seen or used until the mode is on again.

### Aliases

An alias is a random address, made for one user and one service. It says neither whose it is nor what it is for. A user makes one [in Settings > Email or in chat](../../how-to/connect/use-an-email-alias.md), and the operator with [`istota alias`](../cli/istota.md#aliases).

**Mail to an alias never starts a task, whoever wrote it**, the owner included. The one exception is the single follow-up of a signup, above. The bot reads the rest only when its owner asks.

| | |
|---|---|
| Stored | Sender, subject and text. Attachments are not kept with it. A long text keeps its start and its end |
| Notice | The owner gets a [notification](../notifications.md) for each stored mail, unless the mail started a signup's follow-up task. It opens the mail in Settings > Email. The bell has the sender and the subject, and so does the iPhone app's alert with previews on. An alert sent anywhere else names only the alias |
| "Not kept" | An alias made without notices counts its mail and stores none of it |
| Made for feeds | Mail becomes [posts in the owner's feeds](../modules/feeds.md#addresses). Only a request to confirm a subscription, sign-in mail and receipts are stored here. Made and removed in the feed settings |
| Text removed after | `signup_body_retention_days` (14). Sender, subject and date stay |
| Kept for each alias | The newest `max_filed_per_alias` (200) |
| Stored in an hour | `max_filed_per_alias_per_hour` (30). More is counted and thrown away |
| Turned off | New mail is thrown away. The mail that was stored stays, and the address is never given to anybody else |
| Turned on again | It takes mail from then on. What came in between is lost |
| Made for a stored credential | It is turned off by removing the credential, and not by itself |

**Mail sent to an alias by Bcc is matched only if the mail server writes the recipient into a header.** Such a mail names the alias nowhere else. `recipient_headers` lists the headers Istota reads, and `istota email probe` says which one the server writes, if any. Without one, an alias still gets the mail that names it in To or Cc.

### Sending as another address

[`send_as`](../configuration/messaging.md#email) decides whether mail leaves from anything but the bot's address. `istota email probe` says what the mail server allows.

| `send_as` | The recipient sees | What still shows the bot |
|---|---|---|
| `off` | The bot's address | |
| `header` | The other address | **The bot's address stays in the source of the mail**, as the envelope sender (`Return-Path`). Some mail programs show it beside the sender |
| `full` | The other address, as envelope sender too | A mail server can still write the login name into a `Received` line. The domain is the bot's in any case |

### What a recipient sees

The sender says who wrote the mail:

| Mail | From | Reply-To |
|---|---|---|
| Istota's own mail: briefings, notifications, sign-in codes, invitations | `Istota <istota@example.com>` | None |
| Written by the bot, to the user alone, at one or more of their own addresses | `Istota <istota@example.com>` | None |
| Written by the bot, with anyone else on it, in Cc or Bcc too | `Istota <istota@example.com>` | The user's incoming address |
| Written as the user, when they ask for that | `Alice Example <alice@example.com>` | None |
| Written as the user, who has no address to send from | `Alice Example via Istota <istota@example.com>` | The user's incoming address |
| Written by the bot for an [account nobody reads](#accounts-nobody-reads) that is set to send from its own address, with anyone else on it | `Front Desk <frontdesk@example.com>` | None |
| From an alias | The address alone | None |

- The incoming address is `alice@example.com` where the bot has a domain of its own, and `istota+alice@example.com` elsewhere. An answer sent there is the user's, also when it does not name the mail it answers. This does not depend on `send_as`. A `Reply-To` given for the mail stays as it is.
- Somebody who writes a new mail to the bot's address, and not an answer, reaches no user in particular.
- The bot's name never stands beside the user's address. Only a mail written as the user leaves from there, and `--from` with that address is refused without `--as-user`. The mail of an account nobody reads can leave from there too, with the account's name.
- The user's name is the full name from their settings, or their display name when that is empty. A mail cannot be written as the user from an alias.
- A user has no address to send from with `send_as = "off"`, or when their ID cannot be a short address, such as one with the name of the bot's mailbox.
- The approval card and `!drafts` show the name and the address when a mail leaves from another address than the bot's, and when it is written as the user.
- A user's mail can leave only from that user's address or from one of their aliases in use.
- Mail from an alias carries no name beside the address. The answer to it is stored with the alias and starts nothing.
- The [approval rules](#which-outgoing-mail-waits) are the same. Whether an address is still allowed is checked again when a held mail goes out.

## Mail providers

Setup and Admin > Configuration have a list of providers. Choosing one fills in its servers and shows what has to be set up there. It does nothing else, and any other server with IMAP, SMTP and a password works as well. "Not known" means that this list has no statement of the provider on it. `istota email probe` answers the first and the third question for a mailbox you have.

| Provider | Every address into one mailbox | A subdomain as the domain | Sending as other addresses | Know first |
|---|---|---|---|---|
| Your own server, such as Stalwart (`self_hosted`) | Yes | Yes | Depends on the server | You run its DNS and see to it that its mail is accepted elsewhere. Stalwart has to [index mail headers](../../how-to/connect/set-up-the-bot-mailbox.md#prepare-it-at-the-provider) |
| Purelymail (`purelymail`) | Yes | Not known where the parent domain has its mail elsewhere | Not known | About 3,000 messages a day to addresses outside the account |
| Migadu (`migadu`) | Yes | Not known | Yes, with Wildcard Sending | The daily limits count incoming mail, so spam uses them up |
| Fastmail (`fastmail`) | Yes | Not known | Not known. Its help describes it for the web page only | Needs a plan with custom domains and app access |
| Google Workspace (`google_workspace`) | Yes | Not known | Not known | Needs 2-Step Verification and an app password, which an organization can turn off |
| Gmail (`gmail`) | No | No | No | The domain is Google's, so there is only the ordinary mode |

## Which user a mail belongs to

In [catch-all mode](#catch-all-mode), mail from the bot's own domain and mail to an address that is neither the bot's nor a user's are taken out first. They are never read as a request, and an alias outranks everything else the mail names. For the rest, the first line that applies decides:

1. Mail to a signup address is stored.
2. An answer to a held mail or draft, and a calendar's answer to an [invitation from Istota](../sharing.md), are handled at once. They start no task.
3. A reply on an [email thread](#email-threads) that Istota has as a room belongs to the thread's host. The host's own mail to the bot alone goes to [their private email room](#the-private-email-room) and not to the thread.
4. Mail with a user's plus address in To or Cc belongs to that user. In catch-all mode so does mail to the user ID at the bot's domain, such as `alice@bot.example.com`, with or without a tag (`alice+news@`). A user the mail server names in a header comes before the addresses in To and Cc. In the ordinary mode no such header is read, so mail that was forwarded with another address in To does not reach the user this way.
5. Mail from an address in a user's settings belongs to that user.
6. A reply to a mail the bot sent belongs to the user it was sent for.
7. Anything else is ignored. It stays in the mailbox until it is deleted there.

**An address can come from the user's Nextcloud account.** This happens once, when Istota starts and finds a user in `config.toml` who is not in its database yet and has no address there. The address of the Nextcloud account with the same ID is then saved in the user's settings. The bot's account can read it only where it may see other accounts' addresses, and nothing is saved while Nextcloud gives no answer about a user who has no address in Istota either. An address that is another user's, or that two of these Nextcloud accounts have, is saved for nobody. The log then has a warning that names the users, and the address can be added in the settings of the user it belongs to. After that the settings alone count: a new address in Nextcloud changes nothing, and one the user removes stays removed.

Mail to the [shared address](#the-shared-address) is taken out before a sender is matched, so it starts no task whoever wrote it. An alias, a user's address or a thread that the mail names as well still decides.

When a user asks the bot about its mailbox, it finds this mail:

| Mail | Who can read it |
|---|---|
| That belongs to a user | That user |
| To the shared address | Every user |
| From a stranger to the bot's plain address | Admins |

With one user and no admins file, that user is an admin. With several users and no admins file, nobody reads the third kind.

Mail keeps the user it came in for. It stays theirs in the mailbox when they change their address or delete the thread's room, and so do later replies on that thread. Three kinds of mail are shown to nobody: mail of an account that was removed, also to an account made later with the same ID, mail to a plus address that names no user, and some delivery reports.

A **delivery report**, such as "Undelivered Mail Returned to Sender", contains the mail it is about, so the bot finds it only for the user that mail was sent for. A report that names no user's mail, such as one on an invitation, is shown to nobody. The operator finds it in the mailbox itself.

## Which incoming mail waits

| Mail | What happens |
|---|---|
| From one of the user's own addresses | Depends on [`confirm_sender_match`](../configuration/messaging.md#mail-from-a-users-own-address). With `gate`, which a new install has, it waits. With `verify` it runs with the user's full reach if it passed the mail server's check, and waits otherwise. With `off` it always runs |
| From an address on the trusted list | Runs |
| From somebody new, to a user's address | Waits, unless the user [answers people they don't know](#answering-people-the-user-does-not-know) |
| On a thread, from somebody who is on it already | Runs. On a thread without a room yet, that is somebody the bot wrote to |
| On a thread, from somebody else | Waits |
| From an address with too many [flags](#flagged-senders) | Waits, on every route |
| From an address on the user's quiet list | Stored without a task |
| An [automatic reply](#automatic-replies) | Stored without a task |
| Above the [volume limits](#limits) | Stored without a task |

Mail that waits is not read by the model, and its attachments stay in the mailbox. The question goes to the user's alerts and to the bell. When the mail names one of the user's own addresses and their alerts go only to email or reach nobody, the question is mailed to the first address in their account, with the web app's address. It ends after [`confirmation_timeout_minutes`](../configuration/scheduler.md) (120).

A yes runs that mail and lets the sender on to that one thread. It does not put them on the trusted list. If the mail has left the mailbox before the yes, the task runs without the attachments and says so.

Attachments of other mail are saved in the user's `inbox/`.

### Automatic replies

An absence notice or a "we have received your message" starts no task and asks no question, whoever it is from. On a thread the bot is part of, it is shown in the thread's room if its sender is one of the people there. Any other stays in the mailbox, where the user can ask the bot about it.

Istota goes by the marks that the sender's mail program puts on such a mail, never by its subject or text. One without these marks is treated like any other mail, and so is a notification or a receipt from a help desk that is marked only as generated by a program. A delivery report is not an automatic reply.

### The trusted list

A user's own list in Settings > Email takes addresses and patterns, such as `*@example.com`. `!trust` adds one exact address. The list goes by the From address. It counts in two directions: mail from these people runs without a question, and mail to them goes out without approval, unless all outgoing mail is approved.

A pattern that matches everything (`*`) ends both checks for that user. Istota logs it, and `istota doctor` counts the users who have one.

## Answering people the user does not know

A user can [have the first mail of a stranger answered without being asked](../../how-to/chat/let-istota-answer-people-you-dont-know.md). Nobody then looks at such a mail before the bot works on it, so the account gets checks and limits of its own. An account without the setting has none of these.

Mail that the bot does not answer is either filed or passed on:

| | Filed | Passed on |
|---|---|---|
| Meant for | Mail that nobody has to see at once | Mail that a person should decide about |
| Under the bell | In the daily list | In one item for all such mail, which stays until it is dismissed, and in the daily list |
| Alert | None, but for one when first mail goes over the hourly or the daily limit | One when the item opens, not one for each mail |
| Who sees it | The user. For an [account nobody reads](#accounts-nobody-reads), its people | The same |

Both stay in the mailbox and start no task. For an account nobody reads, each mail that is passed on is also [a note of its own](#what-its-people-get), with an alert.

### First mail from a stranger

In this order, and the first that applies decides:

| Check | Then |
|---|---|
| The mail server marked it as spam, in the header that [`spam_header`](../configuration/messaging.md#email) names | Filed |
| It is from a mailing list or a newsletter, by its headers (`List-Id`, `List-Unsubscribe`, `Precedence: bulk` or `list`) | Filed |
| [The sender is not proved](#which-senders-count-as-proved) | Passed on |
| More than `email_stranger_hourly_limit` (10) or `email_stranger_daily_limit` (30) first mails were answered | Filed |
| The sender has had `email_stranger_sender_daily_limit` (10) mails answered in a day | Filed |
| A small model, without tools, reads the mail's headers and first 3,000 characters | Answered, filed (advertising, receipts, notifications) or passed on (complaints, legal matters, anything unclear). An [account nobody reads](#accounts-nobody-reads) works on those too, see below |

If the model cannot be reached or gives no clear answer, the mail is passed on. After two such mails in a row, the rest of the first mail found at the same time is passed on without asking. It reads at most `email_stranger_classifier_daily_limit` (200) mails a day for one account, and those after that are passed on. `stranger_classifier = false` leaves it out.

Nobody waits for the mail of an account nobody reads, so what the model finds to be for a person starts a task there as well. The bot is told that the mail was sorted that way. It answers as far as the account's `USER.md` covers it, and otherwise says in its note what is needed. That note is never one of the quiet ones.

### Later mail

Mail on a thread that a stranger opened, and mail from people on the trusted list:

| Limit | Default | Beyond it |
|---|---|---|
| Answers on one thread without a person stepping in | `email_stranger_thread_answers` (6). `email_trusted_thread_answers` (20) for a trusted sender | Passed on |
| Mail from one sender in a day | `email_stranger_sender_daily_limit` (10). `email_trusted_sender_daily_limit` (60) for a trusted sender | Passed on |
| Later mail on all threads of strangers together, in a day | `email_stranger_thread_daily_limit` (60) | Passed on |

- **A person steps in** when the user writes on the thread, asks for a mail on it in a chat, approves a held answer, or has a passed-on mail answered. For an account nobody reads, so does one of its people who says what to answer. The count then starts again. This limit is what ends an exchange between two programs.
- The higher limits for a trusted sender hold only for mail whose sender is proved, also on a thread that they opened. Other mail from a trusted address has a stranger's limits for a thread and for one sender. It is answered within them, since the user's list lets the address in.
- A pattern such as `*@partner.example` lets in addresses that anybody can make up. Mail from an address that only a pattern names, whose sender is not proved and which is on no thread, counts toward the limits for first mail from strangers. Beyond them it is filed, and so is mail that the mail server calls spam.
- Later mail from a stranger has to prove its sender too, or it is passed on.
- A flood of first mail leaves the people alone who are writing with the account already: the two have separate limits.

### Which senders count as proved

Your mail server checks each mail and writes the result into it. The sender is proved when the topmost result is from the server that [`authserv_id`](../configuration/messaging.md#email) names and says that DMARC passed for the domain in From. **Without `authserv_id` no stranger is answered**, and their mail is passed on.

Some domains publish no DMARC policy, so there is nothing to pass. With [`answer_senders_without_dmarc`](../configuration/messaging.md#email), their mail is answered when it has a valid DKIM signature of the same domain. [How to decide that](../../how-to/operate/run-a-mailbox-nobody-reads.md#decide-about-senders-without-a-dmarc-policy) is in the guide.

A mail that came through a forward can still be proved. Forwarding breaks the check of the sending server (SPF), and a signature that the forwarder left as it was passes.

### The daily list

At `filed_mail_digest_hour` (8), by the account's time zone, the mail that was not answered since the last list is put under the bell, with sender, subject and reason. It names up to 10 mails of each kind and counts the rest. There is no list on a day without such mail. The alert has the numbers only.

Each mail has a number. To have one answered, say so in a chat with the bot: "answer mail 123". The bot can also list them. This works on the web, in Talk and in WhatsApp, for the user and for the people of an account nobody reads. The mail is read again within a few minutes and answered past every check and limit here, and whether the answer waits follows the outbound approval as always.

It works until the mail is deleted from the mailbox, `email_retention_days` (7) after it came. The list says so.

## What somebody else's mail can reach

Mail that a user did not write runs as that user, with this reach. It holds for every correspondent: trusted, approved or a stranger, and for other Istota users.

| | |
|---|---|
| Loaded | The thread room's own notes, and the user's `USER.md` and skill additions, unless "What Istota remembers about you" under Settings > Email leaves them out. By default it does for a user who [answers people they don't know](#answering-people-the-user-does-not-know), and not for an [account nobody reads](#accounts-nobody-reads) |
| Not loaded | Memories, remembered facts, playbooks, pinned files, group notebooks |
| Skills | `email`, for the reply only; `skills`, `transcribe`, `whisper`, `markets` |
| Refused | Files, other skills, credentials, web search and web fetch, `CRON.md` and the other files in the workspace |

An admin can add skills for a user, and `web` for search and fetch: in the user's settings under "Also available to mail from others", or with `istota user ensure --correspondent-scope`. `files`, `memory`, `recall`, `memory_search` and `developer` cannot be added. **Whoever writes can ask for anything that was added, changes included.** Before you add `calendar`, share the user's calendars with the bot read-only, unless strangers may have events written. Nextcloud itself can mail the people whom an event invites, and no approval covers that mail.

The task can change the notes of the thread's room. The user's later turns there read them as room notes.

Without a [sandbox](../sandbox.md), the workspace is not closed off by the system and a shell command can reach it. `istota doctor` warns.

## The model for mail

A user's mail can run on a model of its own, set under Settings > Email, in the admin's form for the user, or with `istota user ensure --mail-model`. It counts for every mail that the bot answers for the user. Mail to a [signup address](#addresses) runs on the usual model. A model set in the room of a thread comes first. It has to be one that the user may choose in a room, on the brain and the provider that mail runs on. Empty is the model of the install.

## Flagged senders

The bot can report that a mail looks like an attempt to mislead it. Istota stores the address, the date and a reason from a fixed list, and none of the text. The user who got the mail sees the flags with `!flagged`.

A flag is stored only when the mail passed the mail server's sender check under [`authserv_id`](../configuration/messaging.md#email). **Without that setting there are no flags.** One mail gives one flag at most.

After `email_sender_flag_hold_threshold` flags (3) in `email_sender_flag_window_days` (90), all mail from the address waits. Being on a thread does not change that, nor does a pattern in the trusted list. An exact address on the trusted list does: its mail runs. Approving one mail leaves the flags. `!unflag` deletes them.

A mail that quotes such an attempt can be flagged by mistake.

Apart from flags, the bot can report suspicious content in a mail to the user. The report goes to their alerts and to the bell, and holds nothing.

## Which outgoing mail waits

Who the mail goes to decides, not what it says. One recipient in To, Cc or Bcc who does not clear holds the whole mail.

| Setting | In Settings > Email | Goes out at once when every recipient is |
|---|---|---|
| `all` | Ask me before every mail | One of the user's own addresses |
| `untrusted` | Ask me, except for people I trust | An own address, or on the trusted list |
| `outside_threads` | Ask me, except for people I trust and threads I'm part of | The same, or [cleared for this thread](#people-cleared-for-a-thread) |
| `off` | Never ask me | Anyone |

`outbound_approval_floor` is the least a user can choose, and what a lower stored value counts as. `outbound_approval_default` applies until they choose.

| Special case | |
|---|---|
| A scheduled job, an assignment, a `TASKS.md` line or a briefing with limited access | Counts as `all`. Only a job can be allowed to follow the user's setting, [with `send_mail`](../files/cron-md.md#mail) |
| Mail from such a task to Istota's own address | Refused |
| The user's own question on a thread, with the bot in To or addressed by name | The answer goes to exactly the people on that mail without waiting. This needs `authserv_id` and a passed sender check |
| Mail that Istota writes itself: sign-in codes, notifications, group briefings, `istota email test` and `istota email probe` | Never waits |
| The setting cannot be read, or the draft not stored | Refused, nothing is sent |

### Forwarded mail

A forward starts a new conversation. It has a note, the original's sender, date and subject, and its plain text. Attachments are not sent along unless the bot saves and attaches them, which you can ask for. A forward waits like any other mail.

### People cleared for a thread

Under `outside_threads`, a person is cleared for one thread by something the user did:

- **The user asked for the mail**, in a private chat other than SMS or by mail in their [private email room](#the-private-email-room), and wrote exactly one address that is not trusted. The mail goes out, and that person is cleared for the thread it starts. An own address counts too: with two addresses in the text, the mail waits. Quoted text and names of attachments do not count. Write the address, since Istota does not look up a name.
- **The user approved a draft.** Everyone in To and Cc is cleared for its thread. Bcc is not. This is stored under every setting.
- **The user said yes to somebody new**, on the thread or for a first mail, while this setting was on.

Nobody is cleared by writing, or by being copied in. A person stays cleared until `thread_grant_idle_days` (30) pass without mail from the bot to them on the thread. The next mail then waits once. The host sees the list in the room's settings under "Mail without approval" and can revoke each entry.

This works on threads in the bot's mailbox and in Gmail. In other connected mailboxes replies clear only trusted people. A scheduled job never clears anyone by itself.

## Held drafts

A held mail is a draft with a number. It is sent exactly as shown, and only the text can be edited. It never expires. After 24 hours there is one reminder.

| Where | What can be done |
|---|---|
| Web chat, the bell | Send, edit (chat only), discard |
| Private Talk room, own WhatsApp chat | A notice with a link; `!drafts`; for a single draft also an answer in plain words, as the next message |
| The link | Send, discard. Works once, for `draft_link_ttl_seconds` (24 hours) |
| SMS | `!drafts discard` only |
| [By mail](#answers-by-mail) | `!drafts send` and `!drafts discard`, with the number |
| Shared rooms | Nothing |

| State | Meaning |
|---|---|
| Waiting | Neither sent nor discarded |
| Sending | Approved and going out. Nothing can be done until it is sent or has failed |
| Send interrupted | Istota stopped while sending. The mail may be out. Look in the Sent folder, then press Dismiss in web chat or under the bell. It closes the draft and sends nothing |
| Sent, discarded | Done |

The review page of an HTML mail lists the addresses that the mail loads or links to, up to 100. A held briefing goes out as plain text.

## Answers by mail

A question about a held mail or a draft can be answered by mail when `authserv_id` is set and the answer passes the mail server's sender check, whatever `confirm_sender_match` says. It must come from one of the user's own addresses and have a plain-text part.

| First line | |
|---|---|
| `!confirm 42`, `!confirm 42 no`, `!confirm 42 yes trust` | For incoming mail |
| `yes`, `no`, `yes trust`, as a reply to the question | The same |
| `!drafts`, `!drafts send 7`, `!drafts discard 7` | For drafts. The number is always needed |

Istota mails back what it did. An answer that does not pass is dropped, with one notice to the user.

## Email threads

A thread with somebody other than the user and the bot becomes a [shared room](../shared-rooms.md) for the user whose thread it is, the host. That happens when:

- the bot sends a mail to somebody else for the user
- a stranger's first mail to the user's address is let in
- two or more people besides the bot are on a mail that belongs to the user

Everyone in From, To and Cc is a participant. Mail between the host and the bot alone is not part of the thread, also when it is a reply on it. The host is the only member, and other Istota users on it count as correspondents.

### When the bot replies

For a user's mail. An [account nobody reads](#accounts-nobody-reads) answers all of it.

| Mail from | The bot replies when |
|---|---|
| The host | It is in To, or the new text names it. In Cc it only listens |
| Somebody else | The new text names it, or the host is neither in To nor in Cc |

Naming is `@Istota` anywhere, or the bot's name as the first word of a line. Quoted text does not count.

The bot reads the To and Cc of the mail it answers, names included, so it knows who gets its reply. It sees up to 50 addresses of each and how many there are beyond that. It does not see Bcc.

A reply goes to the people on the mail it answers, as far as the rules above let it out. The sender is in To and everyone else in Cc. A mail that arrives in the meantime adds nobody, but somebody it dropped from the thread gets no reply. A mail with only one person besides the bot, or without the host, drops nobody. If the host is not on the mail being answered, a later one from or to its sender counts as well. `!istota off` as the first line of a mail [switches the bot off](../../how-to/chat/switch-istota-off-in-a-room.md) on the thread. The bot does not say that it is an AI, unless `thread_disclosure_footer` is on.

### The thread in web chat

The room is a read-only list of the mails, under "Email threads" in the sidebar. A symbol shows whether the sender is trusted, passed the mail server's check, failed it or was not checked. "Discuss in private chat" in a mail's menu opens the user's private chat about this thread.

### The note in the private chat

What the bot has to say to the host goes to their private chat, never into the thread. The host gets a note:

- for every mail they were not on
- when they were on it, only if a reply waits for approval, a question waits, a send failed, or the bot has something for them alone
- on a thread that they [archived](../web-chat.md#archived-rooms), whether they were on the mail or not, only if a reply waits for approval, a question waits, or a send failed

It gives the sender, the thread, the start of the new text, and what happened. A reply to the note is about that thread.

## The private email room

Mail between a user and the bot alone is one room of the user's. Their first mail makes it. A user can write to the bot alone from a thread they host: the question and the answer stay in this room, and nobody else on the thread gets them. The bot then has only what the mail quotes of the thread, and can look the thread up when asked. Another user's mail to the bot alone from the thread is still the thread's. In web chat it is read-only: write a mail to go on. Mail that the bot sends to the user's own addresses is added to it. A scheduled job delivers there with `target = "email"`.

## Accounts nobody reads

An account can have no person behind it, such as a front desk. An admin then sets who it [answers to](../configuration/modules-and-users.md#usersid): one user, or a group. [The guide](../../how-to/operate/run-a-mailbox-nobody-reads.md) sets one up. An admin's account always answers for itself, whatever is stored. The people are the group's members who can sign in, without the account itself and without any who themselves answer to somebody.

What is different with its mail:

| | |
|---|---|
| All mail that is let in | Counts as meant for the bot, whichever address it went to. The rules on [when the bot replies](#when-the-bot-replies) do not apply |
| Mail from one of the account's own addresses, such as from a contact form | Somebody else's mail, with [that reach](#what-somebody-elses-mail-can-reach). Whether it waits follows [`confirm_sender_match`](../configuration/messaging.md#mail-from-a-users-own-address) as for anybody |
| Replies | Leave out the account's own addresses. When nobody else is on the mail, none is sent |
| Its public address is not in its settings | Each reply goes there as well |
| `!confirm` and `!drafts` mailed from its own address | Do nothing |
| The sender, when an admin turns on [`send_from_own_address`](../configuration/modules-and-users.md#usersid) | What the bot writes to others for the account leaves from the account's own address, with its full name or display name |

`send_from_own_address` is off by default. It changes nothing about mail to the account's own addresses alone, from an alias or from a connected account, about Istota's own mail, or about what waits for approval. Where the account [has no address to send from](#what-a-recipient-sees), its mail leaves from the bot's address, and the account's settings and `istota doctor` say why. With `send_as = "header"` the bot's address stays in the source of the mail. A draft that waits keeps the sender its card shows. If that address is no longer allowed, sending the draft is refused.

Which mail waits, the limits, the quiet list and flags are the same as for any account that [answers strangers](#answering-people-the-user-does-not-know).

### What its people get

| | Under the bell | Elsewhere |
|---|---|---|
| A note for every mail the bot dealt with: who wrote, what happened, and the start of the mail | Yes | For a person, in their private chat. For a group, in the room the admin chose, if there is one |
| Mail the bot found nothing to do for | Yes, not counted | |
| Mail that was not answered because the run failed or was cut off by a restart | Yes, with sender, subject and reason | The same note, in the same place |
| Held replies, questions, held mail and other alerts | Yes | |
| Mail that was [passed on](#answering-people-the-user-does-not-know) without an answer | Yes, in one item for all of it | A note for each, with sender, subject, reason, the start of the mail and its number |
| First mail over the hourly or the daily limit | Yes, once for each hour or day | One note, with how many wait |
| Mail that was [filed](#answering-people-the-user-does-not-know) | In the daily list | |

For all but the mail that needed nothing, each person gets an alert by [their own settings](../delivery-routing.md), with the account's name in front. It says what kind of thing it is and to look under the bell, without the mail's text. How items of another account look and close is in [Notifications](../notifications.md#items-of-another-account).

There are at most `email_passed_on_hourly_limit` (10) notes about passed-on mail in an hour for one account, and one more that says there are others. The rest is under the bell and in the daily list, or ask the bot which mail was not answered. In a note about mail without an answer, web chat shows the sender's text as it was written, and links and formatting in it do nothing. WhatsApp makes a web address in it a link.

The room has to be one that the group owns. A Talk or WhatsApp room that a group runs does not count, nor one the group is only linked to. When the bot is switched off in the room, the notes are under the bell only. A question about the note, asked as a reply to it, gets the mail as text somebody else wrote.

### Answering the sender through the bot

In the chat that has the note, any of its people can say what to tell the sender, for up to 7 days after the note.

| | |
|---|---|
| What is passed on | The person's own message, word for word, up to 4,000 characters. No files, and nothing else the bot knows about them |
| Who writes the mail | The bot, as the account, with the account's `USER.md` and what [somebody else's mail can reach](#what-somebody-elses-mail-can-reach) |
| Who gets it | The people on the mail that the note is about |
| Approval | The message counts as one, so the mail does not wait, whatever the account's outbound approval says |
| Afterwards | The sent text is posted in the chat, and the mail log says who answered |
| Where | Web, Talk and WhatsApp. Not by SMS, and not from the bell |

This works for mail the bot worked on, a failed run included. Passed-on mail has no such run: say "answer mail 123" with the number in its note.

An earlier reply that still waits for approval stays there. Discard it, or the sender gets both.

An answer to held mail or to a held reply [clears people for the thread](#people-cleared-for-a-thread) as the account's own answer would, and can be revoked in the same way.

### The mail log

Istota keeps one file a month in the account's folder in the workspace, `mail-log/YYYY-MM.md` in the bot's folder, by the account's time zone. The bot does not write it, and the task that answers a mail cannot read or change it.

| Logged | |
|---|---|
| Each mail the bot dealt with | Time, task, sender, subject, outcome, the bot's note, and the reply that was sent |
| A reply that waits | "Reply held for approval", without the text. When it is sent, discarded or dismissed, a second entry says by whom, with the text unless it was discarded |
| A run that failed | "Not answered: the run failed." |
| Mail that was passed on | "Not answered: passed on", with the reason |

Not logged: other mail that was stored without a task, such as filed mail or an [automatic reply](#automatic-replies), held mail that was declined or timed out, and a run that somebody stopped. An entry that cannot be written is tried again for 90 days. Istota never deletes the files.

A mail without a Message-ID has no thread, so the bot normally cannot reply to it. The note and the log say so, with the mail and what the bot made of it.

### When nobody is left

The account may lose all its people: the user is disabled or removed, the last member leaves, or the group is archived. Mail is still answered and logged. Its notices go where the account's own settings send them. Every admin gets a notification, again each day until somebody is chosen, and `istota doctor` warns.

## Connected accounts

| | An IMAP account | Gmail |
|---|---|---|
| Connected with | Server and password, in Settings > Email or [`istota mail-account`](../cli/istota.md) | [Google](../google-workspace.md), with Gmail |
| Name | Chosen by the user | `gmail` |
| Read only or read and send | "Allow sending" | The Gmail access level. Sending needs `gmail.modify` in the operator's [`scopes`](../configuration/integrations.md#google_workspace) |
| Delete | No | To the trash, after the user confirms |
| Search | IMAP | Gmail's own, such as `from:anna@example.com newer_than:7d` |
| Lists of senders and newsletters | Yes | No |
| Copy of sent mail | In the folder the user names, or none | Kept by Gmail |
| `[mail_accounts]` | Applies | Does not apply |

- Outgoing mail follows [the same rules](#which-outgoing-mail-waits) as the bot's own.
- Replies go to the user's mailbox. They make no room and start no task.
- A folder of an IMAP account can be [read as feeds](../modules/feeds.md#mail-account-folders). Every task that can read the feeds can then read that mail.
- Otherwise only the user's own turns and jobs reach an account. Mail from somebody else does not, except the message a [watching job](#watching-an-account) answers.
- `istota snapshot` leaves accounts out. A restored database has them.
- On an install with several users and no sandbox, the web app takes no passwords.

## Checking where a mail came from

You can ask the bot whether a mail is genuine. `istota-skill email read` has two options for that, in the bot's mailbox, in connected IMAP accounts and in Gmail. They show no mail that `read` does not show, and do not mark it as read. `--raw` is also refused, with `sign_in_mail_withheld`, when any part of the mail holds one of Istota's own sign-in mails.

| Option | Shows |
|---|---|
| `--headers` | Every header in the order it arrived, repeated ones too, up to 32 KiB. Also what the receiving mail server recorded about the sender |
| `--raw` | The source of the mail, up to 128 KiB, and its full size |

Whatever is longer is cut, and the answer says so. A byte that is not UTF-8 is shown as a replacement character.

A sender can write a server's verdict into the mail themselves. The bot gets a verdict only where Istota knows which header the server added:

| Mailbox | Verdict |
|---|---|
| The bot's | When [`authserv_id`](../configuration/messaging.md#email) is set and the topmost header has that name. This relies on the server to [remove such headers](../../how-to/connect/set-up-the-bot-mailbox.md) from mail that arrives with them |
| Gmail | When Gmail took the mail in itself. Mail that was imported, or fetched from another mailbox, has none |
| A connected IMAP account | Never. The headers are shown without one |

`pass` means that the server confirmed the domain in From (DMARC). It does not say which person there wrote the mail, nor that the domain is the one you think of. `fail`, `none` and `misaligned` mean that the domain was not confirmed. Other words mostly mean that the header gives no clear answer, and a note says so. Real mail can end there too, when it was forwarded or its domain has no DMARC policy.

The headers of a mail that belongs to nobody can name the address it was delivered to, and admins can read such mail. A job that [answers one message](#watching-an-account) as a correspondent has neither option.

## Mail the bot does not read

Istota's own [sign-in codes, invitations and reset links](../web-interface.md#signing-in) are for the user alone. The email skill, `email watch` and the briefing sources `email` and `my_email` leave them out, in the bot's mailbox, in connected IMAP accounts and in Gmail. So does [mail that is read as feeds](../modules/feeds.md#mail).

| | |
|---|---|
| Lists and searches | The mail is not in them. `--limit` counts what is shown, unless more than 200 such mails are in the way |
| `read`, `thread`, `attachments`, `reply`, `reply-all`, `forward` | Refused with `sign_in_mail_withheld` |
| `mark`, `delete` | Work, since they show nothing of the mail |
| `email watch` | Passes over it and goes on with the next |

Istota marks such a mail with the header `X-Istota-Auth-Mail` and keeps its Message-ID for 30 days, or as long as the longest link lives. Either is enough, so a copy whose Message-ID a relay replaced is still known. An answer is known by the Message-ID it refers to, and a mail that carries such a mail as an attachment by either. On Gmail a list shows a mail with an attached mail file, and the file is checked when the mail is read. The text does not matter: a mail that only mentions a code is read as usual.

These are not known:

- Text pasted into a new mail, by a forward without a reference to the original, for example.
- An answer that quotes a mail whose Message-ID a relay had replaced.
- A copy that lost the header and has another Message-ID.
- A mail from before Istota marked such mail.
- A mail inside an archive, such as a `.zip`.

When Istota's database cannot be read, the verbs read nothing. On a connected account the reason is `mail_check_unavailable`.

## Watching an account

`istota-skill email watch` is a [precheck](../files/cron-md.md#prechecks) for a scheduled job. Anywhere else it is refused.

| Option | |
|---|---|
| `--account NAME` | Required. Any account but the bot's mailbox |
| `--folder NAME` | `INBOX` if left out. For Gmail a label |
| `--from PATTERN`, `--to PATTERN` | Can be repeated; one match is enough. `--to` looks at Cc too |
| `--subject TEXT` | Text in the subject, in upper or lower case |

A mail has to match every kind of option that is given. Each run reports one mail, and the job runs again at once if more is waiting. A mail counts as done when the job's prompt succeeded with it.

It reports nothing and starts from now on its first run, after the job was off, and when the server no longer knows the old position. Mail that arrived before is then not answered. Mail from the user, the account or Istota is never reported. A job that runs as a correspondent is not given [automatic replies](#automatic-replies). A mail in an IMAP account that cannot be parsed is reported whatever the filters say, with a note in place of its text.

A job that runs as a correspondent reaches the one message: reading it, its attachments, and a reply to it. On Gmail it also sees its own mails on the thread, and mail under that sender's address that came after the job's first one. The user's own mails are never shown. A `skill:` job cannot reach accounts.

## Limits

All are under [`[scheduler]`](../configuration/scheduler.md). An account that answers strangers has [more of them](#answering-people-the-user-does-not-know), and the mail of strangers then does not count toward the 60 an hour for the user.

| Setting | Default | Beyond it |
|---|---|---|
| `email_rate_limit_messages` per `email_rate_limit_window_seconds` | 60 an hour for a user | Stored without a task. The user is told once per window |
| `email_sender_rate_limit_messages` | 20 an hour for a sender | The same |
| `email_confirmation_prompts_per_window` | 3 for a sender, 1 for a [flagged](#flagged-senders) one | One notice covers the rest. Each mail still waits by itself |
| `email_max_body_chars` | 32,000 characters | The text is cut, with a note |
| `email_max_attachments` | 20 for a mail | Left in the mailbox, and named to the bot |
| `email_max_attachment_bytes` | 25 MiB for a mail | The same |
| `email_max_attachment_bytes_per_poll` | 100 MiB for one round | The same |
| `email_poll_batch_size` | 50 mails for one round | Taken in the next round, oldest first |

Stored mail stays in the mailbox, and the user can ask the bot to read it.

**Everything in the bot's folder older than `email_retention_days` (7) is deleted for good**, whether Istota handled it or not. `0` keeps it.

## What doctor checks

| Check | Warns when |
|---|---|
| `email.sender_match` | Mail from a user's own address is believed without a check |
| `email.confirmation_answers` | A user gets questions only by mail, and answers by mail are off |
| `email.sender_flags` | A user trusts a pattern, and flags are off |
| `email.answer_unknown_senders_auth` | A user answers strangers, and `authserv_id` is not set. Their mail is then passed on instead of answered, and there are no flags |
| `email.catch_all_trust` | A user trusts everybody |
| `accounts.unmonitored` | An [account nobody reads](#accounts-nobody-reads) has nobody left to receive its notices, is an admin's, does not answer strangers, or is set to send from its own address with no effect |
| `email.shared_address` | The shared address cannot be used, or a shared block or group briefing reads mail and there is none |
| `email.alias_config` | In catch-all mode, something around it is not in place: where the domain's mail goes, a user ID or address that cannot work there, or a setting that is read as off |
| `email.alias_recipient_header` | In catch-all mode, the last mails to aliases named them only in To or Cc |
| `email.alias_feeds` | In catch-all mode, an address whose mail is read as feeds has lost them, or its user has Feeds off |
| `email.alias_volume` | In catch-all mode, an alias went over its hourly limit, or 1,000 mails in a day went to addresses not in use |
| `mail.connect_verified` | The code that connects does not check certificates |
| `mail.account_isolation` | Account passwords would not be protected from other users' tasks |

Istota also sends an alert when mail that names a user's own address arrives without a passed check ([`dmarc_canary`](../configuration/messaging.md#email)). A user gets it once a day for each address and result. Neither this nor `email.sender_match` looks at the DMARC policy that a domain publishes. If a policy is weakened from `reject` to `none`, that shows only once a forged mail arrives.

## Used by

- [How to set up the bot's mailbox](../../how-to/connect/set-up-the-bot-mailbox.md)
- [How to approve or discard held mail](../../how-to/chat/approve-or-discard-held-mail.md)
- [How to run a mailbox nobody reads](../../how-to/operate/run-a-mailbox-nobody-reads.md)
- [About trust in email](../../explanation/email-trust.md)
