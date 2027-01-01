---
sidebar_label: Have a job watch a mailbox
---

# How to have a job watch a mailbox

This guide shows you how to let the bot act on new mail in a mailbox of yours: answer enquiries, for example, or tell you about certain senders. You set up a scheduled job that looks every few minutes and starts work only when there is something new. It is for everyone with an account.

You need a [connected mail account](../connect/connect-your-own-mail-account.md). To answer, it must be allowed to send. The bot's own mailbox needs no job, since Istota reads it anyway.

## Make the job

You can ask the bot in a private chat: "Every five minutes, look in my work account for new mail to `flat@example.com` and answer questions about the flat." It writes the job, and you go on with [the approval](#approve-what-it-needs).

To write it yourself:

1. Open Files > Configuration > `CRON.md`.
2. Add the lines below inside the file's `toml` block. If the file has no such block yet, copy the lines above and below them too, with the three backticks.

   ````markdown
   ```toml
   [[jobs]]
   name = "flat-enquiries"
   cron = "*/5 * * * *"
   precheck = "istota-skill email watch --account work --to 'flat@example.com'"
   send_mail = "policy"
   prompt = "Answer enquiries about the flat: price, viewing times, availability. Don't agree to anything else."
   ```
   ````

3. Change the lines:

   - `--account` is the short name of your mailbox. For Gmail it is `gmail`, and the job needs one more line: `egress = ["skill:google_workspace"]`.
   - `--to`, `--from` and `--subject` choose the mail. `*` stands for anything, as in `*@example.com`. Leave them all out for every new mail.
   - `prompt` says what to do. Say also what the bot must not do.
   - `send_mail = "policy"` asks for mail to go by your own setting. Without the line, each mail that this job writes waits for you, unless it is to yourself.

4. Save. If something is wrong with the file, the page says what.

**Take only mail you want answered.** Without a filter, the bot works through newsletters and private letters too.

## Approve what it needs

A minute or so later the job is in Settings > Scheduled jobs. If it says "Needs your decision":

1. Open it and read what it asks for, and its text.
2. For Gmail, approve the Google Workspace skill.
3. Under Network access, choose "Let it send mail" if answers should go by your setting. Until then they wait for you.

Do this soon. A Gmail job that may not reach Gmail fails, and after five failures in a row it is suspended until you enable it.

If you change the job's text later, the approval for mail ends and you are asked again.

## Decide which answers wait

An answer now goes by [your setting for outgoing mail](../chat/approve-or-discard-held-mail.md#have-less-mail-held):

| Your setting | Answers to somebody you have not trusted |
|---|---|
| Ask me before every mail, or except for people I trust | Each waits for you |
| Ask me, except for people I trust and threads I'm part of | With Gmail, the first on each thread waits, and after your approval the others go out. With other mailboxes, each waits |
| Never ask me | Go out at once |

## Check that it works

1. Choose "Run now" on the job's page. **The first run only notes where the mailbox ends.** Mail that is already there is not answered.
2. Send a mail that fits, from an address that is **not** yours. The job never reports mail from your own addresses, the account's or Istota's.
3. Wait five minutes. The answer arrives, or is [waiting for you](../chat/approve-or-discard-held-mail.md#a-mail-that-wants-to-go-out).

If nothing happens, open the job's page. It shows the last error. No error and no answer means that no new mail fitted: look at the filters.

## What the bot has when it answers

Such a job treats the mail like one from a stranger, though the job is yours. It passes over [automatic replies](../../reference/messaging/email.md#automatic-replies), such as absence notices. It reaches the message it answers, not the rest of your mailbox, and none of your files or memories. With Gmail it also sees its own answers on the thread, and what came from the same address after them if Gmail confirmed the address's domain. It is told when something was left out.

**A sender's address can be forged.** A message under a forged address still starts the job. With Gmail the bot is told when Gmail could not confirm the sender's domain. That also happens with real mail from a domain that has no DMARC policy, and a confirmed domain does not prove which person there wrote. With other accounts the bot is told nothing. Have answers wait for you where a wrong one would cost you something.

The job may have [your profile](../chat/let-istota-answer-people-you-dont-know.md#turn-it-on).

A job without `send_mail = "policy"` is different: it runs with what your jobs normally have. **Then do not let it answer strangers without looking.** You can set this yourself, under "How it answers mail" on the job's page. "As a correspondent" is the narrow way. "With my full context" gives the bot your memory while it reads a stranger's text.

## Stop it

Choose Disable on the job's page. When you enable it again, it starts with mail that comes from then on. What arrived in between is not answered.

## Related

- [Email: watching an account](../../reference/messaging/email.md#watching-an-account)
- [How to schedule a job](schedule-a-job.md)
- [How to connect your own mail account](../connect/connect-your-own-mail-account.md)
