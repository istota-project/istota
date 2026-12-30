---
sidebar_label: Let Istota answer people you don't know
---

# How to let Istota answer people you don't know

This guide shows you how to have the bot read and answer the first mail of a stranger without asking you. That is useful for an address you publish, for enquiries about a flat for example. It is for everyone with an account.

It applies to mail that people send to your own address at Istota: the bot's address with your name in it, such as `istota+alice@example.com`. On some installs it is `alice@bot.example.com` instead. Settings > Email shows yours. Mail in a mailbox of yours is another matter, see [how to have a job watch a mailbox](../automate/watch-a-mailbox.md).

## Know what a stranger can do

**Anyone who has the address can then make the bot work and ask it questions.**

For such a mail the bot has a short list of tools: it can reply, read what was attached, and look up public market prices. It does not have your files, passwords, calendar, memory or web search, unless your operator added something. The operator can tell you, and what they added a stranger can ask for too.

There is a limit on how much mail is answered: 20 mails an hour from one address and 60 in all, if your operator has not changed it. The rest is only stored. On an install without a sandbox the limits on files are weaker. Do not use this there.

Ask your operator whether [the sender check](../connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours) is set up. Without it, somebody who keeps trying to mislead the bot is never held.

## Turn it on

1. Open Settings > Email, and find the card Mail from other people.
2. Under "Mail from people you don't know", choose "Answer without asking".
3. Under "Your profile on correspondents' turns", decide whether the bot has your profile, `USER.md`, and your additions to skills when it answers mail that other people wrote. **What is in there, a sender can ask for.** "Use the default" leaves it out as long as you answer strangers. The setting applies to people you know as well.
4. Save.

## Decide whether answers go out by themselves

The step above lets the bot read and write. Sending is a second setting. Under "Ask me, except for people I trust" each answer to a stranger waits for you, and so it does under "Ask me, except for people I trust and threads I'm part of", until you have approved one for that person on that thread.

For answers that go out at once, choose "Never ask me" under [Sending mail](approve-or-discard-held-mail.md#have-less-mail-held). **That applies to all mail the bot writes for you, not only to strangers**, and it can agree to a price or a date. If your operator does not allow the choice, the answers wait.

## Check that it works

Write to your address at Istota from a mailbox that is not in your settings and not on your trusted list. Within a few minutes the thread shows in web chat under "Email threads", with no question in the bell about whether to read it. The answer arrives, or waits as a draft.

If you are asked all the same, one of these applies:

- mail that has your own address as its sender and did not pass the [sender check](../connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours). If your operator has not set the check up, such mail is taken as yours without a question
- somebody whose earlier mail was flagged as an attempt to mislead the bot
- somebody new who writes on a thread that already exists

Mail from somebody on your list of quiet senders is stored without an answer.

## Turn it off

Choose "Ask me before answering" on the same card, and save. First mails wait for you again. Threads that exist go on: people on them are still answered. To stop one, write `!istota off` in the first line of a mail on the thread, with your bot's name.

## Related

- [How to approve or discard held mail](approve-or-discard-held-mail.md)
- [Email: what somebody else's mail can reach](../../reference/messaging/email.md#what-somebody-elses-mail-can-reach)
- [About trust in email](../../explanation/email-trust.md)
