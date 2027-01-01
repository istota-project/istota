---
sidebar_label: Follow feeds
---

# How to follow feeds

This guide shows you how to bring websites, Tumblr blogs, Are.na channels and the mail under a Gmail label into one reader, and how to move your list in or out.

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

Istota can turn the mail under a Gmail label into feeds: newsletters, bug reports, notices from a service. Each mail is a post.

1. [Connect your Google account](../connect/connect-your-google-account.md) with Gmail at Read-only or more.
2. In Gmail, make a label and put the mail under it. A Gmail filter with "Apply the label" does that for mail that comes later.
3. In the feed settings, find Gmail labels, choose "+ Add a label" and pick the label.
4. Under "Make feeds", choose how the mail is sorted:
   - "One per sender or mailing list" suits newsletters. A new sender gets a feed with their first mail.
   - "One for the whole label" suits mail on one subject from many people, such as bug reports. Each post shows who sent it.
5. Choose a category, then Add. This card applies changes at once, without Save.

The first read is within about five minutes. It takes in the mail of the last 30 days, 100 at most, and later mail follows as it arrives.

**Everything under the label becomes part of your feeds, and any task of yours that can read your feeds can read it.** Put no other mail there. Istota changes nothing in Gmail: the mail stays there, unread if it was unread.

Sign-in mail, receipts and payment notices are left out. Istota tells them by their subject, so it can miss one, or leave out a mail you wanted. The card counts what was left out. To keep them, clear "Skip sign-in mail" or "Skip receipts and payment notices" at the label. **If you keep sign-in mail, a task that reads your feeds can read the login links and codes in it.** The mail Istota itself sends you to sign in is left out always.

Files attached to a mail are not in the post, and each reply in a conversation is a post of its own.

### Put the feeds right

In the menu of a feed on the card:

- Edit changes its title and category.
- Merge into is for one sender that came as two feeds. The posts of both are then in one. **It cannot be undone.**
- Split takes some of the mail out of a feed, such as one of two newsletters that a publisher sends from the same address. Enter a text that only this mail has, such as a line of its footer. New mail with that text goes to a feed of its own, and stored posts stay where they are. Split before you merge: a feed merged from two senders cannot be split.
- Remove deletes the feed with its stored posts, the starred ones too, and leaves out later mail. You still get it in Gmail. Restore, under Removed, starts it again with an empty feed.

Remove in the menu of the label deletes all its feeds here, with their posts. The mail stays in Gmail.

### If nothing comes

| The card shows | What to do |
|---|---|
| "Google is not connected", or "not with access to Gmail" | Follow the button on the card. The labels and the stored posts stay in the meantime |
| "Google no longer accepts the connection" | Reconnect Google, with the button on the card |
| "No label named … in Gmail." | The label was deleted. Make it again, or remove it here. A label that you rename in Gmail goes on working |
| "Gmail could not be read." | Nothing. Istota tries again, less often each time |
| "Could not check mail for sign-in codes, so nothing was stored." | Nothing, at first. If it stays, tell your operator |

## Read

Choose a feed, a category, Unread or Starred in the sidebar. On a phone, open it with the button at the top left. Click a post to read all of it, or choose List view at the top right, which shows posts whole. In the list, the expand button at the bottom right of a post opens it. The arrow keys go from one open post to the next. A post counts as read when it was on the screen for a second and a half.

- The star keeps a post. **A starred post is never cleaned up. Any other is, one day.**
- "Mark every feed as read" asks first, and cannot be undone. With a feed or a category open, it is only that one.
- On a computer, "Images" and "Text" at the top hide one or the other, and [keys](../../reference/modules/feeds.md#in-the-reader) help.

**The pictures come from the feed's server, straight to your browser.** So its owner can see your IP address and when you read. A video from YouTube or Vimeo is loaded only when you play it.

## Move your subscriptions in or out

At the bottom of the feed settings, drop a file from another reader under OPML, or choose it there, and its feeds are added. It removes none, and a feed that you have already is updated. If the page has unsaved changes, it asks first, since the import drops them. "Download OPML" gives you the list. It has the feeds and categories, and not the posts, stars or what you read. An address with a password in it is in the file as it is. A Gmail label is in the file as `gmail:` and its name, without its settings and without the titles, removals, merges and splits of its feeds.

## Unsubscribe

In the row's menu choose Delete, then save. **All posts of the feed go with it, the starred ones too.** If you add the feed again, you get only what it still offers. Deleting a category keeps its feeds.

For a feed from a Gmail label, use [its menu on the card](#put-the-feeds-right).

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
- [About feeds](../../explanation/feeds.md), and why mail comes by label
- [How to build a briefing](../automate/build-a-briefing.md), which can use your feeds
