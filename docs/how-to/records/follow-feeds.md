---
sidebar_label: Follow feeds
---

# How to follow feeds

This guide shows you how to subscribe to websites, blogs and channels, read them in Istota, and move your list in or out.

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

Istota refuses a feed at a private address, with "The feed's address is not an http or https URL on a public host." The operator can allow one host by its exact name:

```toml
[private_hosts]
"rss.home.example.org" = ["feeds"]
```

If the host is in the table already, `"feeds"` goes into its list. A second line for the same host is an error. See [`[private_hosts]`](../../reference/configuration/core.md#private_hosts).

## Read

Choose a feed, a category, Unread or Starred in the sidebar. On a phone, open it with the button at the top left. Click a post to read all of it, or choose List view at the top right, which shows posts whole. The arrow keys go from one open post to the next. A post counts as read when it was on the screen for a second and a half.

- The star keeps a post. **A starred post is never cleaned up. Any other is, one day.**
- "Mark every feed as read" asks first, and cannot be undone. With a feed open, it is only that feed.
- On a computer, "Images" and "Text" at the top hide one or the other, and [keys](../../reference/modules/feeds.md#in-the-reader) help.

**The pictures come from the feed's server, straight to your browser.** So its owner can see your IP address and when you read. A video from YouTube or Vimeo is loaded only when you play it.

## Move your subscriptions in or out

At the bottom of the feed settings, "Import OPML…" adds the feeds of a file from another reader. It removes none, and a feed that you have already is updated. If the page has unsaved changes, it asks first, since the import drops them. "Download OPML" gives you the list. It has the feeds and categories, and not the posts, stars or what you read. An address with a password in it is in the file as it is.

## Unsubscribe

In the row's menu choose Delete, then save. **All posts of the feed go with it, the starred ones too.** If you add the feed again, you get only what it still offers. Deleting a category keeps its feeds.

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
- [How to build a briefing](../automate/build-a-briefing.md), which can use your feeds
