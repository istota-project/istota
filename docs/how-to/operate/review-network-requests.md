---
sidebar_label: Review network requests
---

# How to review network requests

This guide shows you how to decide when a user asks for a site that programs in their chats cannot reach, how to allow or block a site yourself, and how to take either back. You need to be an admin.

**What you approve:** programs in that user's own chats can send anything to the site, from their next message. Those chats hold the user's files and mail, and read pages and mail that strangers wrote. The approval covers one exact name on port 443, for this user and nobody else. In those chats, [the checks on web addresses](../../reference/sandbox.md#checks-on-addresses) then stop an address of that site only for private data in coded form. That goes for every approval that is in force.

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

[Allow it](#allow-a-site) for everyone. Programs in everyone's own chats and in jobs with full access can then reach it. A limited job still needs its owner's approval.

For another port, an IP address or a server in your own network, add the host to `extra_hosts` under `[security.network]` in [the configuration](change-configuration-from-the-web.md), as `api.example.com:8443`. This opens it to every task of every user, limited scheduled jobs included.

## Allow a site

You can allow a site that nobody asked for, for everyone or for one user's chats.

1. Open Admin > Network access. Under "Allowed and blocked sites", choose "Add site". Or go to Traffic and choose "Allow site…" in the menu of a row, which fills in the name.
2. Under Site, enter the exact name, such as `img.example.com`. It does not cover the names below it.
3. Under Rule choose Allow, and under For choose Everyone or a user. The line at the top says what this opens.
4. Write a note if you want to. The line below the field says who can read it.
5. Choose Allow.

It counts from the next task. Every user who was waiting for this exact site is approved as well, and told. If you choose one user, this is the same approval as one they asked for: they are told, see it under Settings > Credentials and can remove it there.

## Block a site

A block refuses a site to every task of everyone or of one user, scheduled jobs included. It covers all names below the one you enter, and it wins over everything that allows the site, `extra_hosts` too.

1. Open the same dialog with "Add site", or with "Block site…" in the menu of a row or a finding under Traffic.
2. Under Site, enter the name, such as `tracker.example`, or an IP address. **The block covers everything below the name**, so a short name such as `co.uk` covers a great deal.
3. Under Rule choose Block, and under For choose Everyone or a user.
4. Choose Block.

It counts from the next task. If one that is running should stop now, [stop the task](../chat/steer-stop-or-retry-a-task.md#stop-a-task). Requests for a site that the block covers are denied, and those users get your note with the answer. You cannot block an address of Istota itself or the Nextcloud it uses.

A block takes nothing away. An allowed site that it covers stays in the table as "No effect, blocked by" and the name, and counts again once the block is removed.

**A block does not cover every way out.** What a page in the browser loads by itself, the devbox and the feed poller are among those that it does not hold. [What a block does not cover](../../reference/sandbox.md#what-a-block-does-not-cover) has the list.

## Take an approval back

1. Open Admin > Network access. "Allowed and blocked sites" has every site, with whom the rule is for and who set it.
2. In the menu of the row, choose Remove, and confirm. The dialog says what changes.

A block is removed in the same way.

A user whose own approval you remove gets a notification. A task that is running keeps the site until it ends. If that is too late, have the user stop the task.

If you remove an allow for everyone, the users who have an approval of their own for the site keep it. The dialog says so. Remove those one by one.

Nothing in the table has an end date, and it stays when the admin who set it is removed. Look through it from time to time.

## If the page says that programs are not limited

The sandbox or its network proxy is not in use on this install, so programs reach every site, also a blocked one. A block still covers WebFetch, the browser and skill commands. `sudo istota doctor --only security` shows why.

## Check that it worked

The site is under "Allowed and blocked sites", and Recent decisions has your answer to a request. `sudo istota egress list USER` prints the approved sites of one user on a line that starts with `chat`, and the rules that apply to them on lines that start with `site`.

After a block, ask the bot in a chat to open a page of the site. It says that an administrator blocked it.

A site that is approved and still refused can have an address that is not public. The proxy does not connect to those unless the configuration lists the name, and answers the program with `address_not_public`.

## Related

- [About network access](../../explanation/network-access.md)
- [The task sandbox: allowed and blocked sites](../../reference/sandbox.md#allowed-and-blocked-sites)
- [How to let your chats reach a site](../connect/let-your-chats-reach-a-site.md), for users
