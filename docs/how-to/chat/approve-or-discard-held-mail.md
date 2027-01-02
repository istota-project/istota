---
sidebar_label: Approve or discard held mail
---

# How to approve or discard held mail

This guide shows you how to answer when Istota holds a mail and asks you. There are two kinds:

- **A mail that came in**, from somebody Istota does not know. Nothing has read it yet. [Decide whether the bot reads it](#a-mail-that-came-in).
- **A mail that wants to go out**, written by the bot. It has not been sent. [Decide whether it is sent](#a-mail-that-wants-to-go-out).

Both wait in the bell at the top of the web app.

## A mail that came in

The question names the sender and the subject. You have two hours, or what your operator set. After that the mail is dropped without an answer, though it stays in the mailbox for a while.

**Look at the address, not at the name.** If you do not know the sender, decline it.

1. Open the bell and find the question.
2. Choose Approve or Decline.

You can also answer in a chat with the number from the question:

| You write | What happens |
|---|---|
| `!confirm 42` | The bot reads this mail and may answer it. On an email thread, this person's later mail on the thread is read without asking too |
| `!confirm 42 trust` | The same, and the sender goes on your trusted list. **From then on the bot reads their mail and writes to them without asking you**, unless you chose "Ask me before every mail" |
| `!confirm 42 no` | The mail is dropped |

Whether the bot's answer goes out at once is decided separately, by [your setting for outgoing mail](#have-less-mail-held). Under "Ask me, except for people I trust and threads I'm part of", your yes also lets the bot write to this person on that thread. The question says so.

**If the question says that earlier mail from this address was flagged**, the bot has seen signs of manipulation in it before. Decline it unless you were waiting for it. Approving lets the bot answer the sender. If the suspicion was wrong, clear it with `!unflag anna@example.com`.

**If the question is about mail from your own address**, it could not be shown that you sent it. Approve it only if you did, just now. The mail then runs as if you had written it in your chat.

## A mail that wants to go out

It waits as long as you like. After a day you are reminded once.

### In the web app

The draft is under the bot's answer in the chat, and in the bell.

1. Read who gets it: To, Cc and Bcc.
2. Read the text. "Show the whole message" opens a long one.
3. Choose Send or Discard. In the chat you can also choose Edit, which changes the text only. For another recipient, discard it and ask the bot again.

### In Talk or WhatsApp

In your private chat, the bot posts who the mail is for, the subject and a link.

- **Open the link** to read the whole mail and to press Send or Discard. The link works once, and for a day. You need not be signed in, so do not pass it on: whoever has it can read the mail and send it.
- **Or answer in your own words**, such as "send it" or "no, leave it", as your next message. This works only for a single draft, and only while the notice is the last thing in the chat. Anything unclear counts as an ordinary message, and the draft goes on waiting.
- **Or use the commands**: `!drafts` lists what is waiting, `!drafts send 7` sends one, and `!drafts discard 7` throws it away.

In a group there is no notice. By SMS you can only discard.

### By mail

If your operator has [set up the sender check](../connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours), you can write to the bot from your own address with the command in the first line: `!confirm 42 no` or `!drafts send 7`. You can also reply to a question that came by mail with `yes` or `no`. The bot writes back what it did. If no answer comes, nothing happened.

## Have less mail held

**For one person**, trust their address in a private chat: `!trust anna@example.com`. Their mail is then read, and mail to them sent, without asking you. Under "Ask me before every mail", mail to them still waits. `!untrust anna@example.com` takes it back, and `!trust` alone lists everyone.

**For everything that goes out:**

1. Open Settings > Email, and find "Sending mail" on the card When Istota asks you.
2. Choose one:

   | Choice | What still waits |
   |---|---|
   | Ask me before every mail | Everything but mail to yourself |
   | Ask me, except for people I trust | Mail to anyone who is not on your trusted list |
   | Ask me, except for people I trust and threads I'm part of | The same, but not on a thread you started or approved |
   | Never ask me | Only the mail of scheduled jobs, assignments and briefings that may not send by your setting |

   One kind of mail never waits, whatever you choose. When you write to the bot yourself on an email thread with others, and the [sender check](../connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours) shows that it was you, **its answer goes to everyone on that mail at once**. To get an answer alone, write to the bot alone, or ask in a private chat.

3. Save.

With the last two choices, the bot can agree to a time, a price or a promise in your name before you have read it. If a choice is missing, your operator requires more. What already waits is not sent by this. Answer it as before.

## If something looks wrong

- **"Held email · send interrupted"**: it was approved, but the sending did not report back. It may have gone out. Look in the Sent folder before you ask the bot to send it again, then press Dismiss. It closes the card and sends nothing. While the card says "Held email · sending", the mail is going out and there is nothing to press.
- **Gmail is no longer connected for sending**: [connect Google again](../connect/connect-your-own-mail-account.md#connect-gmail) with Gmail at read and write, then approve it once more. Or discard it.
- **The page says that the draft changed**: read it again, then decide.
- **The link does not open**: it was used or is too old. Use the bell.

## Check that it worked

`!drafts` in a private chat no longer lists the mail, and the draft in web chat says that it was sent or discarded.

## Related

- [How to let Istota answer people you don't know](let-istota-answer-people-you-dont-know.md)
- [Email: which outgoing mail waits](../../reference/messaging/email.md#which-outgoing-mail-waits)
- [About trust in email](../../explanation/email-trust.md)
