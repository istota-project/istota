---
sidebar_label: Trust in email
---

# About trust in email

Anyone can write to a mail address. That makes mail different from the other ways to reach Istota, where somebody has signed in or holds a phone. And the bot both reads mail and writes it, in your name.

So there are three questions, and Istota keeps them apart. Who wrote this? What may the bot do with it? Who may the bot write to?

## Who wrote this

The From line of a mail is a claim. The sender writes it, and can write your address there.

What makes it more than a claim is the work of mail servers. The domain of an address can publish a rule, DMARC, by which a receiving server can tell whether a mail really came from there. The server that receives the bot's mail checks that. Istota does not check it again. It relies on that server, and there are two ways to do so.

One way is to assume that the server throws forged mail away, so that whatever arrives is genuine. That costs nobody any effort, and it is right only as long as it is true. A changed setting at the mail provider can end it without anyone noticing. So Istota looks at the server's verdict anyway and raises an alert when your address comes without a pass.

The better way is to let the verdict decide. Mail from you that passed runs, and the rest waits for you. For that, Istota needs to know the name under which the server signs its verdict, since a sender could add a verdict of their own. **It works only if your server removes foreign verdicts under its name.** Most of what else protects you here rests on the same check: answers to questions by mail, the record of suspicious senders, and whether the bot may answer people you don't know.

A new install does neither until you enter that name. It asks you about every mail that has your address, and a yes lets it run. That is safe and tiresome, which is why the name is worth finding out.

It matters because your own mail is as good as you. It reaches your files and your accounts.

## What an address can tell

An install can have a domain of its own and give you a random address for each shop or newsletter, an [alias](../how-to/connect/use-an-email-alias.md). If mail comes to the alias you gave to one shop, you learn something: somebody got the address from there. **That is where the mail was sent. It is not who wrote it.** The shop can sell the address, lose it, or print it in a mail that others read.

So an alias opens nothing. Mail to it is stored for you, and the bot starts no work from it, even when the From line has your name. The one exception is an account the bot opened for you: the first mail from there may start a task, with a text that Istota wrote and nothing from the mail. A sender does not become trusted by knowing the address. What you gain is that you can turn off one address and lose nothing else, and that a shop cannot tell from the address who you are.

## What somebody else's mail may do

A mail from another person is text that somebody wrote to a machine that follows instructions. It can contain some. The bot is told to treat such text as content and not as orders, and mostly does. "Mostly" is not enough to protect your files.

Therefore the bot does not have them at that moment. When it answers another person's mail, it has the thread, perhaps your profile, and a handful of tools. A trick in the mail then has little to gain. This does not depend on whom you trust, and an approval does not change it. You approve that a mail is answered, not that its writer may look around.

What the bot does have, the other person can ask for. That is why your profile is left out by default when you answer strangers, and why it is worth keeping it free of things you would not tell a correspondent.

## Trust goes both ways

There is one list of trusted people, and it means two things: their mail is read without a question, and the bot may write to them without one. Two lists would say more exactly what you want, but few people would keep both in order.

The consequence is easy to miss. If you trust a newsletter so that it stops asking, you have also allowed the bot to write there. For senders whose mail should not bother you, the quiet list fits better. A pattern for a whole company covers everyone who has an address there.

## Who may the bot write to

A mail cannot be called back. It can also promise something. So the bot's mail to people you have not cleared waits, and you see it as it will go out.

The check looks at the recipients and at nothing else. It would be possible to have a model judge whether a text is harmless, but such a judge can be talked round, by the same text that misled the writer. An address is on a list or it is not. The check runs outside the space where the bot works, on the one way that all mail takes. The bot cannot skip it.

It also never learns from what arrives. It might seem natural to let the bot answer whoever writes to you. But then a stranger could open the door by knocking. Every permission goes back to something you did: you named a person, approved a draft, or said yes.

The setting that leaves out "threads I'm part of" follows from that. You asked for the first mail or approved it, and an exchange with ten approvals is not much help. The permission is for one person on one thread, and ends when the thread goes quiet. Within it, the bot can agree to things you have not read.

## Answering strangers

An address on a website is meant for strangers. If each first mail waits for you, the bot is of little use there. You can therefore let it answer, and this changes only the first of the three questions. The reach stays as small as before, and what goes out follows its own setting.

You give up the look at each new sender, and something has to stand in for it. The bot answers only when the mail server can say that the address is real, since an answer to a forged address goes to somebody who never wrote. It answers so many first mails an hour and no more. It does not go on for ever on one thread, because on the other side there may be another bot. What it leaves, you find in a list, and you can have it answered.

Somebody can still send nonsense and use up some of your budget, up to those limits. They can try again and again to mislead the bot. When it notices, it notes the address, and after a few times that person's mail waits for you again. This catches the clumsy and the persistent. Whoever uses a new address each time starts afresh.

## Your own mailbox

A mailbox you connect is different from the bot's: people there wrote to you, not to a bot. Nothing in it starts any work, and the bot looks only when you ask.

If you have a job answer mail there, the same thought applies as above. The job is yours, but what it reads is not. It works with the one message and without your memory, unless you decide otherwise.

## What this does not protect against

- **A misled answer to somebody you trust.** It goes out without waiting.
- **What you add.** Each tool that an admin opens for other people's mail, they can ask for.
- **A mailbox that was taken over.** Mail from it passes every check. If it is yours, the writer is you, as far as Istota can tell.
- **An approval in haste.** The bot shows you what it would send. Reading it is up to you.

## Read next

- [How to approve or discard held mail](../how-to/chat/approve-or-discard-held-mail.md)
- [Email](../reference/messaging/email.md)
- [About security](security.md)
