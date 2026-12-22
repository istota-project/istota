# Email

Istota polls an IMAP inbox for incoming messages and sends replies via SMTP.

## Receiving email

The email poller checks the configured IMAP folder (default: `INBOX`) at regular intervals. Before routing, mail to a signup address is filed (below), and a mail that answers a held request ([by email](#answering-a-held-mail-by-email)) or a calendar's reply to one of Istota's own invitations is handled and starts no task. Routing precedence for the rest:

1. **Thread room**: a mail whose `References` or `In-Reply-To` names a message in an existing [email thread room](#email-thread-rooms) belongs to that room's host, whatever its recipient line says
2. **Recipient plus-address**: `bot+user_id@domain` routes directly to the specified user
3. **Sender match**: sender email matched against user `email_addresses` config
4. **Thread match**: `References` or `In-Reply-To` matched against the `sent_emails` table, for a reply on a thread the bot sent before rooms were created at the send. The reply creates the thread's [room](#email-thread-rooms).

Mail that matches none of these is discarded.

A **signup address**, `bot+user_id+slug@domain`, files mail only while that credential's tag is open. The address is looked up as a whole tag, so user IDs containing `+` work.

When Istota creates a credential, its username defaults to a signup address if the bot mailbox is configured. The MTA must deliver addresses with two plus tags to that mailbox. A message to an open signup address is stored separately and marked `routing_method="signup"`; it is never used as a task prompt or sent through the sender confirmation gate. Read it with `istota-skill email signup-inbox --slug SLUG`. The returned content is untrusted, and ordinary mailbox reads exclude signup addresses. A message addressed to both an exact user and an unknown, pending, or closed signup tail is discarded. The first message within `[email] signup_task_window_minutes` (30 by default) creates one follow-up task with an Istota-authored prompt; setting it to 0 only files mail. The task's full result stays in the task log; Istota sends a fixed completion or failure notice that contains neither the email body nor the model's reply. Any later message, including one within the window after a task was minted, is filed and raises a notification for the user to inspect. Deleting the credential from the vault closes the tag. Filed bodies are cleared after `[email] signup_body_retention_days` (14 by default); the message rows remain.

Attachments are downloaded to `/Users/{user_id}/inbox/`. A mail held for your approval leaves its attachments in the mailbox: they are fetched and saved only once you approve it.

### Email confirmation gate

Emails from untrusted senders require explicit user confirmation before processing. This applies to:

- Plus-addressed emails (`bot+user_id@domain`) from senders not in the user's trusted list, unless the user [answers people they don't know](#answering-people-you-dont-know)
- Emails whose `From:` names one of the user's own addresses, when `confirm_sender_match` is `"verify"` (and the message did not authenticate) or `"gate"` (default: `"off"`, never)
- Replies on an email thread whose `From:` is not one of the thread's people, or, on a thread sent before rooms were created at the send, not one of the addresses the bot wrote to
- Mail from an address with enough [injection flags](#flagged-senders), even when a pattern in the trust list matches it or the sender is one of the thread's people

When an email is gated, a confirmation prompt goes out on the user's `alert` route (their alerts channel on Talk unless [delivery routing](../reference/delivery-routing.md) sends alerts elsewhere) and waits in the notification bell, asking them to approve, discard, or — for an external sender — trust them so later mail passes. It can be answered from the bell, with `!confirm <task-id>` on any surface, or [by email](#answering-a-held-mail-by-email). Trusted senders bypass the gate, apart from a flagged sender matched only by a pattern.

A reply from the contact the bot wrote to is not gated: that address is the one the bot chose to correspond with, so the reply carries the same evidence the send did. Someone *else* replying on that thread is, and it takes one approval per thread: a plain `yes` processes the mail and adds its sender to the thread's people, so their later mail on that thread is not gated again, while mail from them on any other thread still is. `yes trust` lets their mail through everywhere. The `Message-ID` alone is no longer enough, because it is not a secret: it travels to everyone Cc'd, everyone the thread is forwarded to, and into any public archive the thread reaches, and it never expires.

### `confirm_sender_match`

**This flag is a declaration about your inbound mail path, not a security feature you switch on for extra safety.** The bot treats a `From:` matching one of a user's `email_addresses` as proof that user sent the mail. SMTP `From:` is unauthenticated, so on its own that is a claim anyone who knows the address can make. The question the flag answers is *who checked it*:

- **`"off"` (default)** — "something upstream already authenticated the `From:`." Normally that means the receiving mail infrastructure enforces DMARC, so a forged message claiming your address is rejected at SMTP time and never reaches the folder the poller reads. Nothing asks you anything; mail you send the bot is processed immediately.
- **`"verify"`** — "ask the mail server." A message whose own stamp carries a verified, aligned `dmarc=pass` is processed immediately; anything else is held. Requires `authserv_id`, and the bot refuses to start without it.
- **`"gate"`** — "nothing upstream authenticates it, so ask me." Every message arriving with a user's own address on it is held until they approve it from their alert route or the notification bell, which the sender cannot reach.

The legacy booleans still load: `false` is `"off"` and `true` is `"gate"`, so an existing config keeps its exact behaviour with no edit.

Solving this at the MTA is strictly better than solving it here. It is silent, it costs nothing per message, and it cannot be talked past by a tired human approving a prompt. The gate exists for deployments that cannot do it upstream.

**`"verify"` is the setting worth reaching for, and it is why the other two are the way they are.** `"gate"` is noisy by construction: nothing in a plain SMTP message distinguishes you from someone claiming to be you, so it has to ask about every message you send the bot, which is why almost nobody leaves it on. Your mail server's own verdict is the signal that finally tells the two apart. With `"verify"`, mail that authenticates cleanly goes straight through and you are asked only when it does not — which on a working mail path is close to never.

It requires `authserv_id` because an unscoped verdict is read from whichever `Authentication-Results` header arrived on top, and in the case the gate matters — your server no longer stamping — that header is the sender's own. Gating on a value the sender writes is worse than not gating, because it reads as protection. The bot refuses to start rather than run that way.

Two things `"verify"` does not change. An unevaluable verdict is held, not passed: if the check cannot reach an answer you get the question, because holding costs one confirmation while the other direction runs an unauthenticated message on a check that never happened. And it narrows only what the *own-address claim* buys — an address you trusted deliberately, via `trusted_email_senders` or `!trust`, still goes through.

#### What the default assumes

Leaving the flag off makes the mail path load-bearing. Worth confirming, and re-confirming when the mail setup changes:

- Every domain in `email_addresses` publishes DMARC `p=reject` (or `quarantine`) with DKIM or SPF alignment. This is the *sending* domain's policy — check each domain you list, not only the main one.
- The bot's mailbox provider actually evaluates and enforces that policy. Publishing is the sender side; enforcement is the receiver side. A self-hosted MTA with no DMARC milter enforces nothing.
- No provider-level allowlist exempts your own address. "Always trust mail from …" rules are common, and defeat the check for precisely the address that matters.
- `poll_folder` is the folder the surviving mail lands in. Under `p=quarantine` a forgery goes to Junk, which is as good as a rejection here — but only because that folder is not polled.
- Nothing injects into the mailbox behind the check: internal relays, IMAP `APPEND`, webmail send-to-self.

Forwarding is the case that hurts legitimate mail rather than security. A forwarder breaks SPF and some rewrite `From:`, so mail forwarded into the bot may be rejected upstream or may route differently once it arrives.

#### The DMARC canary

Every item on that checklist can stop being true later, and none of them announce it. A DMARC record gets edited. The mailbox moves to a provider that does not enforce. Someone adds an "always trust mail from …" rule for the address the check is about. A forwarding path appears that lands mail behind the filter. The protection is gone and every surface still reports normal; the first sign would otherwise be a task that ran because someone forged a header.

`dmarc_canary` (on by default) is the automated version of the checklist. When mail routes on the strength of a user's own address, it reads the DMARC verdict the receiving MTA stamped in `Authentication-Results` and logs a warning — plus an alert — if that verdict is anything other than `pass`. Mail carrying no DMARC verdict at all is a separate case, silent by default; see `dmarc_canary_warn_on_missing` below. Silent when healthy.

Which header it reads depends on `authserv_id`. Unset, it reads the **topmost** one: each hop prepends its own, so while your MTA stamps, the top one is its stamp and everything below is whatever the sender chose to include. Set, it reads only the headers carrying your MTA's own authserv-id and discards the rest. Read the next section before leaving it unset.

Note that `dmarc=none` counts as a failure here, not as an absence. It means the sending domain publishes no policy — the "someone deleted the DMARC record" case — so it warns. A header the check cannot read cleanly also warns, rather than being treated as "no verdict": a sender can plant punctuation that hides the real verdict from a parser, and treating that as silence is exactly what would let them turn the check off.

What it catches, and when, is worth being precise about. Removing a DMARC record, or a mail path that stops evaluating DMARC, shows up on the next ordinary message. *Weakening* a policy from `p=reject` to `p=none` does not: legitimate mail still passes, so nothing looks wrong until someone actually forges your address — at which point the forgery itself trips the canary, rather than the config change that allowed it. Checking that your published policy is still `p=reject` stays a manual item on the checklist above.

One thing it is not: a **verifier**. It does not check DKIM itself, because if your MTA already rejects forgeries then re-implementing that check buys nothing, and getting it wrong is worse than not having it.

It used to be documented as "not a gate" as well, and under the default settings that is still true — nothing is blocked, held or rerouted, and `dmarc_canary` cannot cost you a message. But `confirm_sender_match = "verify"` makes the same verdict decide whether a self-addressed message runs. The detector and the control read one shared answer; which of the two you get is `confirm_sender_match`'s decision, not the canary's. See the next section.

It follows that an attacker who forges an `Authentication-Results: … dmarc=pass` header the check accepts suppresses the warning. That is fine, and worth being explicit about: the canary is not the boundary, the MTA is. Its job is catching misconfiguration and drift, not attack. A canary that can be silenced by the thing it is not defending against is still worth having — a canary mistaken for a control is not.

#### `authserv_id`, and why the default has a blind spot

"Topmost" is a proxy for "ours", and it holds only while your MTA stamps. The one drift case it cannot see is the one where the stamping itself stops: with no header of your own on the message, the topmost header is whatever the sender wrote, so a forged `Authentication-Results: mx.example.com; dmarc=pass header.from=you.example` reads as a healthy path. The canary reports normal, `dmarc_canary_warn_on_missing` never fires because a verdict is present, and the setting that would have made the drift visible is defeated by the drift.

`authserv_id` closes that. RFC 8601 puts the receiving host's own identity in the first field of the header, before the semicolon, and that field is what separates your stamp from one the sender wrote. Set it to your MTA's value — read it off the `Authentication-Results` header of a message you have actually received — and any header from another authserv-id is discarded rather than parsed.

Setting it says two things, and the second is what makes it worth setting. Your MTA stamps with this id, so a message arriving without your stamp contradicts your own configuration and warns on its own, without `dmarc_canary_warn_on_missing`. That flag keeps its narrower meaning: your stamp is there and carries no DMARC verdict.

It does not make the canary a boundary. A sender who knows your authserv-id — it is visible in every message your MTA has ever stamped, including replies to your own mail — can still forge a header naming it. What changes is that the forgery now has to be aimed at you, and the accident cannot happen at all.

**Finding the value.** It is the name before the first semicolon of the topmost `Authentication-Results` header on a message your mailbox received. Open the message's raw source ("Show original" in Gmail, "View source" or "Show message source" in most other mail apps) and look for a line like `Authentication-Results: mx.example.com; dkim=pass ...; dmarc=pass ...`; the value is `mx.example.com`. For Gmail and Google Workspace it is `mx.google.com`. Setup asks for it when you configure email, and a value there also sets `confirm_sender_match = "verify"`. `istota doctor` warns (`email.sender_match`) while `confirm_sender_match` is `"off"`.

You do not have to open a raw header. While `authserv_id` is blank, the next message that authenticates cleanly writes the observed id and the line to paste into the log, once. It has to be a message that passed: on a failing verdict the topmost header is the one under suspicion, and naming *its* authserv-id would be an invitation to scope the check to a spoofer's own stamp — so an alert about a failing check tells you the setting exists and deliberately names no value. Confirm the id is really your mail server before setting it either way.

#### Two checks that run either way

These apply to whichever header the canary reads, whether or not `authserv_id` is set.

It reports the `dkim=` and `spf=` verdicts alongside the DMARC one, because a `dkim=pass` next to a `dmarc=fail` is a partial misconfiguration and reads differently from a wholly broken path. Neither changes the verdict; DMARC is the verdict.

And it checks the `header.from` the MTA recorded against the `From:` domain the mail actually routed on. A `dmarc=pass` says the MTA authenticated some address, and taking that as a statement about *this* sender is the assumption worth dropping. A mismatch warns, and so does a `header.from` that is present but unreadable. A subdomain of the `From:` domain (or the other way round) counts as aligned, because DMARC's own relaxed mode aligns on the organizational domain and some MTAs record the domain they evaluated rather than the literal one. Many MTAs do not emit the property at all, and that absence is not a mismatch — it means the check could not run, so it stays silent.

**This is the one thing that changes for an existing deployment on upgrade.** Everything else here is either unchanged or waits for you to set `authserv_id`, but the alignment check runs on the default config, so a `dmarc=pass` about a different address that was previously silent now raises a warning. That is a finding worth seeing rather than noise, but it is new.

`dmarc_canary_warn_on_missing` (off by default) extends the check to mail whose stamp carries no DMARC verdict at all. It is off because a mail path that evaluates nothing would otherwise warn on every message, which trains you to ignore it. Turn it on once you know your MTA does evaluate DMARC — with `authserv_id` unset it is also the only way "the mailbox moved somewhere that does not evaluate DMARC" ever becomes visible.

Alerts are deduplicated per sender and verdict for 24 hours, so a persistently broken path does not flood the channel. The log warning is not deduplicated, so there is still a per-message record.

#### With `confirm_sender_match` set to verify or gate

It applies to whichever route the mail takes, not only to sender-match routing. Routing is decided by the recipient first, and the plus-address is public — it is the `From:` on every message the bot sends on the user's behalf — so a sender who knows the address the gate is about also knows how to arrive as a plus-addressed message instead. The same claim gets the same answer either way. Mail from a genuinely external sender is unaffected by the flag; it is gated or not on the existing plus-address rule.

Two escape hatches keep it usable. An address listed in the user's `trusted_email_senders` is exempt outright, and `!trust <address>` adds one at runtime. Both are deliberate grants rather than the header trusting itself — but an address trusted either way is then trusted for anyone who can spoof it, so a deployment that turns the flag on for the spoofing protection should not immediately trust its way back out of it. For that reason the confirmation prompt for a self-claim offers only `yes` and `no`; the `yes trust` shortcut is offered only for genuinely external senders, where trusting them costs nothing this gate protects.

Two limits to know. An unanswered confirmation is auto-cancelled after `scheduler.confirmation_timeout_minutes`, so leaving the flag on with nobody watching the alerts drops inbound mail rather than queuing it (an undeliverable prompt is logged as a warning). A held message leaves nothing in the user's storage: its attachments stay in the mailbox, named in the held task, and are fetched into `inbox/` when the approved task first runs. Declining one writes nothing at all. If the mail has left the mailbox by the time it is approved (retention, or a mailbox recreated since), the task runs without them and says so.

### Answering a held mail by email

A confirmation request reaches you wherever your alerts go, which can be your own inbox. You can answer it by mail in two ways: send the bot a mail whose first line is `!confirm <task-id>` (or `!confirm <task-id> no`, or `!confirm <task-id> yes trust`), or reply to the request itself, whose subject is `Confirm task #<id>`, with `yes`, `no` or `yes trust` on the first line. A reply counts only when it is a reply to the request the bot actually mailed (its `In-Reply-To` or `References` names that mail), so a lookalike mail with the same subject cannot collect your "yes". The bot mails back what it did. A mail with no plain-text part is not read as an answer.

An answer by mail is accepted only when it authenticates: the topmost `Authentication-Results` header must be your mail server's, under the [`authserv_id`](#authserv_id-and-why-the-default-has-a-blind-spot) you configured, with a DMARC pass whose `header.from` is your address's domain, and no other stamp of yours may disagree. This relies on your mail server removing any incoming `Authentication-Results` header that already names its own authserv-id (RFC 8601 section 5) and on every path into the polled folder going through it. If yours does not, or mail can reach the folder another way, leave `authserv_id` unset: a sender could otherwise write a header that looks like your server's. This holds whatever `confirm_sender_match` is set to, `off` included, because otherwise anyone writing `From:` with your address could approve held mail, and task numbers are easy to guess. Without `authserv_id` no answer by mail is accepted, and the request says where to answer instead (the web chat or Talk).

An answer that does not authenticate is dropped. It approves and discards nothing, creates no task and raises no second request. It is recorded in the mail ledger with the reason, and you get one notice saying an answer was ignored and why; the notice never repeats the mail. `istota doctor` warns (`email.confirmation_answers`) when a user's alerts reach only email and answers by mail are off.

### What trusting a sender means

One list, two meanings. `trusted_email_senders` decides both that this person's mail is processed without asking you, and that mail *to* this person is sent without waiting for your approval. Trusting someone so their newsletter stops interrupting you also authorizes the bot to write to them unprompted.

That is a deliberate trade — the alternative is two lists that drift apart — but it has one consequence worth knowing: every entry written before the outbound gate shipped was made under the narrower inbound-only meaning, and those entries now carry the wider one. Read your list once (`!trust` with no argument prints it) if that matters to you.

A catch-all pattern (`*`, `*@*`) therefore turns the `untrusted` outbound policy off entirely, and the inbound gate with it. It used to be the only way for one user to have mail go out without approval. It is not the way now: where the install's floor is `off`, choose "Don't approve outgoing mail" under [your own policy](#choosing-your-own-policy) instead, which leaves the inbound gate as it was. A user can choose any level at or above the floor, and the floor is `untrusted` by default, so on most installs the operator first sets `[email] outbound_approval_floor = "off"` (and `outbound_approval_default` to keep everyone else held). A catch-all is logged the first time a send checks it, and `istota doctor` warns (`email.catch_all_trust`) with a count of users who have one. Narrow the pattern rather than relying on either.

A catch-all was also the only way to have a stranger's first mail answered without your `yes`. That is now a setting of its own, [answering people you don't know](#answering-people-you-dont-know), which changes nothing outbound and keeps the checks a catch-all skips.

Trust decides whose mail gets an answer and whether that answer waits for approval. It does not decide what the bot can reach for that person: see [what someone else's mail can reach](#what-someone-elses-mail-can-reach). Anything the bot can read on such a turn, including your `USER.md` when it loads, the sender can ask for, and the reply goes to everyone on the thread. Trust senders sparingly, and prefer narrow patterns over a domain or a catch-all.

Trusted senders are configured at two levels:

- **Config-time**: `trusted_email_senders` in per-user config (supports fnmatch patterns like `*@company.com`)
- **Runtime**: managed via `!trust` from any surface with a composer — Talk, web chat, the CLI

```
!trust sender@example.com     # add trusted sender
!untrust sender@example.com   # remove trusted sender
!trust                         # list all trusted senders
```

Runtime trusted senders are stored in the database and checked alongside config-time patterns. `!trust` and `!untrust` take one exact address: a pasted `Name <address>` or `mailto:` link is reduced to the address, and anything that is not exactly one address, a pattern such as `*@company.com` included, gets the usage line. Patterns belong in the config. `yes trust` at an inbound confirmation prompt is the same grant, given inline.

### What someone else's mail can reach

Mail you did not write runs as you, on a short list of tools. That applies to a correspondent on an email thread, another Istota user on your thread, a held mail you approved, and any retry or subtask of those turns. Approving a held mail, or a question the bot parked about one, says the mail may be answered. It does not widen what the turn can reach.

- **What loads.** The thread room's own notes (its `CHANNEL.md` and memory folder), and your `USER.md` and your overlays for the skills the turn can use unless [your profile is left out](#your-profile-on-correspondents-turns). The sender can ask about anything here, so keep private notes about a correspondent out of that thread's room. Dated memories, recalled memories, remembered facts, playbooks, pinned files and group notebooks do not, because the sender's mail would be the search and the reply would carry the result. Recall has no setting, and is off the same way on a guest's turn in other shared rooms.
- **What it can use.** By default `email`, `skills`, `transcribe`, `whisper` and `markets`: the reply, the mail's own attachments, and public market data. On this turn `email` makes only the reply (`email output`). Every other verb, including reading the mailbox and sending elsewhere, answers `not_owner_turn`.
- **What it cannot do.** Your workspace is not mounted, so the turn cannot read your files or write `CRON.md`, `HEARTBEAT.md`, `TASKS.md`, `USER.md` or an overlay. No other skill, web search, web fetch or stored credential is there, and a skill added later starts out of reach. Writes it queues for after the task are dropped, except the reply, alerts to you, a [sender flag](#flagged-senders) and, when `calendar` is allowed, Istota calendar events.
- **What stays open.** The turn can still write the thread room's `CHANNEL.md`, as a guest's turn can in its room. Your own later turns on that thread see the file fenced as room notes, so a correspondent can plant text there.
- **What it leaves behind.** The turn is indexed under the thread room only, so your own later turns on that thread can recall it and your private recall cannot. The nightly memory pass does not read it.

An admin can widen the list for one user, by skill name, plus `web` for the native web search and fetch tools:

- `istota user ensure --name <user> --correspondent-scope calendar` (repeat the flag for more; the list replaces the old one), or `--clear-correspondent-scopes`
- the `correspondent_scopes` field in a settings plan
- "Also available to mail from others" in the Email section of the admin user editor

`[users.X] correspondent_scopes` in `config.toml` seeds only a user with no profile row. For an existing user it is ignored with a warning, so use one of the three above. A user cannot change their own list. `files`, `memory`, `recall`, `memory_search` and `developer` are refused everywhere. Whoever sends the mail can ask for anything you add, writes included, so share a calendar with the bot read-only unless it should take writes. Whether a CalDAV write by the bot makes Nextcloud mail the attendees itself, past the outbound gate, has not been checked.

Two limits depend on the deployment. On a shape with no sandbox, such as `istota serve` on macOS, the workspace stays mounted and the limit is the prompt, the skill proxy and the environment only, so a shell command can still write `CRON.md`; `istota doctor` warns. With `[security] skill_proxy_enabled = false` the skill CLIs do not learn who wrote the turn or what is withheld, so the `email` refusal does not apply; keep the proxy on, as the sandbox requires.

### Answering people you don't know

By default the first mail a stranger sends to your Istota address (`bot+user_id@domain`) waits for your `yes`. In Settings, Preferences, Mail from other people, "Mail from people you don't know" changes that. With "Answer without asking", such a mail opens a thread room and runs at once as a correspondent's turn, with the reach [described above](#what-someone-elses-mail-can-reach).

It covers a first mail to the plus-address only: no trusted sender, no thread. These are still held or filed whatever you choose:

- Mail whose `From:` is one of your own addresses, which keeps its [`confirm_sender_match`](#confirm_sender_match) gate.
- Mail from a [flagged sender](#flagged-senders).
- Mail over your volume limit, and mail from a quiet sender, which are filed before the gate.
- Someone who is not one of a thread's people writing on that thread, Cc'd or replying. They still need your `yes`.

A calendar invitation in such a mail is not added to your invitations, as it would not be for a held mail. It changes nothing outbound. The reply follows [your Sending mail setting](#choosing-your-own-policy): under "Approve mail to untrusted recipients" or "Approve all outgoing mail" it waits for your approval, since the stranger is not trusted. Under "Approve mail to untrusted recipients, except on threads I'm part of" it waits too, because answering a stranger writes no [grant](#threads-you-are-part-of). Under "Don't approve outgoing mail" it goes out. Answering a stranger never adds them to your trusted list.

The first entry in the list follows `[email] answer_unknown_senders_default` (false unless the operator sets it) and names what that is. An admin can set the value in the admin user editor, with `istota user ensure --answer-unknown-senders on|off` (`""` clears it), or in a settings plan. Each mail answered this way is marked in the mail ledger (`answered_unknown`), and the log has one line, `answered unknown sender user=<id> task=<id>`, with no address.

`istota doctor` warns (`email.answer_unknown_senders_auth`) with a count of users who answer unknown senders while `[email] authserv_id` is unset. Without it [sender flags](#flagged-senders) never count, so a stranger whose mail keeps trying to steer the bot is never held.

#### Your profile on correspondents' turns

"Your profile on correspondents' turns", on the same card, decides whether your `USER.md` and your skill overlays load when Istota answers mail someone else wrote. It applies to every correspondent's turn: trusted senders, people on a thread and strangers alike. "Leave my profile out" runs those turns with neither; the thread room's own notes still load.

Left on its default, it follows the setting above: your profile is left out while you answer people you don't know, and included otherwise, so turning on answering does not change the turns you already had without saying so on the card. A thread that answering a stranger started keeps your profile out after you turn answering off, unless you choose "Include my profile". Choose "Include my profile" or "Leave my profile out" to fix it either way. An admin can set it with `istota user ensure --correspondent-user-md on|off` (`""` clears it), in the admin user editor or in a settings plan.

### Suspicious email alerts

During task execution, if the agent detects suspicious content in an email (social engineering, prompt injection, exfiltration attempts), it writes an alert to a deferred JSON file. After task completion, the scheduler sends these alerts on the user's `alert` route and records each in the notification bell.

### Flagged senders

Istota keeps a per-address record of mail that looked like a prompt injection attempt. Once an address has enough flags, its mail to you is held for your approval before any model reads it. This is what bounds repeat attempts on an account that trusts everyone with `trusted_email_senders = ["*"]`, where every mail otherwise gets a paid model turn and an unheld reply.

**How a flag is earned.** A turn answering someone else's mail can write a deferred file saying the mail looks like an attempt, with a reason from a fixed set. It has one field, the reason. The daemon takes the sender and the user from the task and its mail record, so a mail telling the model to flag somebody else has nowhere to name them. The mail's text and the model's wording are not stored.

No flag is recorded unless all of these hold:

- The turn is a correspondent's. Your own turn records nothing, so forwarding an injected mail to the bot does not flag anyone, and neither does a guest's turn or a briefing.
- The task has its own mail record, so a `!retry` copy does not count the mail twice. One mail earns at most one flag.
- The sender is not one of your own addresses.
- The mail passed the strict DMARC reading used for [answering a held mail by email](#answering-a-held-mail-by-email): an aligned pass on the topmost `Authentication-Results` header under your `authserv_id`, with no other stamp of yours disagreeing. A failed, absent or unstamped check says nothing about the address.

That last rule stops someone forging another person's address to get it held. It relies on the same thing answers by mail rely on: your mail server stamps every inbound mail and removes incoming stamps that carry its own id. **Without `authserv_id` no flag is recorded at all**, and `istota doctor` warns (`email.sender_flags`) when that leaves a user whose trust list holds a pattern with no protection from this.

**The hold.** At `email_sender_flag_hold_threshold` flags (default 3) within `email_sender_flag_window_days` (default 90) the address's mail is held. A flag older than the window stops counting and is pruned. A threshold of 0 or less turns holding off while flags are still recorded, and a window of 0 or less means flags never age. The hold reads the address and the table and not this mail's DMARC verdict, so sending unauthenticated mail does not get a flagged sender past it.

Quiet senders and over-budget mail keep their order ahead of the hold: that mail is filed with no task, so there is nothing to hold.

**Trust.** The hold outranks a pattern and does not outrank an address you named. `*` and `*@corp.com` do not exempt a sender. `partner@corp.com` in your config, or an address added with `!trust` or `yes trust`, does. A flag on a named address is still recorded and listed, but never holds; removing the name with `!untrust` makes the existing count apply at once. Your own addresses are neither flagged nor held.

**What you are asked.** The prompt says how many earlier mails were flagged, that approving runs a turn which can answer the sender and anyone on the thread, and how to clear the flags. It does not offer `yes trust`, because a one-word answer should not switch off the control it was asked about. Typing it anyway still names the sender as trusted. The bell row carries the same explanation without the header lines, since its title already has the sender and subject.

The flag wording stays out of the model's sight. An approved mail runs as a correspondent's turn, and what that turn sees of the question is a neutral "held sender" text with nothing about flags. Telling the model about earlier flags would make the next flag more likely.

You get one prompt per sender per window, counted apart from prompts about the same address before it was flagged, so the first flagged mail always prompts. Later mail is covered by the held notice and shows the same explanation in the bell, and each held task stays answerable with `!confirm <task-id>`. With `email_confirmation_prompts_per_window = 0` nothing collapses, as for any held mail. The prompt count is in memory, so a restart can cost one extra prompt. The hold is in the database and a restart cannot reset it.

**Approving and clearing.** Approving runs that one mail and leaves the flags alone, so the next mail is asked about too. The approved turn can flag again. `!flagged` lists addresses with their counts, last flag date, reasons and whether they are held now, and `!unflag <address>` deletes all of an address's flags. Mail already held stays held until you answer it. There is no web control for either, and both refuse in a shared room, since the reply names your correspondents.

**A hold nobody answers** is cancelled at `confirmation_timeout_minutes`, as every held mail is. While the sender is still held there is no timeout notice for it, because you were already told and a flood would otherwise send one notice per mail. A sender cleared in the meantime gets the ordinary notice. The message stays in the mailbox and the flags stay.

**Limits to know.** A flag lands when its task completes, so mail already queued when the threshold is crossed can still run. An honest correspondent who quotes or forwards an injection can be flagged by mistake: the model is told to judge only what the sender newly wrote, and no test can prove it does. A wrongly flagged sender is held and never dropped, so `!flagged` is the place to watch and `!unflag` is the remedy. A flagged sender who is on a thread and did not address the bot is held too, and approving that mail runs a turn on it, because no answer records a mail without one. A new address starts clean, and flags are per address, not per domain or display name.

## Sending email

Mail from the bot's mailbox and from connected IMAP accounts goes out over SMTP; mail from the [Gmail account](#gmail) goes out through the Gmail API. The `[email] bot_email` address is plus-addressed as `bot+user_id@domain` so replies route back to the correct user.

Every outgoing mail goes through one send function, whichever mailbox it leaves from. It applies the [outbound approval gate](#the-outbound-approval-gate) to mail the bot writes for a user, sends mail a user approved without asking again, and sends mail Istota writes on its own account (sign-in links, notifications, group briefings, TASKS.md notices, the operator's test mail) ungated, logging which of those sent it. A test fails if anything sends mail around it.

Email output uses a deferred file pattern: the task writes a JSON file to its temp dir, and the scheduler sends the email after task completion.

### The outbound approval gate

Mail to someone you have not authorized is not sent on the bot's judgement. It is composed, held as an editable draft, and shown to you; you approve, edit, or discard it, and approving sends exactly the bytes you read.

The decision is made on the **recipients** and nothing else. It does not read the message, does not try to judge whether the text commits you to anything, and cannot be argued past — the check runs in the send path outside the sandbox, so the model has no way to assert around it. A single unauthorized address in To, Cc or Bcc holds the whole message; there are no partial sends.

Four policies, ordered `off < outside_threads < untrusted < all`:

| Policy | A message is sent immediately when |
|---|---|
| `off` | always — no holds |
| `outside_threads` | every recipient is trusted, or holds a live grant on the thread the mail goes out on, or is the one address you named for a new mail (see [threads you are part of](#threads-you-are-part-of)) |
| `untrusted` | every recipient is trusted: one of your own addresses, a `trusted_email_senders` pattern, or an address you trusted at runtime |
| `all` | every recipient is one of your own addresses |

The operator sets two values in `[email]`:

- `outbound_approval_floor` (default `untrusted`) is the minimum. No user can choose a level below it, and a stored value below it counts as the floor. Raising the floor reaches everyone.
- `outbound_approval_default` (default empty, which means the floor) is the level a user runs until they choose their own. It may sit above the floor and never below it. A value below the floor, or not one of the four levels, fails the config load.

So an operator can start everyone on `untrusted` and still let a user choose `off`, by setting the floor to `off` and the default to `untrusted`.

#### Choosing your own policy

A user sets their own policy in Settings, Preferences, Sending mail. The list offers only the levels at or above the floor, and its first entry follows the server's default and names the level that is:

- **Don't approve outgoing mail** (`off`): mail goes to anyone without asking you first, including replies that agree to a time, a price or a commitment.
- **Approve mail to untrusted recipients, except on threads I'm part of** (`outside_threads`): mail to people on your trusted list goes out at once, and so does mail on a thread you are part of: one you started, a held mail you approved, or one where you said yes to someone new. Anything else waits for you. On such a thread Istota can agree to a time, a price or a commitment without asking you first. The card says how many days a thread stays open with no mail from Istota (`[email] thread_grant_idle_days`).
- **Approve mail to untrusted recipients** (`untrusted`): mail to people on your trusted list goes out at once. Anything else waits for your approval.
- **Approve all outgoing mail** (`all`): every mail to someone other than you waits for your approval.

When the floor is above `off`, the card says which level the server requires. A value stored before the floor was raised still shows, as an entry you cannot pick again, and counts as the floor. A field the settings plan manages shows as managed and cannot be changed here.

An admin can set the same value in the admin user editor, or with `istota user ensure --outbound-approval <policy>`, and clear it back to the default with `--outbound-approval ""`. The `[users.X] outbound_approval` key in `config.toml` seeds the value **only for a user with no profile row yet**; on any instance that has already started once the DB row wins, so editing the TOML for an existing user does nothing. That is the general rule for per-user fields.

An invalid floor fails the config load rather than falling back. There is no safe value to guess: `off` would disable a gate you asked for, and `untrusted` would override an operator who deliberately wrote `off`.

**What is authorized is only what you said so.** The allowlist is your own addresses, your configured patterns, and addresses you trusted by hand, plus, under `outside_threads`, the thread grants below, each written by something you did on that thread. It is never derived from who you have corresponded with. An earlier attempt at this gate built its allowlist from observed mail and inverted itself — one message from a stranger permanently authorized mailing them back — which is exactly the wrong direction, since the addresses the gate most needs to hold are the ones that reach you.

### Answering a held draft

From web chat, the draft appears as a card under the turn that wrote it, showing the recipients, the subject, the whole drafted body, and anything else that task did — a calendar event it created, say, so declining does not quietly leave one behind. Send, edit the wording, or discard. A draft on an email thread sits under its note in your private chat. Every draft is also in the notification bell, with Send and Discard, so a draft from a job with no conversation of its own is not reachable only from a room you never open.

From a private Talk room or your WhatsApp chat, the bot posts a notice after its answer when that task held mail: who the email is to, its subject, and a one-use link to review it. The link opens a page in the web app, signed out, with the whole draft (From, To, Cc, every Bcc address, the subject, the body and the attachment names), Send and Discard buttons, and the date and time the link stops working. An HTML draft shows its readable text, then a list of every address its HTML loads or links to, the ones fetched when the mail is opened first (an image there can tell the sender it was read), then the HTML source behind a disclosure. The list stops at 100 addresses, and the page says so when it was cut or when the HTML's styles were written in a form it cannot read; the source always holds everything. The page needs JavaScript. Opening it changes nothing, so a chat app fetching the link for a preview cannot send anything. A button works once. If the draft was edited after the page loaded, the button refuses and asks you to read it again, and an edit that lands while the page is sending stops the send. If the bot could not deliver the notice, its link is cancelled and nothing answers it in the chat; the draft waits in the bell and `!drafts`. The link lasts 24 hours (`[email] draft_link_ttl_seconds`). With several drafts from one task, the notice lists each with its own link.

When the notice is for one draft, you can also answer it in your own words, in any language: "send it", "tak, wyślij", "no, don't send it". Only your first message after the notice counts, and only while the notice is still the last thing in the chat, the draft is still waiting and its link is still live. Anything after it closes it, from the bot or from you, a `!command` included: a "yes" after a later answer or reminder is about that, not the email. A message with a file attached, or a `!command`, is never read this way. A small model reads that message and nothing else, never the draft, so nothing written in a draft or in mail someone sent you can approve it. A clear yes sends the draft and a clear no discards it, with a short reply saying which; anything else ("can you change the subject first?") is an ordinary message and the bot answers it as usual. If a question the bot asked is also waiting in the same chat, an answer approves neither and you get a list of both to pick from with `!confirm <id>` or `!drafts send <id>`. On WhatsApp, a reply that arrives late after an outage never sends or discards anything.

Web chat has no notice, since its card already sits under the answer. SMS has no notice and no link: a link to send mail does not go by text message, and `!drafts discard <id>` works there as before. Shared rooms and WhatsApp groups get no notice either. The notice needs the web UI and `[site] hostname`, since the link opens a page there; `[email] draft_links = false` turns notices and links off, and `[email] draft_reply_answers = false` keeps them and turns the plain-language answer off, for held drafts and for questions alike (see [Talk](talk.md), [WhatsApp](whatsapp.md) and [SMS](sms.md) for answering a question in your own words).

From Talk or any other surface with a composer:

```
!drafts                  # list what is waiting, with ids
!drafts send <id>        # release one
!drafts discard <id>     # bin one
```

With exactly one draft pending the id may be omitted. With several it is required, and the command lists them rather than guessing.

By email, the same commands work as the first line of a mail from your own address, under the rule for [answering a held mail by email](#answering-a-held-mail-by-email): the mail has to carry your mail server's DMARC pass under `authserv_id`, whatever `confirm_sender_match` says, or it changes nothing and you get one notice that it was ignored. The id is always required by mail, even with one draft pending, since a mailed answer can arrive long after the notice and a sent message cannot be recalled. The reply tells you what happened: sent, discarded or still waiting. If no reply arrives, nothing was sent and the draft is still waiting. Without `authserv_id`, the draft notice says where to answer instead.

One state needs a human rather than a button. If the process dies between claiming a draft and recording the send, the draft is left marked as sending, and nobody can know from the outside whether the mail went out — so the card shows it and offers no action, because one of the actions would send it twice. Check your Sent folder. There is currently no way to dismiss such a row.

**A held draft does not expire.** It is your own unfinished reply, and binning it silently after a couple of hours would lose work with no trace — so unlike the inbound confirmation gate, nothing cancels it. A draft still waiting after 24 hours raises one notification (not a hundred, and never as a briefing item) naming the recipient and subject. A fresh review link goes beside it as a separate message, never inside the notification itself, which is copied into the bell and to ntfy: to the draft's own Talk or WhatsApp chat, where it is a new notice you can answer in your own words, or, for a draft from anywhere else, to your alert route when that is exactly one private Talk room or your WhatsApp chat, as a link only. The reminder then says which chat the link is in. A draft held outside any task gets no link. Turning the policy off later does not auto-send anything already held.

Recipients and threading are not editable, only the body. An editable recipient list is a gate you can be talked through.

A held draft from the Gmail account says it will go out from "your Gmail account" in `!drafts`, the web chat card and the review page, and approving it sends it through Gmail. If Gmail has been disconnected or narrowed to read-only since it was held, approving refuses with "Gmail is no longer connected for sending" and the draft stays waiting; discard it, or reconnect Google with Gmail at read and write and approve it again. Disconnecting Google discards its waiting Gmail drafts.

The check is in the send function every outgoing mail passes through, so there is one decision and nothing to keep in step. The `send`, `reply`, `reply-all` and `forward` verbs reach it during the turn, so a hold reaches the model in-turn, worded so it can tell you the message is waiting instead of retrying with different arguments. A reply the task defers through `email output`, a hand-written deferred file and a scheduled job's mail reach it in the delivery leg, after the task. It holds for every mailbox: the bot's, a connected account and Gmail.

A task whose network access is limited (a scheduled job, an assignment wake, a TASKS.md line or a personal briefing) runs under `all`, whatever your own policy says, so its mail to anyone but you is held. That covers a reply it defers with `email output` as well as `email send`. Only a scheduled job can ask to follow your policy instead, with `send_mail = "policy"`, which takes effect once you approve the job's text (see [mail a limited job sends](scheduling.md#mail-a-limited-job-sends)). Mail from a limited task that names the bot's own address is refused rather than held, approved or not. If a task's reach cannot be read, its mail is treated as limited.

The delivery leg is what an earlier version of this gate was missing. It covered the two verbs and not `email output`, which is the one the model actually reaches for when replying to the message that created the task — so the first adversarial exchange after the gate shipped held nothing, and two messages reached an address that had been explicitly declined.

A reply held at the delivery leg raises a notification the moment it is held. That is not decoration: the assistant finished its turn believing the reply went out, and has usually already told you so, and the draft card is in a chat you may not have open, so without the notice the hold could go unseen until the 24-hour reminder. `!drafts` releases or discards it. Where your alert route is exactly one private Talk room or your WhatsApp chat, a review link goes there as a separate message too, unless the mail was held in a private Talk or WhatsApp chat, where the notice after the answer already carries one. Approving sends the reply threaded onto the original message, from the recipients and headers snapshotted at hold time.

One fidelity note. A held message stores a single body, so a briefing held on its way into an email thread is released as plain text, losing the HTML alternative with its article links. What you approve is what is sent, which is the property worth keeping; the links are the cost.

#### Threads you are part of

Under `outside_threads`, a recipient clears the gate when it is trusted, as under `untrusted`, or when it holds a live grant on the thread the mail goes out on. A grant is one address on one thread. Only three things write one, and each is something you did on that thread:

- **You asked for the mail.** In your own turn in your private room on web chat, Talk, WhatsApp or the CLI, or in mail you send from your own address to your private email room, you ask for a new mail to exactly one address that is not trusted: "Email vendor@example.com and ask if Thursday works." That mail goes out without approval, and once the task finishes the address is granted on the thread the mail starts. Your own addresses count toward the one, so "email bob@example.com, my address is me@example.org" names two people and is held. Only what you wrote counts: lines quoted with `>`, everything from an "On ... wrote:" line or a forward marker down, and header lines of a pasted mail (`From:`, `To:`, `Cc:`, `Bcc:`, `Reply-To:`, `Sender:`) are left out. Two or more such addresses in your message hold the mail, and so does a recipient you did not write, an address that appears only in an attachment's name, a forward, an incognito room, a scheduled job, a briefing, a subtask, an SMS turn, and a turn anyone else wrote. The grant needs Istota's own record that it sent that mail to that address under `outside_threads`, so a mail sent under another level grants nothing later. If the task fails after the send, nothing is granted and the first reply is held once.
- **You approved a held draft.** Releasing a draft grants its To and Cc recipients on its thread: the thread it replied on, or the one a new mail starts. Bcc recipients are not granted, since the approval shows Bcc only as a count, so you never saw the address. This happens under every policy, so threads you approved are already open if you move to `outside_threads` later.
- **You said yes to someone new.** Under `outside_threads` the question says what a yes does. For a newcomer on a thread: "Answering yes also lets Istota reply to them on this thread without asking you. 'yes trust' lets it write to them anywhere." For a first mail to your plus-address: "Answering yes starts a thread with them, and Istota can reply on it without asking you." The grant is on that thread only. `yes trust` adds the address to your trusted list as before. A yes to mail held because its sender was [flagged](#flagged-senders) grants nothing, since that question offers only yes or no to processing the mail.

Nothing else grants. Mail arriving never does, nor does a correspondent adding someone to Cc, nor anything the bot recorded about who is on the thread. So when someone on a granted thread copies in a colleague, the colleague's mail reaches the thread, but the bot's reply-all is held whole until you approve it, and approving grants the colleague.

A grant lapses after `[email] thread_grant_idle_days` (default 30) with no mail from Istota to that address on that thread. Only the bot's sends restart the clock; mail from the other person does not. A lapsed grant clears nothing: the next reply is held once, and approving it grants afresh. `0` means grants never lapse, and a negative value stops the configuration from loading. Lapse is worked out when a grant is read, so raising `thread_grant_idle_days`, or setting it to `0`, brings older grants back unless you revoked them. Lapsing affects only what the bot sends. Someone you admitted to a thread stays admitted, and their mail is answered as before; only the reply waits.

The thread room's settings list its grants under **Mail without approval**: each address, with the date of a live grant or "lapsed", and Revoke on each, a lapsed one included, since raising the idle days would bring it back. Only the thread's host sees the list and can revoke. A revoked address clears nothing until your next approval on that thread grants it again, which is why Revoke asks for no confirmation. Grants stay in place when you change your sending setting. They are read only under `outside_threads`, and the section says so under any other level.

A mail held under `outside_threads` gives the same reason as under `untrusted`: a recipient was not authorized.

**On the Gmail account** a thread is the one Gmail groups, named by Gmail's own thread id, which never appears in a mail's headers. The same three acts grant there: a new mail to the one address you named grants it on the thread Gmail starts, once the task finishes and Istota's own record of the send matches; releasing a held Gmail draft grants its To and Cc on its thread; and a reply, reply-all or forward on the Gmail account clears a recipient who holds a live grant on the original's thread. Someone who knows one of a thread's Message-IDs and its subject can get their mail filed into it by Gmail, but a grant is per address, so a reply to them is still held.

Known limits. Grants exist on the bot's own mailbox, where a thread has a room, and on the Gmail account. On a connected IMAP account a new mail to the one address you named goes out and nothing is granted, and a reply, reply-all or forward clears only trusted recipients, as under `untrusted`: IMAP has no thread id the server assigns, and a Message-ID chain is not a secret. The bot does not look up a name in your contacts ("mail Ana"): write the address. A scheduled job never writes a grant, not even for a thread it started: under `outside_threads` a job's first reply on each thread is held once, and releasing it grants the people on it. A job whose network access is limited runs under `all` unless you approved its mail, so grants do not apply to it until then.

One thing worth knowing about what an inbound approval means. Answering `yes` to an inbound confirmation prompt approves *reading* that message and admits its sender to that one thread, so their later mail on it passes the inbound gate. It writes no trust row. Under `untrusted` and `all` the reply to them is therefore held separately; under `outside_threads` the yes also grants them on that thread, as above. Answering `yes trust` authorizes both everywhere, because it adds the address to your trusted list.

### Forwarding a message

`email forward <id> --to ...` sends a message the bot read on to someone else, from any mailbox the bot can send from. The new mail's subject is `Fwd:` and the original subject, and its body is a note you or the bot wrote, then the original's From, Date, Subject and To lines and its plain-text body. A forward starts a new conversation rather than replying in the old one; on Gmail it is filed in the original's thread. The original's attachments are not copied by themselves: the bot saves the ones you want into your workspace and attaches them, so a forward held for approval can still send them later. A forward goes through the approval gate like any send.

## Mail the bot sends

When the bot sends an email on behalf of a user, the outbound message is tracked in the `sent_emails` table (Message-ID, recipients, user, and the room the send came from). A send to anyone besides the user creates the thread's [room](#email-thread-rooms), and every reply to it is a turn in that room, answered there by mail. The room you asked from is your private conversation and gets no copy of the replies.

### Finding a reply to something the bot sent

Every read verb takes `--scope {mine,shared,all}`, defaulting to `all`. `mine` means mail addressed to your `bot+<you>@…` plus-address, mail from your own address, **or** a reply to a thread you started.

That third arm matters when a correspondent answers the bot's plain address rather than your personal one. Such a reply is delivered and answered normally, but `list --scope mine` did not show it — so the one query you run when you suspect something went missing was the query that hid it.

`list` narrows the fetch server-side, so its thread arm reaches back over your last twenty-five or so sent messages. `search` filters the whole window client-side and has always found these; use it when hunting a reply to something older than that.

## Email thread rooms

A thread with two or more people besides the bot becomes a [shared room](../reference/shared-rooms.md) for its host: the Istota user whose thread it is. So does any mail the bot sends for a user to someone other than that user, and a stranger's mail to a user's plus address once it is admitted. The room is the mail thread itself: every message in it is a mail that came in or one the bot sent, and what the bot has to say to the host goes to the host's private chat as a [note](#the-note-in-your-private-chat). Mail between you and the bot alone is your [private email room](#your-private-email-room) instead.

- **When.** A mail the bot sends for you (with `email send` or `email reply`, a draft you release, or the answer to a mail) creates the thread's room as it goes out, whenever anyone besides you is on To or Cc, with the sent mail as the room's first message. Bcc is never recorded. Mail only to your own addresses creates no thread room. A mail received creates a room when the thread is the host's (their address is on it, it replies to a mail the bot sent for them before rooms were created at the send, or it came to their plus address) and the sender got past the [confirmation gate](#email-confirmation-gate). A reply to a mail the bot sent, or a stranger's first mail to `bot+<you>@`, is a room with one correspondent on it. A held mail is not added to any room until you approve it; approving it adds it, creating the room if this is the stranger's first mail. Declining it creates nothing.
- **Who.** Everyone on From, To and Cc over the thread is a participant, and nobody leaves by being dropped from Cc. The thread is the host's correspondence, so the host is its only member. Another Istota user on the thread takes part as a correspondent like anyone else, and the web refuses to add them as a member. Rooms that had extra members before this was the rule lose them on upgrade; those people keep everything that reached their own inbox.
- **When the bot replies.** Istota decides from the message's own headers, before any task exists. On the host's own mail: with the bot in To, the bot replies; in Cc it listens, unless the new part of the message names it. On anyone else's mail, being in To says nothing (every reply-all on a thread the bot started has it there), so the bot replies when the new part names it, or when the host is on neither To nor Cc, since then nobody else will tell them. A correspondent's reply-all that the host is on and that does not name the bot is recorded in the room and nothing else happens. Naming the bot means `@<name>` anywhere, or the name as the first word of any line ("Hi all,\n\nZorg, when did we last meet them?"). "Ask Zorg about it" is about the bot, not to it, and does not count. Quoted history is not read, so a reply quoting an earlier question does not ask it again: text below an `On … wrote:` line (and its German and French forms), `>`-quoted lines, a forwarded or original-message block, and Outlook's quoted `From:`/`Sent:` header. A client that quotes in some other form is read as new text. The thread stays on this rule even when the deployment uses the classifier. A host who is only Bcc'd, or who gets the mail through a list or a forwarding alias not among their addresses, counts as not on the message.
- **A note for the host.** When the host was not on a message, they get one note about it in their private chat, whatever the bot did. When they were on it, they get one only when something needs them. See [the note in your private chat](#the-note-in-your-private-chat).
- **How it replies.** A reply goes to everyone on the latest message (its sender in To, its other recipients in Cc, without the bot's own addresses), threaded to the message that asked, through the [outbound approval gate](#the-outbound-approval-gate), which checks every recipient. A held reply is a draft, approved from the note in the host's private chat. `room post` and guest proposals do not reach an email thread: a post there is refused, and the text goes out with `email reply-all` instead.
- **The host's own question.** When the host asks the bot something on the thread, in front of everyone on it, the answer is sent without an outbound hold. Asking there is the host's consent for the answer to reach those people. This applies only when the host's mail passed DMARC as stamped by your own MTA, which needs [`authserv_id`](#confirm_sender_match) set (a `From:` naming the host is not enough, and without `authserv_id` the verdict could be one the sender wrote); only when the mail asks rather than mentions (the bot in To, `@<name>`, or the name followed by a comma or colon, not "Zorg booked the table"); only to the task that mail created; and only while the reply goes to exactly the people that mail went to. A forged or unauthenticated mail, a scheduled job, a subtask, or a thread that gained a recipient since the question are all gated as before. The bot runs at the host's full reach on that turn, and whatever it puts in the answer reaches everyone on the thread.
- **Correspondents run as the host, on a short list.** There is no guest mode on an email thread. The host's own mail runs at their full reach with their memory loaded. Anyone else's admitted mail runs as the host with `USER.md` and overlays loaded (unless [you leave them out](#your-profile-on-correspondents-turns)) and little else: see [what someone else's mail can reach](#what-someone-elses-mail-can-reach). The mail reaches the model marked as untrusted input. The [confirmation gate](#email-confirmation-gate) decides whose mail is processed at all, and the [outbound approval gate](#the-outbound-approval-gate) holds the reply as a draft unless every recipient is trusted. The room's guest reply setting does not apply to an email thread and is not shown in its settings. See [what trusting a sender means](#what-trusting-a-sender-means) for what this makes of a trusted sender.
- **Private replies.** An email thread has no private chat of its own. What the bot has for you alone goes to your private chat on web, Talk or WhatsApp (or the notification bell when you have none). It is never mailed, either as a reply on the thread or to your own address.
- **No reply limit.** On other shared rooms the bot stops answering guests after three of its own replies with no member speaking. An email thread has no such limit. A mail loop is bounded by the [volume limits](#volume-limits), which count every message from a sender.
- **Newcomers.** Anyone newly copied on the thread narrows what the bot draws on to the conversation since they joined.
- **Switching it off.** Anyone on the thread can reply with `!<name> off` as the first line. See [switching the bot off](../how-to/chat/switch-istota-off-in-a-room.md).
- **No announcement.** The bot does not introduce itself on an email thread: mail from the bot's address is from the bot. If you want every mail it sends into a thread to say so, set `thread_disclosure_footer = true` under `[email]`. Each plain-text mail then ends with a line like "Written by Zorg, an AI assistant, for Carol. To stop it replying on this thread, reply with `!zorg off` as the first line." Off by default.

### What the thread room shows

The thread room is a view of the mail, read-only in web chat.

- **Every row is a mail card.** A mail that came in shows who sent it, To and Cc (your own addresses read "you", the bot's address its name, and a list longer than three folds behind "+N more"), the subject, the date and its attachments, with the new text first and the quoted history and signature behind "Show quoted text". An icon after the sender's address, named when you hover it, says whether the sender is on your trusted list, passed the sender check, failed it, or was not checked. A mail the bot sent shows as the card alone, with its body inside and its state: sent, held for your approval, not sent or discarded. A held mail links to its note in your private chat and has no approve or edit buttons in the thread. Mail recorded before this card existed shows only its sender, subject and date.
- **The card's menu** copies the sender's address (on a sent mail, the first recipient's), shows the stored headers (Message-ID, In-Reply-To, date, the sender check and whether the sender is trusted), and opens "Discuss in private chat". Nothing on the card is read from the raw headers when you open it: everything is stored when the mail arrives. Bcc is never stored.
- **What the bot sent, not what it told you.** The bot's message in the thread is the body it mailed with `email output`. A turn that mailed nothing adds no message to the thread. The bot's own remark to you goes in the note.
- **No composer.** A message typed in the thread used to become an ordinary web chat turn that mailed nothing, so web chat refuses a send, a `!command` or a reply there with "This is an email thread. Ask from your private chat and the bot will draft the reply." Acting on its draft and retrying a failed turn still work, since neither is a new message. A question the bot parks on the thread is not shown in the thread room and cannot be answered there: it is the note in your private chat, and you answer it there, from the bell, or with `!confirm`.
- **Out of the room list.** Thread rooms sit in a collapsed "Email threads" group below your other rooms, and their messages count toward neither the Unread total nor the All, Unread and Starred views. The note's `re:` chip, a link and the group still open one. "Show in room list", in the room's settings or its menu, puts one thread back in your main list; the choice is yours alone.

### The note in your private chat

For every mail on a thread that you were not on, the bot writes one note in your private chat (your default web room, or your Talk or WhatsApp chat; see [private replies](../reference/shared-rooms.md#private-replies)). When you were on the mail, it writes one only when a reply is held for your approval, a question waits for you, a send failed, or the bot answered you alone without mailing anyone. A reply-all that went out is already in your inbox, so it gets no note.

The note reads, in order: who wrote on which thread (and "without you on the message" when you were not on it), the new part of their mail quoted (up to 500 characters, never the quoted history), one line saying what happened ("Replied.", "Reply waiting for your approval.", "Question for you.", "The reply could not be sent." or "No reply sent."), and then the bot's own remark, if it made one. Everything above the remark is built by Istota from the stored mail, never written by the model.

That is the note as Talk, WhatsApp and the bell show it, as text. Web chat shows the same note as cards: the header line, the mail that came in as a one-line card that expands, the mail the bot sent as another, or a held reply's draft card with Send, Edit and Discard, and then the bot's remark as an ordinary bot message. The outcome line appears only when no card says it. The cards follow the mail's current state, so a draft you send from the note shows as sent there and in the thread. A question the bot parks on a thread is itself the note, with the question as the remark and the confirmation card under it. A note written before this change keeps its text form. A web-only private chat gets one push per note, to ntfy or email and never to a Talk room. With no private chat at all, the note is a notification in the bell. A retried task writes no second note and sends no second push.

To talk about a thread, reply to its note. When there is no note (you were on the mail and the reply went out), "Discuss in private chat" on a mail card opens your private chat with a `re:` chip naming the thread: your next message there is about that thread, and the bot sees its recent mail. Clear the chip, send, or leave the room to drop it.

## Your private email room

Mail between you and the bot alone, with nobody else on From, To or Cc, is a turn in your private email room. It is the email counterpart of your SMS thread or private WhatsApp chat: one room per user, created by your first such mail, with you as its only member.

- **What lands there.** Each mail you send the bot from one of your own addresses, at its plain address or your plus address, and the bot's answer, which goes back as a reply to that mail and to you alone. Mail the bot sends only to your own addresses (a briefing, a reminder, an `email send` to yourself) is added too once the room exists. Nothing creates the room except your own mail.
- **Read-only in web.** The room shows in your web sidebar with an envelope, and each message in it is a mail card, as in a [thread room](#what-the-thread-room-shows). You cannot write into it from web, since a message sent there would not go by mail: reply by email to continue it. Members cannot be added, and it is never used as your default web room.
- **Scheduling into it.** A task in this room is told to use `target = "email"` to deliver into it from a scheduled job. That mails you and records the mail here.
- **Not a thread.** No one else's mail lands in it, even one that quotes or replies to a message in it: a Message-ID is not a secret. Mail with anyone else on it is a [thread room](#email-thread-rooms).
- **Held mail.** With [`confirm_sender_match`](#confirm_sender_match) set to `verify` or `gate`, a mail claiming your address that does not pass is held. Approving it adds it to the room and runs it.
- **Questions.** A question waiting in the room is answered with Confirm and Cancel on its card in web chat or from the notification bell, as in a private web room. For a relay question, a room post or another request that needs your approval, the bell shows the full text you approve. Any other question can also be [answered by email](#answering-a-held-mail-by-email) when your mail authenticates.

Mail you sent yourself before this existed is not copied into the room.

## Your own mail accounts

Besides the bot's mailbox, each user can connect mail accounts of their own, such as a work or personal mailbox, under Settings > Connections. A connected account is an IMAP login, an optional SMTP login for sending, and a permission:

- **Read.** The bot can list, search and read the account's mail. The folder is opened read-only (IMAP `EXAMINE`), so the server itself refuses any change.
- **Read and send.** The bot can also send, reply and mark messages from the account. A send goes out from the account's own address through its own SMTP server, through the same [outbound approval gate](#the-outbound-approval-gate) as the bot's mailbox, so a held send waits as a draft that names the account it will go out from. If you give the account a sent folder, a copy of each sent message is saved there; leave it empty for a provider that saves sent mail itself.

Use "Test" on an account to check that it signs in. The test runs in the daemon, and the page shows each step's result.

The bot reaches an account with the email skill's `--account <slug>` (`email accounts` lists them). There is no default account: a request that does not say which mailbox reads the bot's, and if this instance has no bot mailbox the bot asks which account you mean. Scheduled prompt jobs can read an account too, and a personal briefing's "My email" source can read any of your accounts. A `command:` job can too, through `istota-skill`. A `skill:` job cannot, since it runs the CLI with no proxy and so is not given the password.

What stays the same and what does not:

- **Nothing polls an account.** Mail arriving there does not start a task by itself, and a reply to something the bot sent from your account lands in your mailbox, not in a [thread room](#email-thread-rooms). Sends from an account create no thread room. The one way mail there leads to a turn is a scheduled job you wrote that [watches the account](#watching-a-connected-account).
- **Your accounts are yours.** No setting lets another user's task read them, and they are not offered when a correspondent's mail runs on an email thread: the bot can read your accounts only on a turn you wrote. In a room other people can read, the bot asks before quoting mail from your account there.
- **No delete.** The bot cannot delete mail in a connected IMAP account. On [Gmail](#gmail) it can move a message to Trash, after you confirm.
- **Passwords.** They are stored encrypted with the other secrets, and given to the email skill for one call at a time. They never appear in the model's environment, in logs or in an error message.
- **Microsoft 365 and Gmail.** Exchange Online no longer allows password sign-in over IMAP, so a Microsoft 365 mailbox cannot be connected this way. Gmail needs no password here: the Google connection is already an account, below.
- **Snapshots.** `istota snapshot` and `istota apply` do not carry mail accounts, because a plan file would then hold mail passwords. After restoring from a snapshot, connect the accounts again. A database restore (`istota migrate restore-workspace`) carries them with everything else.

Operators can manage accounts from the command line with `istota mail-account {list,ensure,set-password,clear-password,remove,test}`. Passwords are read from stdin only:

```bash
printf '%s' "$PASSWORD" | istota mail-account set-password alice work --imap
```

The operator settings are in `[mail_accounts]`:

```toml
[mail_accounts]
enabled = true          # false: accounts are kept but unreachable, and the card is hidden
allow_send = true       # false: every account behaves as read-only
max_per_user = 10

[private_hosts]
"mail.example.internal" = ["mail_accounts"]  # a server an account may reach on a private address
```

An account's servers are reached from the daemon, and an address that is not public (a LAN address, loopback, the stack's own network) is refused unless [`[private_hosts]`](../reference/configuration/core.md#private_hosts) grants the hostname to `mail_accounts`. If the host is already in the table for another consumer, add `"mail_accounts"` to its existing list: a second line for the same host is a TOML error. The address is checked when the connection is made and the connection goes to the address that was checked. Certificates are verified as for the bot's mailbox (see below), with no way to turn that off. On a multi-user install with no working sandbox, the web UI refuses to store account passwords, as it refuses vault credentials, and `istota doctor` warns.

### Gmail

A user who [connected Google](google-workspace.md) with Gmail has a Gmail account in the email skill, slug `gmail`, with no second step. Its permission follows what they granted: Gmail read-only is `read`, read and write is `read_send`. `email accounts` lists it, or shows it unavailable when Google asks the user to connect again. Nothing is stored for it beyond the Google connection itself, so disconnecting Google removes it.

- **Reading.** The bot lists, reads, searches and downloads attachments as on any account. Folders are Gmail labels, `search` takes Gmail's own query syntax (`from:alice@example.com newer_than:7d`), and a thread is the thread as Gmail groups it.
- **Sending.** Send, reply, reply-all and forward go out from the user's Gmail address through the Gmail API, through the same [outbound approval gate](#the-outbound-approval-gate). Gmail keeps the sent copy itself. A reply-all leaves out the Gmail address and the bot's own addresses, as it does from any connected account. A held draft is an ordinary draft, approved from `!drafts`, a reply to its notice, the review link, the bell or web chat, and sent through Gmail when approved. Under the `off` policy Gmail sends go out unheld, as other mail does.
- **Changes.** With read and write, the bot can mark messages and move one to Trash, after you confirm. It cannot delete permanently.
- **Not available.** Sender digests (`from-senders`, `newsletters`) do not work on Gmail; the bot uses a Gmail search instead.
- **Scheduled jobs.** A job whose network access is limited needs the `skill:google_workspace` approval on its Network access card before it can reach Gmail this way too, `email watch` included, since that is the approval the same mailbox needs through Google Workspace.
- **Operator settings.** `[mail_accounts]` does not apply to Gmail. Google's scope ceiling does: sending needs `gmail.modify` in `[google_workspace] scopes`, and the default holds `gmail.readonly` only.

Sending Gmail through the Google Workspace skill is refused; it used to bypass the approval gate. An existing connected account a user had named `gmail` was renamed to `gmail-imap` on upgrade, keeping its passwords and drafts.

### Watching a connected account

Mail in an account you connected is addressed to you, not to Istota, so it never starts a turn by itself. A scheduled job you write can answer it: its [precheck](scheduling.md#prechecks) runs `email watch` on the account, and the prompt runs only when there is new mail.

```toml
[[jobs]]
name = "flat-enquiries"
cron = "*/5 * * * *"
precheck = "istota-skill email watch --account gmail --to 'enquiries+*@example.com'"
send_mail = "policy"
prompt = "Answer enquiries about the flat: price, viewing times, availability. Don't agree to anything else."
```

`email watch --account <slug>` takes `--folder` (a label on Gmail, `INBOX` by default), `--from` and `--to` (address patterns such as `*@example.com`; repeat a flag for any of several, and `--to` also matches Cc) and `--subject` (text the subject contains, any case). With no filter, any new message counts. Each run reports the next new message that matches, with its plain-text body cut at `email_max_body_chars` and marked as untrusted, and the job's prompt gets that as its input. Mail you sent (Gmail's `SENT` label), mail from your own addresses or the account's, and mail from Istota's address are never reported.

- **Where it starts.** The first run reports nothing and marks the mailbox's current end, so a job does not answer the backlog it was pointed at. A job you switch back on, or one that was suspended after repeated failures and comes back on, starts from now the same way, and a deleted job's place is forgotten.
- **One message per run.** When more is waiting, the job comes due again at once and drains the rest one per tick.
- **Nothing is skipped.** The job's place moves past a message only when the prompt that answered it succeeds. A prompt that fails sees the same message on the next run.
- **Mail that cannot be read.** On an IMAP account, a message the mail library cannot parse is still reported, whatever the filters say, with whatever headers could be read and the body `[This message could not be read]`. The job learns it arrived and its place moves past it as for any message, rather than skipping it or stopping there.
- **Resets.** When Gmail no longer has the history the job's place points into, or an IMAP folder's UIDVALIDITY changes, the place is set to now and that run reports nothing. Mail that arrived in between is not answered, and the daemon log says the place was reset.
- **Only as a precheck.** Run any other way, `email watch` is refused (`watch_needs_job`), so a chat turn cannot move a job's place. It refuses the bot mailbox (`watch_not_for_bot`), which has its own poller, and an IMAP server that will not say where a folder's mail ends (`watch_position_unknown`).
- **Permission.** Read is enough. On Gmail, a job whose network access is limited needs its `skill:google_workspace` approval to watch, as it does to read.

#### What a job answering the mail can reach

By default such a job runs as a correspondent: it is your own job, but it reaches what [someone else's mail](#what-someone-elses-mail-can-reach) reaches in the bot mailbox, and less. `mail_posture` in CRON.md decides, and [scheduling](scheduling.md#answering-mail-in-a-connected-account) says when the default applies.

- **What loads.** Your `USER.md` and overlays follow [your profile on correspondents' turns](#your-profile-on-correspondents-turns). No memory, no files, no notes in the job's room, no recall and no group notebooks. The skills are the ones someone else's mail gets, plus whatever an admin added for you, and never Google Workspace; web search and fetch only if an admin allowed `web`. The job's own network limit applies on top.
- **The email skill reaches one message.** `read` and `attachments` on the message the precheck found, `thread` on it when it is Gmail, and `reply` and `reply-all` to it. `accounts` lists. Everything else is refused before anything is fetched (`posture_refused`): another message, another account or folder, `list`, `search`, `send`, `forward`, `mark`, `delete`, `folders`, `from-senders`, `newsletters`, `watch`, and `thread` on an IMAP account, whose threads follow headers the sender wrote. `--account` defaults to the message's own. The skill proxy holds the same account binding if the skill is bypassed.
- **What `thread` shows.** The message being answered, the messages this job sent on the thread, and the sender's messages that Gmail received after the job's first reply there, never ones you sent. Before the job has replied, it shows only the message being answered. Gmail files a stranger's mail into an existing thread when it names one of the thread's Message-IDs, so the whole thread could put your earlier mail on it, to anyone, in front of a turn answering the stranger. A sender's `From` address is theirs to write, so a message under someone else's address cannot show that person's earlier mail on the thread either: nothing from before the job's first reply is shown, and the times are Gmail's own, not the `Date` the sender wrote.
- **The Gmail token.** The job's Gmail token is asked of Google for Gmail alone, never Drive or the rest of your connection, and is not stored. If Google will not issue it, the job cannot reach Gmail (`gmail_narrowing_refused`); reconnecting Google is the fix.
- **Writes it queues** for after the task are dropped, except alerts to you and, when `calendar` is allowed, Istota calendar events.
- **Nothing it writes becomes memory.** Its answer is not indexed for recall, and neither the nightly memory pass nor the room's reads it, so a stranger's mail cannot steer what Istota remembers about you.
- **No message, no run.** A job meant to answer as a correspondent whose task does not carry the message its precheck found fails before the model starts (`posture_without_trigger`) instead of running with your full context.

The reply goes through the [outbound approval gate](#the-outbound-approval-gate). A limited job's mail is held until you approve `send_mail = "policy"` for its text. After that, under "Approve mail to untrusted recipients" a reply to an enquirer waits for you; under "Don't approve outgoing mail" it goes out; under `outside_threads` the first reply on each thread waits, and approving it grants the enquirer on that Gmail thread, so their follow-ups are answered without asking.

One gap is known. After the job has replied on a thread, a message there under the same `From` address as the one being answered is shown, and that address is the sender's to write. Someone who knows a thread's Message-ID and the address of whoever the job is talking to there can put a message in front of the job's next turn as that person, though they see nothing that was on the thread before the job's first reply.

## Configuration

```toml
[email]
enabled = true
imap_host = "imap.example.com"
imap_port = 993
imap_user = "istota@example.com"
imap_password = "app-password-here"
smtp_host = "smtp.example.com"
smtp_port = 587
# smtp_user = ""      # defaults to imap_user
# smtp_password = ""  # defaults to imap_password
poll_folder = "INBOX"
bot_email = "istota@example.com"
outbound_approval_floor = "untrusted"  # off | outside_threads | untrusted | all
# outbound_approval_default = ""       # what an unset user runs; "" is the floor
# thread_grant_idle_days = 30          # outside_threads: days a thread grant lasts unused; 0 never lapses
```

SMTP credentials fall back to IMAP credentials if not set.

Port 993 (IMAP) and 465 (SMTP) use implicit TLS; any other port upgrades with STARTTLS. `imap_security` and `smtp_security` (`"tls"` or `"starttls"`) override that for a server on an unusual port. Every connection verifies the server's certificate and hostname against the system trust store, and there is no setting that turns verification off. A server whose certificate does not verify (self-signed, a private CA, or a name that does not match `imap_host` / `smtp_host`) is refused, and polling logs a certificate verification error on every tick. To trust a private CA, point `SSL_CERT_FILE` at it in the environment of every process that talks to the mail server: the daemon, and the web service, which sends sign-in and verification mail. `SSL_CERT_FILE` replaces the default bundle rather than adding to it, so set `SSL_CERT_DIR` to the system certificate directory as well. The shipped compose file does not pass either variable to the web service yet. `istota doctor` checks that the connection code verifies (`mail.connect_verified`).

Polling interval is controlled by `email_poll_interval` in `[scheduler]` (default 60s), and `email_poll_batch_size` (default 50) caps how many messages one poll walks. The cap is a batch boundary, not a window: each poll takes the oldest unprocessed mail and leaves the rest for the next tick, so a burst larger than one batch drains in arrival order instead of burying the messages underneath it. A poll that fills its batch logs that a backlog remains. Mail is deleted from the IMAP folder after `email_retention_days` (default 7) via a server-side date search, so the sweep keeps working on a busy mailbox. It deletes everything in the folder past the cutoff, not only mail Istota processed, and the deletion is permanent — set the window deliberately, and note that the first run after upgrading from a version whose sweep silently did nothing will clear the accumulated backlog (the candidate count is logged before anything is removed). A backlog is drained a couple of thousand messages per cleanup tick rather than in one pass, so a large one clears over several minutes; each tick logs how many are left. The record of which messages have already been processed is pruned separately after `processed_email_retention_days` (default 90) — always at least as long as the mail itself, so a message still in the folder can't lose its record and be ingested a second time.

That record is keyed on `(uidvalidity, email_id)`, not on the id alone. IMAP UIDs restart when a mailbox is recreated, so a move to a new mail server, or a rebuilt mailbox, used to make every new message look like one already handled — silently skipped, with no error and no log line.

### Volume limits

`bot+{user_id}@domain` is public by construction — it is the `From:` on every mail the bot sends on a user's behalf, which is the whole point, since replies have to route back. So everyone the user has ever corresponded with through the bot holds a working address that turns one message into a task on that user's account. Four limits bound what that can cost, all in `[scheduler]`:

- **A per-user budget** — `email_rate_limit_messages` (default 60) inbound email tasks per `email_rate_limit_window_seconds` (default one hour), counted over a sliding window of recent tasks.
- **A per-sender budget under it** — `email_sender_rate_limit_messages` (default 20), so one loud correspondent throttles alone instead of consuming the whole allowance. A mailing list the user subscribed the address to and forgot about hits this without anyone meaning harm, which is the ordinary case it exists for. It bounds an *unintentional* flood: the sender is the unauthenticated `From:`, so somebody deliberately rotating addresses falls through to the per-user cap, where their correspondents' mail is filed too and reachable only with `email from-senders`.
- **A body cap** — `email_max_body_chars` (default 32000). The body goes into the prompt whole, so one very long message is its own amplification with no flood required. Past the cap it is truncated with a marker saying so; the full message stays in the mailbox.
- **Attachment caps** — `email_max_attachments` per message (20; a byte cap does not stop thousands of empty parts), `email_max_attachment_bytes` per message (25 MiB) and `email_max_attachment_bytes_per_poll` across a whole poll (100 MiB). Zero or below turns a cap off. The task names at most 20 attachments that were left in the mailbox and counts the rest. These bound what is written to disk and pushed to Nextcloud, not the IMAP transfer: the mail client fetches and decodes a whole message before any attachment can be inspected. Whole attachments only, since a half-file nothing knows is half is worse than an absent one — and the prompt names anything skipped, so the bot never answers "see the attached invoice" as though there were no invoice.

**Over-budget mail is filed, not dropped.** It gets a `throttled` record, stays in the mailbox, and creates no task — the same treatment a user's configured quiet senders get, applied automatically. Ask the bot to read it later with `email from-senders` and it is all still there, until `email_retention_days` (default 7) sweeps the folder like any other mail. A limit that discarded would be silent mail loss with a config knob on it, which is the failure this whole area exists to avoid.

The user is told **once per window**, not once per message: one alert naming how many were filed and which senders sent them. The untrusted-sender confirmation prompts collapse the same way, since they are the other route from a mail flood to a notification flood — past `email_confirmation_prompts_per_window` held messages from one sender (default 3), the individual prompts stop and a single notice covers the rest. Every held message is still held and still individually answerable with `!confirm <task-id>`; only the interruption is collapsed. The two notices are deduplicated separately, so being told about throttled mail never costs you the notice about held mail — held mail is on a two-hour clock and is cancelled if nobody answers, while filed mail just sits in the mailbox.

Separately, inbound mail runs on the **background** worker queue (`email_task_queue`, default `background`). Email is the only surface an unauthenticated stranger can create work on, and the one whose turnaround nobody is watching — a poll interval of 60s already sets that expectation — so it should not compete for the worker slots a live Talk or web-chat turn needs. Scheduled work is unaffected: briefings and cron jobs run at a higher priority than inbound mail, so a burst queues behind them rather than in front. Two consequences to know before changing it. Mail is slower under load, which is the trade. And because the per-room "one turn at a time" rule applies to the interactive queue only, a mail turn and a live chat turn in the same room can now run at the same time; the same rule is what used to let one unanswered confirmation freeze a thread for two hours, which no longer happens. Set it to `foreground` to restore both behaviours.

Where the server advertises the `UIDPLUS` capability (most do, including Dovecot and Gmail), both the retention sweep and the `delete` verb remove exactly the messages they picked. Without it, IMAP offers no way to remove one message without a folder-wide expunge, which also permanently removes anything *another* mail client has flagged for deletion and not yet expunged. Istota logs one warning naming the server when it has to fall back that way — worth reading if the same mailbox is open in another client. If the server refuses the scoped removal, Istota unmarks the messages rather than leaving them flagged-but-present, so a refusal changes nothing.

### Per-user email settings

```toml
# [users.alice] block in config.toml — DB row populated by `istota user ensure` wins
email_addresses = ["alice@example.com"]
trusted_email_senders = ["*@company.com", "boss@other.com"]
alerts_channel = "room789"  # Talk room for confirmations/alerts
outbound_approval = "all"   # at or above the operator floor; "" follows the install default
```

As above, `outbound_approval` here is read only when the user has no profile row yet. For an existing user it is set in Settings, Preferences, Sending mail, or by an admin with `istota user ensure --outbound-approval`.
