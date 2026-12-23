---
sidebar_label: Set up the bot's mailbox
---

# How to set up the bot's mailbox

This guide shows you how to give the bot a mailbox of its own, so that people can write to it and it can answer. It is for the operator: you need to be an admin in the web app and to have a shell on the machine. On a Mac, run the same commands without `sudo`.

To let the bot read a mailbox that belongs to you, see [how to connect your own mail account](connect-your-own-mail-account.md).

## Before you start

**Use a new, empty mailbox that is for the bot alone.** Do not use your own:

- Istota deletes mail that is older than seven days from the folder it reads, for good, whether it handled that mail or not. `email_retention_days` under `[scheduler]` sets the days, and `0` keeps everything.
- It reads up to 50 of the newest mails that are in the folder at the start, as if they had just come in.

The mailbox needs:

- **IMAP and SMTP with a password.** Microsoft 365 and Outlook.com do not work: they no longer accept a password. For Gmail, make an app password, which Google offers once 2-step verification is on. The servers are `imap.gmail.com` and `smtp.gmail.com`.
- **A certificate that verifies**, for the names you enter. Istota does not connect without encryption, and nothing turns the check off.
- **Plus addresses.** Each user gets an address made from the bot's: `istota+alice@example.com` for the user `alice`. The mail server has to deliver those to the bot's mailbox. Send a mail to such an address from another account now, and look whether it arrives. For the addresses the bot uses when it signs up somewhere, `istota+alice+shop@example.com` has to arrive too.
- **DMARC checks on incoming mail**, if you can choose. Without them, anyone who writes your address in the From line can pass for you.

## Enter the mailbox

During the first setup, give the same answers to setup's questions about email. It also asks for the mail server's authserv-id. **Enter it only after [the check below](#check-whose-mail-counts-as-yours)**, since setup then has Istota rely on that server's verdict. If you leave it blank, setup sets `confirm_sender_match` to `gate`: each mail that claims to be from one of your addresses waits until you approve it. If you run setup again on an install that already reads mail, it leaves the setting as it is and says what it is. Then go on with [the next section](#check-that-it-signs-in).

1. In Admin > Configuration, find the `[email]` section. Set these:

   | Setting | Value |
   |---|---|
   | `enabled` | On |
   | `imap_host`, `imap_user` | The server for incoming mail, and the user name |
   | `imap_password` | The password |
   | `smtp_host` | The server for outgoing mail |
   | `bot_email` | The bot's address, without a plus part |
   | `confirm_sender_match` | `gate`, for now |

   If you leave out the last one while you turn email on, `gate` is added, and the review says so. **On an install that already reads mail, set it yourself.** Without it, anyone who gets a mail through with your address in the From line can command the bot as you. With `gate`, each mail from one of your addresses waits until you approve it. [Below](#check-whose-mail-counts-as-yours) you replace it with a check that lets your own mail through.

2. If outgoing mail has another user name or password, set `smtp_user` and `smtp_password` too.
3. If a server does not use port 993 for IMAP or 587 for SMTP, set the port. On 993 and 465 the connection is encrypted from the start. On any other port it starts in the clear and is then upgraded (STARTTLS). If your server does it differently, set `imap_security` or `smtp_security` to `tls` or `starttls`.
4. [Review and submit](../operate/change-configuration-from-the-web.md#make-a-change). Istota restarts, which interrupts running tasks.

If the page is read-only, make the change [in the file](../operate/manage-the-stack.md#change-a-setting).

## Check that it signs in

1. List the mailbox:

   ```bash
   sudo istota email list
   ```

   It prints the mails in the folder, or "No emails found". Both mean that receiving works.

2. Send a mail to yourself. This one goes out at once, without approval:

   ```bash
   sudo istota email test --to you@example.com --subject "Test" --body "Hello"
   ```

   "Email sent to" means that the mail server took it. Look whether it arrives, and not as spam.

An error from either says what went wrong:

| Error | What to do |
|---|---|
| The sign-in is refused | Check the user name and password. Many providers want an app password here |
| `CERTIFICATE_VERIFY_FAILED` | If the certificate is for another name, enter that name. If it has expired, renew it on the mail server. If a private authority made it, put that authority's certificate and the system's (`/etc/ssl/certs/ca-certificates.crt`) in one file, such as `/srv/app/istota/config/ca-bundle.pem`, readable by everyone. Then run `sudo istota-stack host-env SSL_CERT_FILE=/data/config/ca-bundle.pem` and `sudo istota-stack up` |
| "Connection refused", or a timeout | Check the server's name and port, and that the machine may connect to it |
| "Name or service not known" | The server's name is misspelt |
| `WRONG_VERSION_NUMBER` | The port and the kind of encryption do not go together. See step 3 above |

## Check whose mail counts as yours

A mail from one of your own addresses runs with everything you have: your files, your accounts, your memory. So Istota has to know that it is yours.

With `gate`, you are asked about each mail that names one of your addresses. To have your own mail go through, let Istota read the mail server's own verdict:

1. Open the raw source of a mail that the bot's mailbox received: "Show original" in Gmail, "View source" in many other apps.
2. Find the topmost `Authentication-Results` line. The word before the first semicolon is the server's authserv-id. For Gmail and Google Workspace it is `mx.google.com`.

   ```text
   Authentication-Results: mx.example.com; dkim=pass ...; dmarc=pass ...
   ```

3. Check that it is your mail server's name, and that the line has a `dmarc=` verdict. **Without one, stop here and stay with `gate`.** Such a server probably does not refuse forged mail.
4. Make sure that the server removes such lines when they arrive under its own name, and that all mail in the folder comes through it. If you cannot tell for a server of your own, ask whoever runs it. If it does not, leave `authserv_id` empty and stay with `gate`: a sender could write the line themselves.
5. In Admin > Configuration, set `authserv_id` to that word and `confirm_sender_match` to `verify` under `[email]`. Submit both together: with `verify` and no `authserv_id`, Istota does not start.

From now on, mail in your name that did not pass is held, and you are asked. Two more things work with it: you can answer the bot's questions by mail, and senders who keep trying to mislead the bot can be held.

**Keep your own addresses out of the trusted senders**, and patterns that cover them, such as `*@example.com` when you write from there. Mail from a trusted address is not held, whether it passed or not.

With `gate`, every mail you send to the bot waits for your approval. The question goes where your alerts go. If that reaches you nowhere, or only by mail, it comes to the first address in your account and says where to sign in. Answer it there under the bell, with Confirm or Discard. A mail cannot answer it while `authserv_id` is empty. A held mail that nobody answers is dropped after two hours, though it stays in the mailbox.

The third value, `off`, is also what applies when the setting is missing, as on an install that was set up before `gate` was added by itself. Istota then believes the From line. **That is safe only if your mail server refuses forged mail.** Before you use it, check all of these, and again whenever the mail setup changes:

- The domain of every address in every account publishes a DMARC policy of `reject` or `quarantine`.
- The bot's mail server enforces it.
- No rule there lets your address through unchecked, such as "always trust mail from".
- No mail gets into the folder past the check, by an internal relay for example. With `quarantine`, forged mail lands in the junk folder, so Istota must not read that one.

## Give each user their addresses

Istota knows a user by the addresses in their account.

1. In Admin > Users, choose Edit settings for the user.
2. Under Email, enter all addresses they write from in "Email addresses (comma-separated)", and save.

An address belongs to one user only. **Whoever can send from an address in the list acts as that user**, so leave out shared mailboxes and mailing lists.

## Check that it works

1. Look at what Istota says about the setup:

   ```bash
   sudo istota doctor
   ```

   The rows that start with `email.` should be OK. A warning says what to change. `email.sender_match` warns as long as `confirm_sender_match` is `off`.

2. Write to the bot from one of your own addresses. It answers by mail. The mailbox is read once a minute.
3. Write to your plus address, `istota+<your user id>@example.com`, from an address that is not in any account. You are asked in your alerts and in the bell. Choose Discard to end the test.

If nothing happens, look at the log:

```bash
sudo istota-stack logs --since 30m
```

- **"Error listing emails"** once a minute: the bot cannot read the mailbox. The rest of the line says why.
- **No error, and no answer**: look for your mail with `sudo istota email list`. If it is there, the address you wrote from is probably in nobody's account. Istota ignores such mail, unless it went to a plus address. If it is not there, the mail server did not deliver it.
- **You are asked about your own mail**: it did not pass the check. An alert says what was wrong. "No Authentication-Results header from" your `authserv_id` means that this is not the name your server writes.
- **The plus address bounces**: the mail server does not deliver plus addresses. Turn that on there.

## Decide what goes out without approval

A new install holds each mail to somebody whom the user has not trusted, until the user approves it. No user can choose less than `outbound_approval_floor` allows. Lower that only if you want users to be able to let mail go out unread. Under `off`, that includes replies that agree to a price or a date. The levels are in [Email](../../reference/messaging/email.md#which-outgoing-mail-waits).

`answer_unknown_senders_default` decides for users who have not chosen whether a stranger's first mail is answered without asking them. It is off. Read [about trust in email](../../explanation/email-trust.md) before you turn it on.

## Related

- [How to approve or discard held mail](../chat/approve-or-discard-held-mail.md)
- [Settings under `[email]`](../../reference/configuration/messaging.md#email)
- [Email](../../reference/messaging/email.md)
