---
sidebar_label: Review network requests
---

# How to review network requests

This guide shows you how to decide when a user asks for a site that programs in their chats cannot reach, and how to take an approval back. You need to be an admin.

**What you approve:** programs in that user's own chats can send anything to the site, from their next message. Those chats hold the user's files and mail, and read pages and mail that strangers wrote. The approval covers one exact name on port 443, for this user and nobody else.

## Decide a request

Every admin gets the notification "A user asks for network access". It names the user and not the site.

1. Choose Review in it, or open Admin > Network access. Requests that wait are in the first table.
2. Read the name of the site from its end. `api.example.com.other.net` belongs to `other.net`.
3. Open the row with the arrow in front of it, and read the reason. "Reason, written by" and the bot's name means that the request came from a chat: the user said yes to the site, and the bot wrote the reason. "Reason" alone means that the user typed it in Settings.
4. Look at the rest. "Stored credential" says whether the user has one for this site, which fits a service that they use. "Denied before" shows earlier refusals of the same site, with their notes.
5. In the menu of the row, choose Approve or Deny. The dialog shows the same facts again.
6. If you want to say something to the user, write it under Note. They see it with your answer. Then confirm.

**Deny a site that takes in data from anybody**, such as a file drop, a paste site or a service that shows incoming requests, unless you know why the user needs it. A forge or a storage service has the same weakness, since it also has the accounts of strangers. If you do not know the site or the reason does not explain it, ask the user before you decide.

The first decision counts, and closes the notification for the other admins. If somebody was faster, or the user withdrew the request, the page says so and loads again.

You can approve a request of your own.

## If every user needs the site

Add it to `extra_hosts` under `[security.network]` in [the configuration](change-configuration-from-the-web.md), as `api.example.com:443`. This opens it to every task of every user, limited scheduled jobs included. The same setting is the way for another port or an IP address, which nobody can ask for here, and for a server in your own network, which stays refused after an approval.

## Take an approval back

1. Open Admin > Network access. The Approved table has every site, with the user and who approved it.
2. In the menu of the row, choose Revoke, and confirm.

The user gets a notification. A task that is running keeps the site until it ends. If that is too late, have the user stop the task.

An approval has no end date, and it stays when the admin who gave it is removed. Look through the table from time to time.

## If the page says that programs are not limited

The sandbox or its network proxy is not in use on this install, so programs already reach every site and a decision changes nothing. `sudo istota doctor --only security` shows why.

## Check that it worked

The site is in the Approved table, and Recent decisions has your answer. `sudo istota egress list USER` prints the approved sites of one user on a line that starts with `chat`.

A site that is approved and still refused can have an address that is not public. The proxy does not connect to those unless the configuration lists the name, and answers the program with `address_not_public`.

## Related

- [About network access](../../explanation/network-access.md)
- [The task sandbox: network access](../../reference/sandbox.md#network-access)
- [How to let your chats reach a site](../connect/let-your-chats-reach-a-site.md), for users
