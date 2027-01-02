---
sidebar_label: Feeds
---

# Feeds

What the feed reader can read, how often it asks, and how long it keeps posts. All kinds of feeds are read in one list, with the same categories, stars and search. [About feeds](../../explanation/feeds.md) has the reasons. The module is on for everyone, and each user can turn it off in Settings > Preferences. Each has their own subscriptions. The operator can turn it off for a user with `disabled_modules` in [`[users]`](../configuration/modules-and-users.md).

## Kinds of feeds

| Address | Reads |
|---|---|
| `https://…` or `http://…` | RSS and Atom |
| `tumblr:NAME` | A Tumblr blog, with an API key in the feed settings. Images, text, links and videos |
| `arena:CHANNEL` | An Are.na channel. No key |
| `gmail:LABEL` | The mail under one of your Gmail labels, as one feed or one for each sender. Added [on the Mail card](#mail) or by the bot, not as a subscription |
| `alias:NAME` | The mail to [an address](#addresses) that Istota makes, in the same way |
| `imap:ACCOUNT/FOLDER` | The mail in [a folder of a connected mail account](#mail-account-folders), in the same way |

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

## Mail

The Mail card in the feed settings. Its changes apply at once and are not part of Save. Mail comes from three places:

| | Gmail label | Email address | Mail account folder |
|---|---|---|---|
| Needs | [Google connected](../google-workspace.md) with Gmail at Read-only or more | [Catch-all mode](../messaging/email.md#catch-all-mode) | A [connected account](../messaging/email.md#connected-accounts). Read only is enough |
| First posts | The last 30 days, 100 mails at most | Mail from then on | The last 30 days, 100 mails at most |
| Read | "Check every", 15 minutes by default, from 5 minutes to 7 days | As it arrives, within about six minutes | "Check every", as for a label |
| Sign-in mail, receipts | Skipped and counted | Held for the user | Skipped and counted |
| In the OPML export | Yes | No | No |

**What comes from there becomes readable to every task that can read your feeds.** That includes scheduled jobs and [briefings](../briefings.md#sources) that use them.

| Make feeds | |
|---|---|
| One per sender or mailing list | The default. Told apart by the `List-Id` header, or by the sender's address where there is none. The title is the name of the list, the newsletter or the sender in the first mail, and does not change by itself |
| One for the whole label, address or folder | All mail goes to one feed with its name |

A post is one mail. Attached files are not in it, and each reply in a conversation is a post of its own. The sender is shown where the name differs from the feed's. One read takes 50 mails of a label, an address or a folder, and the rest follow in the next run. A mail that cannot be read is tried three times, then left out and counted.

Skipped or held, by the subject and only where the mail has no `List-Id` header. A notice that a payment was unsuccessful is skipped or held with one too:

| | |
|---|---|
| Sign-in codes, sign-in links and password resets | Unless "Skip sign-in mail" or "Hold sign-in mail" is off. **A task that reads your feeds can then read them** |
| Receipts, invoices and payment notices | Unless "Skip receipts and payment notices" or "Hold receipts and payment notices" is off |

The subject is compared with English phrases. A mail in another language, or one that says it differently, is stored as a post. [Sign-in mail from Istota itself](../messaging/email.md#mail-the-bot-does-not-read) is left out always, whatever the settings, by other marks, also when it is attached to another mail. When those marks cannot be checked, nothing is stored and the read is tried again.

| Action | Effect |
|---|---|
| Edit a label, an address or a folder | A new category also moves the feeds that are still in the old one. A change under "Make feeds" is for later mail: the feeds there are stay with their posts. Only the name of an address can be changed |
| Refresh now | Has a label or a folder read in the next run |
| Remove a label or a folder | Deletes its feeds and all their posts, starred ones too. The mail stays where it is |
| Remove an address | The same, and turns its addresses off for good |
| Edit a feed | Changes its title or category |
| Merge into | Moves the posts to another feed of the same label, address or folder, which keeps its title and category. Stars and what you read stay. It cannot be undone |
| Split | Sends later mail that contains a text to a new feed. The text has 4 characters or more, and capitals do not matter. It is looked for in the subject and the mail. Stored posts stay |
| Remove a feed | Deletes its posts, starred ones too, and leaves out later mail |
| Restore | Gives a removed feed back, empty and with its last title |

A mail is cleaned [as a post is](#in-the-reader), and more is taken out: layout tables and small pictures. So does a first heading that repeats the subject. A Substack newsletter also loses its header, the author's photo, the offers and the buttons, and one that is cut off for readers who do not pay keeps the line that says so. A Semafor briefing loses its masthead, ads, share buttons, offers and footer. Mail sent through Mailchimp, Buttondown or beehiiv loses what stands above the title, the lines about reading it in a browser or getting it from a friend, and the footer with the address. A picture that also opens the feed's earlier posts is taken for a logo and left out. The other pictures are loaded by your browser from the sender's server. The date on the post opens its web version. Without one it opens the mail in Gmail, and for an address or a folder it is no link.

### Gmail labels

| | |
|---|---|
| What is read | Mail under the labels you add, and only labels you made yourself. Mail in the trash or in spam is left out |
| What changes in Gmail | Nothing. No mail is marked as read, moved or deleted |
| After a long pause | Gmail keeps its list of changes for a limited time. After that, Istota looks for the mail that came since its last full read, 500 at most. Older mail that got the label meanwhile is missed |
| A label renamed in Gmail | Goes on working |
| Another Google account | Noticed within a day. The label is looked up by its name, and read from the time of the last read |
| Without a working connection | The labels and posts stay, and nothing new is read |

### Addresses

An address is a random one at the bot's domain, like [an alias](../messaging/email.md#aliases), and is on the Aliases card in Settings > Email with the mark "Feeds". It counts toward `max_aliases_per_user`. Its mail starts no task and gets no answer, and a mail to several feed addresses at once becomes a post of one of them only.

| Held mail | Setting | Notification |
|---|---|---|
| A request to confirm a subscription | Always held | Yes |
| Sign-in mail | "Hold sign-in mail" | Yes |
| Receipts and payment notices | "Hold receipts and payment notices" | No |

A request to confirm is known by its subject, in English only, also with a `List-Id` header. Held mail is stored like other mail to an alias, with the same [limits](../messaging/email.md#aliases): the text goes after 14 days, and above 30 mails an hour it is only counted.

| | |
|---|---|
| Several addresses | "New address" makes another for the same feeds. The old ones go on until you turn them off |
| Turned off | New mail is thrown away, and the feeds and posts stay. Turned on again in Settings > Email, it takes mail from then on |
| Feeds for one address | 200. Mail of a sender after that goes to one feed with the name of the address |
| Mail waiting for the feeds | 500 for one address. Above that it becomes no post, and stays in the bot's mailbox for as long as [mail does there](../messaging/email.md#limits) |
| Catch-all mode turned off | The feeds and posts stay, and later mail becomes no post |

### Mail account folders

| | |
|---|---|
| What is read | One folder of an account you connected, by the name the mail server has for it, such as `INBOX/Newsletters`. Folders in it are not read |
| What changes there | Nothing. The folder is opened for reading only, so no mail is marked as read |
| A folder you renamed or deleted | Reported on the card. Add it again under its new name |
| A server that numbers its mail anew | Istota looks for the mail that came since its last full read, 500 at most |
| A refused sign-in | Tried again, less often each time |
| A server on a private network | Only with a `mail_accounts` grant in [`[private_hosts]`](../configuration/core.md#private_hosts) |
| The account turned off or removed | The feeds and posts stay, and nothing new is read |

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
| A click on a post | Opens it in the grid. In the list only the expand button at its bottom right does |
| A click on a picture | Opens the post in the grid, and enlarges the picture in the list or in an open post |
| The date on a post | Opens the original page in a new tab |
| `f` | Star the post under the pointer, or the open one |
| `o` | Open the original page of the open post |
| `Shift-A` | Mark all as read, in the feed or category you are in. It asks first, and cannot be undone. Not while a post is open |
| `←` and `→` | The previous and next post, in an open one |

Posts of every kind are shown in one look, and the site's own colours, fonts and sizes are left out. Font, size, line spacing and column width are yours to choose in [Settings > Preferences](../web-interface.md#reading-preferences).

A post from a site is cleaned for that:

| | |
|---|---|
| Taken out | Hidden text, tracking pictures and empty blocks |
| Links | One through a redirect leads to its target, where the address names it. Parameters that only count readers go |
| Tables | One that only places things on the page becomes text. One with data stays |
| Emoji sent as pictures | Become the characters |
| A post without markup | Is split into paragraphs at its blank lines |
| Text from right to left | Stays so |

The cleaning applies to posts as they are read from the feed. A stored post that is no longer in its feed stays as it is.

A post is marked as read when half of it, or half a screen of it, was on the screen for a second and a half. It then has a green check at the bottom. The [search](../search.md) finds posts by title, author and text.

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

It can list, add and remove feeds, read posts, start a poll, and import and export OPML, without asking you first. With Gmail labels, addresses and folders of mail accounts it can do the same, and restore, merge and split their feeds. An address it makes counts toward [`alias_mints_per_task`](../configuration/security.md#stored-credentials). It cannot turn the sign-in filter off. A [scheduled job with limited network access](../sandbox.md#what-each-task-may-reach) cannot add a feed or import a list, and gets `egress_limited`, since it could choose an address that way that it may not reach.

On another person's message in a shared room, your feeds are out of its reach.

## Used by

- [How to follow feeds](../../how-to/records/follow-feeds.md)
- [Briefings](../briefings.md#sources), which can read your subscriptions
