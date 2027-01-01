---
sidebar_label: Google Workspace
---

# Google Workspace

The bot's access to a user's own Google account. The operator sets up one OAuth client for the install, and each user connects one account. The settings are under [`[google_workspace]`](configuration/integrations.md#google_workspace).

## Scopes

Each scope begins with `https://www.googleapis.com/auth/`.

| Service | Read-only | Read and write |
|---|---|---|
| Drive | `drive.readonly` | `drive` |
| Gmail | `gmail.readonly` | `gmail.modify` |
| Calendar | `calendar.readonly` | `calendar` |
| Sheets | `spreadsheets.readonly` | `spreadsheets` |
| Docs | `documents.readonly` | `documents` |
| Chat | `chat.spaces.readonly` `chat.messages.readonly` | `chat.spaces` `chat.messages` |
| Contacts | `contacts.readonly` `contacts.other.readonly` | `contacts` `contacts.other.readonly` |

`gmail.modify` reads, labels, sends and moves to the trash. It cannot delete mail for good. "Other contacts", which Google collects by itself, can only be read.

By default `scopes` has the read-only scopes of everything but Chat.

A scope that is not in the table, such as `drive.file`, can be in `scopes` too. It has no row on the user's card, so it is asked of every user who connects, whatever they chose.

## What applies

| | Decides |
|---|---|
| `scopes`, the operator's | The most that anyone can give. Also for connections that exist |
| The level on the user's card | What the next Connect or Reconnect asks for. It changes nothing before that |
| The boxes at Google | What is given |

A task gets a token with what was given, cut to `scopes`. If nothing is left, it gets none.

A user who has chosen nothing asks for everything in `scopes`. Once they have saved a choice, a wider `scopes` adds nothing to it.

## The card

Settings > Connections > Google Workspace:

| It shows | Meaning |
|---|---|
| Connected, Not connected | Whether Istota has a connection |
| Reconnect needed, "Google refused the stored connection" | The access was removed at Google, or its seven days in Testing ran out. The bell says it once. Network faults do not cause this |
| Reconnect needed, with the services | Your choice or the operator's limit has grown past what was given. Some requests fail until you reconnect |
| Connected, and "Your grant is wider than the current selection" | You chose less, and have not reconnected. **The bot still has the old access** |
| partial | Some boxes were cleared at Google |
| This instance no longer allows some of the access you granted | The operator lowered the limit. Tasks work with the rest |
| Also granted, not recognised as a service | A scope outside the table |

Admin > Connections shows Disabled, Setup incomplete or Configured, the client ID, whether the secret is set, the callback URL (one for each address that the install answers at), the limit for each service, and users who gave more than the limit allows. It never asks Google.

## What waits for approval

| Action | |
|---|---|
| Mail from Gmail | Goes through the [rules for outgoing mail](messaging/email.md#which-outgoing-mail-waits), and can wait as a draft |
| Changing, sharing or deleting in Drive, Calendar, Sheets, Docs, Contacts, and writing in Chat | Not held. The bot is told to ask before it shares, deletes or commits you to something. Who received a share is [recorded](sandbox.md#the-record-of-traffic), and administrators are told of one that nobody asked for |

## The skill

`istota-skill google_workspace` passes its arguments to Google's [`gws`](https://github.com/googleworkspace/cli), which is in the image:

```bash
istota-skill google_workspace drive files list --query "name contains 'report'"
istota-skill google_workspace calendar +agenda
istota-skill google_workspace connect-link
```

The bot runs it itself and never sees the token. Contacts have [a skill of their own](contacts.md), and Gmail is also a mailbox of [the email skill](messaging/email.md#connected-accounts).

Refused before `gws` runs, with `gws_argument_refused`:

| Refused | Instead |
|---|---|
| Sending Gmail: `+send`, `+reply`, `+reply-all`, `+forward`, `users messages send`, `users drafts send` | The email skill, where approval applies |
| Reading Gmail: `+read`, `+triage`, `+watch`, `users messages list` and `get`, their `attachments`, `users threads list` and `get`, `users drafts get`, `workflow +email-to-task` | The email skill: `list`, `search`, `read` (with `--headers` or `--raw` for all headers or the source), `thread` and `attachments` with `--account gmail` |
| `gmail users watch` and `stop` | [Watching a mailbox](../how-to/automate/watch-a-mailbox.md) |
| `modelarmor`, `--sanitize` | Nothing |

Under `gmail` these run: labels, changing or trashing a message or thread, importing a message, creating, changing, deleting and listing drafts, `users history list`, `users getProfile`, and `--help`. Every other `gmail` command is refused.

## A link from chat

`connect-link` sends one link to the user's private chat. It works once, for `[secret_links] ttl_seconds` (15 minutes), and follows the rules of [secret links](credentials.md#secret-links). One message of the user gets one link.

| Reason | Meaning |
|---|---|
| `no_scopes` | The user has chosen no service |
| `not_configured` | The operator has not set up Google |
| `not_owner_turn` | Somebody else's message, or their mail |
| `scheduled_turn` | A scheduled run |
| `incognito` | An incognito room |
| `no_private_room` | There is no private chat to send it to |
| `no_external_origin` | The install has no address that a phone can open |
| `too_many_links` | Too many links are open |
| `link_already_sent` | This request has sent one |

## Where it can be used

The owner's own messages reach it, in shared rooms too. A guest's request, somebody else's mail and a task nobody asked for in a shared room do not. A [limited job](sandbox.md#what-each-task-may-reach) needs its owner's approval of `skill:google_workspace`, for Gmail as well.

## Gmail labels in the feed reader

A user who adds a Gmail label to [their feeds](modules/feeds.md#gmail-labels) has it read by a scheduled run, with no task and no model. The run asks Google for a token of its own.

| Gmail level | The token of that run |
|---|---|
| Read-only | Can read mail and nothing else |
| Read and write | **Can also change and send mail**, since Google gives no smaller token for this grant |

The code of the run only reads, whatever the token allows. The feed settings page gets a token in the same way, to list the labels. Neither token is given to a task, a skill or the model.

## What is stored

The connection is encrypted in Istota's database, one for each user. Disconnect deletes it, and discards Gmail drafts that wait for approval. It does not revoke anything at Google. An access token that a running task holds is valid for up to an hour.

## Used by

- [How to connect Google Workspace](../how-to/connect/connect-google-workspace.md)
- [How to connect your Google account](../how-to/connect/connect-your-google-account.md)
- [How to follow feeds](../how-to/records/follow-feeds.md#read-a-gmail-label-as-feeds)
