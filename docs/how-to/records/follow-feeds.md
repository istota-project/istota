---
sidebar_label: Follow feeds
---

# How to follow feeds

This guide shows you how to bring websites, Tumblr blogs, Are.na channels and newsletters from your mail into one reader, and how to move your list in or out.

## Subscribe

1. Open Feeds, then the cog at the top.
2. Under Subscriptions, choose "+ Add subscription" and enter the address:
   - a feed, such as `https://example.com/feed.xml`. The address of the website alone does not work,
   - `arena:` and the last part of a channel's address, for Are.na,
   - `tumblr:` and the name of the blog. This needs a [key](#follow-a-tumblr-blog).

   A title is optional. Without one, a normal feed gets its own title, and a channel or blog is shown by its address.
3. Choose Add, then **Save changes at the top.** Nothing is changed before that.

Or tell the bot "Subscribe to https://example.com/feed.xml".

The first posts come within some minutes. A new account starts with five feeds as examples. Delete them if you do not want them.

**Saving writes the whole list as the page shows it.** If the bot or another window changed the list since you opened the page, nothing is saved and the page says so. Your edits stay on it. Choose "Discard mine and reload" for the current list, then make them again.

### Follow a Tumblr blog

Most blogs have a normal feed, at `https://NAME.tumblr.com/rss`, that needs no key. For the `tumblr:` form, get an API key from Tumblr and enter it on the card "Feeds (Tumblr)" in the feed settings.

### Follow a feed on your own network

Istota refuses a feed at a private address, with "The feed's address is not an http or https URL on a public host." The operator can allow a host by its name:

```toml
[private_hosts]
"rss.home.example.org" = ["feeds"]
```

If the host is in the table already, `"feeds"` goes into its list. A second line for the same host is an error. See [`[private_hosts]`](../../reference/configuration/core.md#private_hosts).

## Read a Gmail label as feeds

Istota can turn mail into feeds: newsletters, bug reports, notices from a service. Each mail is a post. This section is for mail that comes to your Gmail. For new subscriptions you can [make an address](#give-newsletters-an-address-of-their-own), and another mailbox can be read [by its folder](#read-a-folder-of-a-mail-account-as-feeds).

1. [Connect your Google account](../connect/connect-your-google-account.md) with Gmail at Read-only or more.
2. In Gmail, make a label and put the mail under it. A Gmail filter with "Apply the label" does that for mail that comes later.
3. In the feed settings, find the Mail card. Choose "+ Add mail", then "Gmail label", and pick the label. While the card is empty, choose Add beside "Gmail label".
4. Under "Make feeds", choose how the mail is sorted:
   - "One per sender or mailing list" suits newsletters. A new sender gets a feed with their first mail.
   - "One for the whole label" suits mail on one subject from many people, such as bug reports. Each post shows who sent it.
5. Choose a category, then Add. The Mail card applies changes at once, without Save.

The first read is within about five minutes. It takes in the mail of the last 30 days, 100 at most, and later mail follows as it arrives.

**Everything under the label becomes part of your feeds, and any task of yours that can read your feeds can read it.** Put no other mail there. Istota changes nothing in Gmail: the mail stays there, unread if it was unread.

Sign-in mail, receipts and payment notices are left out. Istota tells them by their subject, so it can miss one, or leave out a mail you wanted. The card counts what was left out. To keep them, clear "Skip sign-in mail" or "Skip receipts and payment notices" at the label. **If you keep sign-in mail, a task that reads your feeds can read the login links and codes in it.** The mail Istota itself sends you to sign in is left out always.

Files attached to a mail are not in the post, and each reply in a conversation is a post of its own.

## Give newsletters an address of their own

Istota can make a mail address whose mail goes to your feeds and nowhere else. You need no mail account for it. It needs an install with [a domain of its own](../connect/set-up-the-bot-mailbox.md#give-the-bot-a-domain-of-its-own).

1. On the Mail card, choose "+ Add mail", then "Email address".
2. Enter a name for yourself, such as "Newsletters". It is shown on the card, and not in the address.
3. Choose how to make feeds, and a category, as for a label. Then choose Add.
4. Copy the address from the card, and subscribe with it.

Or tell the bot "Make me an address for newsletters and put them in my feeds".

Mail to the address is a post within about six minutes. What was sent before you subscribed does not come.

**Most newsletters first ask you to confirm.** That mail is held for you and becomes no post. You get a notification, which opens the mail, and you can follow its link from there. Istota knows such a mail by an English subject. One in another language becomes a post, so look for it in your feeds.

Sign-in mail, receipts and payment notices are held too. To have them as posts, clear "Hold sign-in mail" or "Hold receipts and payment notices". The warning about sign-in mail above applies here as well. The card counts the held mail of each address, and the count opens it in Settings > Email. For a held receipt you get no notification.

**Give the address to newsletters only.** Mail in your feeds can be read by any task that can read your feeds, and the bot answers none of it.

### Replace an address

If an address gets mail you do not want, make another and turn the old one off. The feeds and posts stay.

1. In the menu beside the name, choose "New address".
2. Subscribe your newsletters with it. Until then, both addresses work.
3. In the menu of the old address, choose "Turn off". Mail to it is thrown away from then on.

To turn the last one off, go to Settings > Email, Aliases. The card then shows "Make an address".

## Read a folder of a mail account as feeds

1. [Connect the mail account](../connect/connect-your-own-mail-account.md#connect-another-mailbox). "Read only" is enough.
2. In your mail program, make a folder, and a filter that moves the newsletters there.
3. On the Mail card, choose "+ Add mail", then "Mail account folder".
4. Choose the account, and enter the folder as the mail server names it, for example `INBOX/Newsletters`. To see the names, ask the bot in a private chat: "What folders does my work mail have?"
5. Choose how to make feeds, and a category, as for a label. Then choose Add.

The rest is as for a label: the first read takes in the last 30 days, 100 mails at most, the same mail is left out, and everything in the folder can be read by any task that can read your feeds. Nothing is marked as read, moved or deleted.

## Put the feeds right

In the menu of a feed on the Mail card:

- Edit changes its title and category.
- Merge into is for one sender that came as two feeds. The posts of both are then in one. **It cannot be undone.**
- Split takes some of the mail out of a feed, such as one of two newsletters that a publisher sends from the same address. Enter a text that only this mail has, such as a line of its footer. New mail with that text goes to a feed of its own, and stored posts stay where they are. Split before you merge: a feed merged from two senders cannot be split.
- Remove deletes the feed with its stored posts, the starred ones too, and leaves out later mail. Restore, under Removed, starts it again with an empty feed.

Remove in the menu of a label, a folder or an address deletes all its feeds here, with their posts. Mail in Gmail and in the mail account stays there. **The addresses are turned off for good,** and mail to them is thrown away, so unsubscribe first.

## If no mail comes

| The card shows | What to do |
|---|---|
| "Google is not connected", or "not with access to Gmail" | Follow the button on the card. The labels and the stored posts stay in the meantime |
| "Google no longer accepts the connection" | Reconnect Google, with the button on the card |
| "No label named … in Gmail." | The label was deleted. Make it again, or remove it here. A label that you rename in Gmail goes on working |
| "Gmail could not be read.", "The mail server could not be read." | Nothing. Istota tries again, less often each time |
| "Could not check mail for sign-in codes, so nothing was stored." | Nothing, at first. If it stays, tell your operator |
| "Addresses for mail are turned off on this server." | Ask your operator. Mail to the addresses becomes no post until they are turned on |
| "No mail account is connected." | Follow the button on the card |
| "This mail account is turned off, so nothing new is read." | Turn on Enabled at the account, in Settings > Email |
| "The mail account of this folder was removed, so nothing new is read." | Add the folder again under another account, or remove it here |
| "No folder named … in this mail account." | Check the name, with its upper folder. A folder that you renamed has to be added again under its new name |
| "The mail server refused the sign-in." | Check the user name and password of the account in Settings > Email |
| "The mail server is on a private address, which an administrator has to allow." | Ask your operator for a [grant](../../reference/configuration/core.md#private_hosts) |
| Nothing wrong, and no post from an address | Look at the held mail. If there is none, check the address you subscribed with |

## Read

Choose a feed, a category, Unread or Starred in the sidebar. On a phone, open it with the button at the top left. Click a post to read all of it, or choose List view at the top right, which shows posts whole. In the list, the expand button at the bottom right of a post opens it. The arrow keys go from one open post to the next. A post counts as read when it was on the screen for a second and a half.

- The star keeps a post. **A starred post is never cleaned up. Any other is, one day.**
- "Mark every feed as read" asks first, and cannot be undone. With a feed or a category open, it is only that one.
- On a computer, "Images" and "Text" at the top hide one or the other, and [keys](../../reference/modules/feeds.md#in-the-reader) help.

**The pictures come from the feed's server, straight to your browser.** So its owner can see your IP address and when you read. A video from YouTube or Vimeo is loaded only when you play it.

## Move your subscriptions in or out

At the bottom of the feed settings, drop a file from another reader under OPML, or choose it there, and its feeds are added. It removes none, and a feed that you have already is updated. If the page has unsaved changes, it asks first, since the import drops them. "Download OPML" gives you the list. It has the feeds and categories, and not the posts, stars or what you read. An address with a password in it is in the file as it is. A Gmail label is in the file as `gmail:` and its name, without its settings and without the titles, removals, merges and splits of its feeds. Addresses and folders of mail accounts are not in the file, since they mean nothing on another server.

## Unsubscribe

In the row's menu choose Delete, then save. **All posts of the feed go with it, the starred ones too.** If you add the feed again, you get only what it still offers. Deleting a category keeps its feeds.

For a feed made from mail, use [its menu on the Mail card](#put-the-feeds-right).

The bot can remove a feed, or import a list, without asking you first.

## Check that it worked

The row of the feed shows when it was last read. If it shows "err:", point at it for the reason:

| Reason | What to do |
|---|---|
| "The feed's address is not an http or https URL on a public host." | The address does not start with `http://` or `https://`, or it is on a private network. See [above](#follow-a-feed-on-your-own-network) |
| "Could not connect to the feed's host.", "The feed took too long to answer." | A typing error in the host's name, or a server that is down. Istota tries again, less often each time |
| "Could not read the feed through the VPN." | The host is read through the [VPN](../../reference/configuration/core.md#vpn), and the VPN is down or the host did not answer through it. If the VPN stays down, the operator's `when_down` decides whether it is read directly. To always read it directly, put it in `direct_hosts`, or [take feeds off the VPN](../operate/send-web-reads-through-a-vpn.md#choose-what-uses-it). Istota tries again, less often each time |
| "Could not read the feed through the VPN exit …" | The operator gave this host an [exit of its own](../operate/send-web-reads-through-a-vpn.md#give-some-sites-another-exit), and no server of that exit answered, or the exit is not set up. `istota-stack vpn status` shows the exit's servers. Istota tries again, less often each time |
| "The feed's host has no IPv4 address, and the VPN carries IPv4 only." | Put the host in `direct_hosts` to read it directly |
| An HTTP status such as 404 | The address is wrong or the feed is gone. **If you change the address of a feed, it counts as a new one:** when you save, the old posts are deleted, the starred ones too |

"Refresh all now" has all feeds read within some minutes. No error and no posts has two usual reasons. The address may lead to a normal page and not to a feed. Or the site asked Istota to wait, which it does for up to six hours.

## Related

- [Feeds, with every setting and limit](../../reference/modules/feeds.md)
- [About feeds](../../explanation/feeds.md), and why only the mail you choose is read
- [How to use an email alias](../connect/use-an-email-alias.md), for shops and sites
- [How to build a briefing](../automate/build-a-briefing.md), which can use your feeds
