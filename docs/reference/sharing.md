---
sidebar_label: Sharing over open protocols
---

# Sharing over open protocols

What a user can share with Istota without the install's own Nextcloud, and what Istota gives back. All of it is on the card "Shared with Istota" in Settings > Connections. The settings are under [`[sharing]`](configuration/integrations.md#sharing).

| What | How | Istota can |
|---|---|---|
| A calendar | Its secret iCal address | Read it |
| Istota's own calendar | Invitations by mail, or a feed | Add, move and cancel its own events |
| A folder or file | A federated share over Open Cloud Mesh | Read it, and write if the share allows |

## Calendars by address

| | |
|---|---|
| Address | `https://` or `webcal://`. Plain HTTP only for a [private host](#private-hosts). Stored encrypted, never shown again |
| Read | Every 15 minutes (`ics_poll_interval`), into a copy that tasks read. When the server fails, the last copy stays |
| Id | `feed:<number>`. Adding the same address again gives the same calendar |
| Limits | 10 for each user (`ics_max_feeds_per_user`), 2 MiB each (`ics_max_bytes`) |
| Writing | Refused, `read_only_calendar` |
| Remove | Deletes the address and the copy |

| Reason at adding | Meaning |
|---|---|
| `invalid_url` | Not an address of this kind |
| `not_a_calendar` | The answer was something else, usually a web page |
| `host_refused` | A private address that is not allowed |
| `too_large`, `too_many_feeds` | Over a limit |
| `redirect_refused`, `connection_failed`, `timeout`, `http_<status>` | The server |
| `bad_encoding` | The server sent the calendar compressed in a way other than gzip or deflate |

## Istota's calendar

Events that tasks make for the user, `--calendar istota`. They are in the user's own briefings too, in the Calendar block. They are saved when the task finishes, at most 10 changes for each run (`events_per_task`). Times are kept in UTC.

| "Send new events by" | |
|---|---|
| Invitation by email, the default | From the bot's address to the first address in the user's profile. A move and a cancellation go out as updates of the same event. If the mail cannot be sent, the bell says so, and it is not sent again |
| The calendar feed only | No mail for events made from then on. Those sent before go on getting their changes by mail |

Without a mail server only the feed is there. A user without an address in the profile gets no invitations, and one notice.

The user's answer to an invitation is recorded when it comes from that address, and [`authserv_id`](configuration/messaging.md) is set, and the mail server confirms the sender (DMARC). Otherwise it is ignored. `istota doctor` warns under `sharing.ics_feeds` when `authserv_id` is missing and somebody uses invitations.

### The feed

`https://<hostname>/istota/calendar/<token>.ics`, with the [public hostname](configuration/core.md#site) of a local install that has one. **There is no sign-in. The address is the key**, and whoever has it reads all events that were not cancelled, past ones too, also those sent as invitations. It is shown once. nginx keeps it out of its log. Reset address and Remove address end the old one at once. One address answers 120 requests an hour.

## Invitations to the bot

A meeting invitation in mail that the organizer sent to the bot's own address is kept for the user and read with `--calendar feed:invitations`. The mail has to be verified, and must neither be [held](messaging/email.md) nor come from an unknown sender. Changes and cancellations by the organizer are applied, for one date of a series too. The bot never answers an invitation. A forwarded one is not kept.

## Folders

`<user id>@<hostname>` is a user's federated address, with the public hostname of a local install that has one. [The operator turns this on](../how-to/operate/turn-on-folder-shares.md).

| | |
|---|---|
| An offer | Waits on the card, under Files > From other servers and in the bell. The bell names neither the folder nor the sender. Nothing in the folder is read before Accept |
| Waiting | 14 days (`pending_days`), at most 20 for each user (`max_pending_per_user`). A lapsed offer is dropped without telling the sender |
| "Not signed" | Anyone could have sent the offer in that server's name |
| "Signed by server" | The server is the one it says. The person is not proven |
| Accept | Opens the folder once. "Let scheduled jobs use it" is off unless ticked. Refused on an install with several users and no sandbox |
| Decline | Tells the sender's server, which removes the share |
| Id | `share:<number>`, usable from the next task |
| What it allows | Decided by the other server, and asked for each time the folder is used |
| Remove | Deletes the access in Istota and tells the sender's server. If that server cannot be reached, the share stays there |
| Ended by the owner | Istota is told, or finds out at the next use, and forgets the folder. The user gets no notice |

Each accepted folder has a credential `ocm_share_<number>` in Settings > Credentials, whose use is set there. Deleting it ends the access at the next use. Its value cannot be edited.

The Files page reads a share and downloads up to 64 MB for each file. The user can always open it there, whatever the credential allows to tasks.

```bash
istota-skill shares list
istota-skill shares ls share:7
istota-skill shares get share:7:receipts/march.pdf --dest FOLDER
istota-skill shares put FILE --to share:7:reports
```

The bot runs these itself. `mkdir`, `move` and `delete` are there too.

| Command | Guard |
|---|---|
| `delete` | Refused without `--confirmed` (`confirmation_required`). The bot is told to add it after the user agreed |
| `put`, `move`, `get` | Do not replace a file without `--overwrite`, which the bot can add by itself |

| Reason | Meaning |
|---|---|
| `source_not_in_scope` | No such share here, or not in reach of this task |
| `read_only_share` | The share allows no writing |
| `share_revoked` | The owner ended it |
| `secret_missing` | The user deleted the credential |
| `secret_not_in_task` | Accepted after the task began |
| `share_not_granted` | The credential does not allow this kind of task |
| `bad_encoding` | The other server sent its answer compressed in a way other than gzip or deflate |

## Offers that are refused

An offer to an address that does not exist is refused, five times a day for one server and 50 for all. After that it looks accepted to the sender and is dropped, with `ocm offer dropped` in the log, so that nobody can find out which users there are. A person who mistypes an address then sees no error. Istota never sends a user's display name to another server.

Istota works on two requests from other servers at a time, and four more can wait. Any beyond that are answered 429, as are those over a rate limit, and the sender has to try again.

## Private hosts

Istota fetches calendars and folders only from public addresses, over HTTPS. The operator can allow one host by its exact name:

```toml
[private_hosts]
"cal.example.internal" = ["sharing"]
```

That host may then be at a private address, and be reached over plain HTTP. See [`[private_hosts]`](configuration/core.md#private_hosts).

## Who can use what

| Who asks | Calendars and folders |
|---|---|
| The user, in a private chat | Yes |
| The user, in a shared room | Yes, when they ask. Everyone sees the answer. The bot is not told there which ones exist |
| A guest, or a task nobody asked for in a shared room | No |
| A scheduled job | Calendars yes. A folder only when its credential allows it, and a [limited job](sandbox.md#what-each-task-may-reach) needs its owner's approval of `skill:shares` too |

Event texts, file names and folder names are other people's words, and reach the bot marked as untrusted. When a user is removed, their calendars, addresses and shares go with them.

## Used by

- [How to share a calendar with Istota](../how-to/connect/share-a-calendar-with-istota.md)
- [How to share a folder from your own cloud](../how-to/connect/share-a-folder-with-istota.md)
- [How to turn on folder shares from other servers](../how-to/operate/turn-on-folder-shares.md)
