---
sidebar_label: Feeds
---

# Feeds

What the feed reader can read, how often it asks, and how long it keeps posts. The module is on for everyone, and each user can turn it off in Settings > Preferences. Each has their own subscriptions. The operator can turn it off for a user with `disabled_modules` in [`[users]`](../configuration/modules-and-users.md).

## Kinds of feeds

| Address | Reads |
|---|---|
| `https://…` or `http://…` | RSS and Atom |
| `tumblr:NAME` | A Tumblr blog, with an API key in the feed settings. Images, text, links and videos |
| `arena:CHANNEL` | An Are.na channel. No key |

A user name and password in an address are sent to that host only. They are stored with the feed as they are, and are in the OPML export. Over plain `http`, anybody on the way can read them and the feed.

An address on a private network is refused, unless the operator lists the host for `feeds` in [`[private_hosts]`](../configuration/core.md#private_hosts). The same goes for a redirect to one.

A new account has five example feeds.

## Settings

In the feed settings, behind the cog. Empty is the default.

| Setting | Name in the store | Default | Meaning of `0` |
|---|---|---|---|
| Default poll interval (minutes) | `default_poll_interval_minutes` | `30` | The default. Tumblr and Are.na are read every 60 minutes unless you set something |
| Hide repeated images seen in the last (days) | `image_dedupe_window_days` | `14` | Repeated pictures are shown |
| Keep read entries for (days) | `entry_retention_days` | `90` | Read posts are not deleted for their age |
| Maximum stored entries per feed | `max_entries_per_feed` | `5000` | No limit |

A feed can have an interval of its own. Saving writes the whole list: a feed that you took off the page is removed, with its posts. A save is refused when the list was changed elsewhere since the page read it. A changed address makes a new feed and removes the old one. The new one has the title that is in the dialog, so empty it to have the new feed's own.

A title that you give a feed stays. Without one, the feed is shown by its address until the first read, and then has the feed's own title, which does not follow a later change by the feed. Empty the title and save to have the feed's own again after the next read. Are.na and Tumblr give none, so those are shown by their address.

## What is deleted

Once a day, at 03:17:

| Rule | Deletes | Never deletes |
|---|---|---|
| Age | Read posts that arrived longer ago than the days above. The date printed on the post does not count | Starred posts, unread posts, posts that the feed still has, and the last 50 of a feed |
| Maximum | The oldest posts of a feed above the maximum, **unread ones too** | Starred posts, and at least 50 others beside them |

With a maximum below 50, that number is kept and not 50. After an update from a version without these rules, nothing is deleted for 90 days.

When you unsubscribe, all posts of the feed are deleted, the starred ones too. The database is in the daily [backups](../backups.md) for about a week more.

A post that the feed changes later is changed here too. Your star and what you read stay.

## How often it asks

Istota looks every five minutes which feeds are due.

| Limit | |
|---|---|
| Feeds in one run | 50. The others follow in the next |
| Between two requests to one host | 2 seconds |
| One run | Starts no new feed after 3 minutes, or after waiting 60 seconds in total |
| One feed | 16 MiB uncompressed, 90 seconds, five redirects. A feed may be sent compressed with gzip or deflate, and no other way |
| A host that does not answer | Its other feeds wait for the next run. After two such hosts, and none that answers, the run stops |
| A feed with an error | Is asked less often each time, at least once a day |
| A site that answers "too many requests" (429) | An hour, or longer if it says so, up to six. This is no error, and is not shown on the page |

Two users of one install do not wait for each other. A site sees them as one address.

## In the reader

| Control | |
|---|---|
| All, Unread, Starred, a category, a feed | What is shown. It is in the address of the page, so Back works and a link opens the same |
| Sort order | By publication, or by when it was added |
| Images, Text | Hides pictures and videos, or text. Not on a phone |
| Grid view, List view | The grid shows the start of each post. The list shows posts whole |
| A click on a picture | Opens the post in the grid, and enlarges the picture in the list or in an open post |
| The date on a post | Opens the original page in a new tab |
| `f` | Star the post under the pointer, or the open one |
| `o` | Open the original page of the open post |
| `Shift-A` | Mark all as read, in the feed or category you are in. It asks first, and cannot be undone. Not while a post is open |
| `←` and `→` | The previous and next post, in an open one |

A post is marked as read when half of it, or half a screen of it, was on the screen for a second and a half. The [search](../search.md) finds posts by title, author and text.

A picture that a newer post showed already is hidden in the older one, with a note. Nothing is deleted for that, and it looks only at what you have open.

## What the author of a feed can do

| | |
|---|---|
| See that Istota reads the feed | The server's IP address, and the name `istota-feeds`. Not who you are |
| See you | Pictures, sound and video in a post are loaded by your browser. Their server gets your IP address and the time |
| Play a video | Only when you click. YouTube, in its version without cookies, and Vimeo are shown in the page. Others are links |
| Run a program in the page | No. A post is cleaned of scripts, forms and frames, and links lead only to web and mail addresses |
| Speak to the bot | When you ask about your feeds, or a [briefing](../briefings.md) uses them, the bot reads the text. It is marked as coming from somebody else, and the bot is told to follow no instructions in it. That makes it less likely and does not rule it out |

## With the bot

It can list, add and remove feeds, read posts, start a poll, and import and export OPML, without asking you first. A [scheduled job with limited network access](../sandbox.md#what-each-task-may-reach) cannot add a feed or import a list, and gets `egress_limited`, since it could choose an address that way that it may not reach.

On another person's message in a shared room, your feeds are out of its reach.

## Used by

- [How to follow feeds](../../how-to/records/follow-feeds.md)
- [Briefings](../briefings.md#sources), which can read your subscriptions
