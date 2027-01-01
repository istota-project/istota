---
sidebar_label: Run a mailbox nobody reads
---

# How to run a mailbox nobody reads

This guide shows you how to let the bot answer mail for an address with no person behind it, such as a front desk or a bookings address, and how to choose the people it turns to. It is for the operator, or for an admin who has one at hand for the two commands.

The bot answers the mail and keeps a log. What it would tell the account's owner goes to the people you choose, and they can answer for the account.

## Before you start

- [The bot's mailbox](../connect/set-up-the-bot-mailbox.md) works.
- The people who take care of the address are users of this install. For more than one person, [make a group](../chat/set-up-a-group.md). An owner can also give it [a room](../chat/set-up-a-group.md#make-a-room-for-the-whole-group), where notes about the mail are then posted. A Talk or WhatsApp room cannot be used for this, even if the group runs it.
- **Anyone who has the address can make the bot work and ask it questions.** [What it can reach on such mail](../../reference/messaging/email.md#what-somebody-elses-mail-can-reach) is little, unless you add to it.

The commands are for a server. On a Mac, leave out `sudo`.

## Make the account

1. Create a user for the mailbox. It must not be an admin, and it needs no login:

   ```bash
   sudo istota user ensure --name frontdesk --display-name "Front desk" --tz Europe/Warsaw
   ```

   The display name stands in the notes and alerts that the people get.

2. Make its folder and its `USER.md`:

   ```bash
   sudo istota user init frontdesk --init-memory
   ```

3. Open `Users/frontdesk/istota/config/USER.md` in [the workspace](../../reference/files/workspace.md), and write what the bot has to know to answer: opening hours, prices, what it may promise and when a person has to decide. Say here how it signs its mail, if not with the bot's name. The folder `istota` is named after your bot. On a server with local storage the workspace is `/srv/app/istota/data/workspace`, and `sudo -e` keeps the file's owner. **A sender can ask for whatever is in there.**

## Point the address at it

The account's own address at Istota is `istota+frontdesk@example.com`, or `frontdesk@bot.example.com` where the bot has [a domain of its own](../connect/set-up-the-bot-mailbox.md#give-the-bot-a-domain-of-its-own).

- To publish that address, there is nothing to do.
- If a form on your website sends the mail, let it send to that address.
- If you have a public address already, such as `info@example.com`, forward it there. Most servers leave the public address in To when they forward. **Istota then finds the account only if the bot has a domain of its own**, you forward to `frontdesk@bot.example.com`, and the mail server writes that address into a header. `sudo istota email probe` says whether it does. Without this, the first mail of a stranger is ignored.

## Set who it answers to

1. Open Admin > Users, and choose Edit settings from the account's menu.
2. Under Email, put the public address into "Email addresses", if there is one. Replies then leave it out, so the bot does not write to itself.
3. Under "Mail from people they don't know", choose "Answer without asking". Otherwise each new sender's mail waits for a yes, and is dropped after 2 hours if nobody gives one.
4. Leave "Their profile on correspondents' turns" at its default. For an account that answers to somebody else, the bot then gets the `USER.md` that you wrote, also for mail from strangers.
5. Under "Outbound approval", choose whether replies wait. With "Ask first, except for trusted people" the people you choose approve each one, but for replies to people on the account's trusted list. With "Never ask" the bot can agree to a price or a date by itself.
6. Under "Answers to", set "Notices and questions go to" to "A person" or "A group", and choose who. Neither can be an account that itself answers to somebody else, and All users is not on offer.
7. With a group, choose one of its rooms under "Post mail notes in", or leave "Notifications only".
8. Save. It counts for the next notice, without a restart.

If the choice is locked with "An admin account always answers for itself", [take the account off the list of admins](manage-users.md#choose-who-is-an-admin) first.

## Check that it works

1. Write to the address from a mailbox that is in nobody's settings.
2. Within a few minutes the reply arrives, or waits for approval.
3. Each of the people has an item under the bell that says who wrote to Front desk. If you chose a room, the note is there too, with the start of the mail and what the bot did.
4. The month's file in `Users/frontdesk/istota/mail-log/` has an entry for the mail.
5. Ask doctor:

   ```bash
   sudo istota doctor --only accounts.unmonitored
   ```

   It warns when nobody is left to receive the notices, or when new senders are not answered.

If nothing arrives, look at how the mail is addressed: its To or Cc has to name the account's address at Istota, unless the bot has a domain of its own.

## Use one account for several public addresses

Several addresses, such as one for each product, can forward to the same account. A forward normally keeps the public address in To or Cc, where the bot sees it. Say in the account's `USER.md` what each address is for. A mail that had the address only in Bcc does not show it.

## Tell the people what they can do

- They answer the sender through the bot: "tell them Friday is fine", written in the chat that has the note. The bot writes the mail and sends it at once, and the sent text appears in the chat. If it is not clear which mail they mean, the bot asks.
- They approve or decline a question, and send or discard a held reply, under the bell. The first answer counts for all, and Istota records who gave it.
- They cannot stop or repeat a task, change the account's settings, or open its rooms and files. If someone has to, give the account a login under Edit settings.
- A note stays in their list until one of them dismisses it, which takes it away for all, or for 14 days.
- An item that ends in "no action taken" is about mail the bot found nothing to do for. It is in the list and in the log, and sends no alert.

## When people change

Whoever joins the group sees what is open at once, and whoever leaves it no longer does. If nobody is left, every admin gets a notification, which comes back daily until you choose somebody. The mail is answered in the meantime, but none of the people get the notes.

To make it an ordinary account again, choose "Its own user".

## Related

- [What the account does differently with mail](../../reference/messaging/email.md#accounts-nobody-reads)
- [How to approve or discard held mail](../chat/approve-or-discard-held-mail.md)
- [How to manage users](manage-users.md)
