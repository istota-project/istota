---
sidebar_label: Nextcloud
---

# Nextcloud

Istota connects to one Nextcloud, as one user of it, the bot's account. What each setting does is under [`[nextcloud]`](configuration/integrations.md#nextcloud). Talk as a message channel is in [Nextcloud Talk](messaging/talk.md).

## What uses it

| | Without a Nextcloud | With one |
|---|---|---|
| Files | On the machine | On the machine, or in the bot's Nextcloud files. See [Storage](stack.md#storage) |
| Chat | Web chat and the other channels | Talk too |
| Calendars | One [CalDAV](configuration/core.md#caldav) server | This Nextcloud, unless `[caldav]` names another |
| Address books | Google only | Those shared with the bot's account |
| Sign-in | By email | By email, or [with Nextcloud](../how-to/operate/set-up-sign-in.md) |

The `nextcloud` skill is offered to tasks only when `[nextcloud] url` is set.

## The Nextcloud card

Settings > Connections, for each user. It uses the user's own Nextcloud sign-in, which no task gets.

| Part | Meaning |
|---|---|
| Connect, Reconnect | Signs in to Nextcloud. In a browser with no Istota session you sign in to Istota first; doing that with Nextcloud makes the connection. Needs `[web] token_storage = "encrypted"`, which setup writes. Without it, people share in the Nextcloud apps |
| Calendars, Address books | Each one that the user owns: No access, Read-only, or Read and write. Save applies it. Those that others shared with the user, the birthday calendar and the system address book are not listed |
| "Above this instance's limit" | The share is wider than [`[nextcloud.sharing]`](configuration/integrations.md#nextcloudsharing) allows. It works as it is, and can only be lowered |
| "Nextcloud did not apply this change" | Istota read the share again and it had not changed, for example because sharing is off there |
| Disconnect, keep sharing | Istota forgets the sign-in. The shares stay, and tasks can go on reading them |
| Disconnect and stop sharing | Removes the shares first, then the sign-in. If one cannot be removed, the sign-in stays |

The shares are Nextcloud's own. One made or removed in a Nextcloud app shows on the card when it loads again. A share to a group that the bot is in is neither shown nor removed.

Calendars are not on the card when tasks read them through another account: `[caldav] url` is set, or `[caldav] username` is not the bot's.

## The skill

```bash
istota-skill nextcloud capabilities [--raw] [--check a,b]
istota-skill nextcloud user     whoami|search|get|groups
istota-skill nextcloud group    list|members
istota-skill nextcloud share    link|list|get|create|update|revoke|delete|search
istota-skill nextcloud files    stat|list|search|upload|download|versions|restore-version|trash|favorite|quota
istota-skill nextcloud talk     rooms|room|create|rename|describe|invite|participants|read|send|share-file|mentions|search|leave|delete
istota-skill nextcloud notify   list|get|dismiss|dismiss-all
istota-skill nextcloud activity list
```

The bot runs these itself. Every answer is JSON, and `--help` on a group lists its options. Ordinary files are not read or written this way. Tasks have them in the workspace.

With files on the machine, `share create`, `share link` and the `files` commands that take a path refuse with `not_in_nextcloud`, since that path is not in Nextcloud. `talk share-file` then posts a copy, which later changes to the file do not reach.

## What asks first

| Action | |
|---|---|
| `talk delete`, `files trash empty`, `share revoke --path` | Refused until the bot repeats them with `--confirmed`. The bot is told to do that only after the user agreed |
| Creating a share or a link | The bot is told to ask first. Nothing enforces it. Exceptions are a share with the user who asked, and a link that the user asked for |
| Adding somebody to a conversation | A task can add only its own user. Others are refused |
| `share update`, `share delete`, `share revoke` by id | Done at once |

## Links

`share link` makes a public link. **Anyone who has the link can open the file, without an account, until it expires or is revoked.** It serves the file as it is now, not a copy.

| | |
|---|---|
| Expiry | After `share_default_expire_days` (14), or `--days`. `--days 0` sets none, unless the server demands one. A longer time than the server allows is cut, and the answer says so. The day is counted in UTC |
| Password | `--password` or `--password-generate`. None otherwise, unless the server demands one |
| Address | `url` opens a page, `download_url` the file. For a shared folder, `--file NAME` names one file in it |
| Withdraw | `share revoke` by id, by `--token`, or for a whole path. The link stops working at once. What was downloaded stays |

Nextcloud allows an account 20 new shares in 10 minutes. After that it answers 429, and the answer names the wait.

## What a task can reach

The bot's account sees what every user has shared with it. A task sees less:

| Commands | From a task | Refusal |
|---|---|---|
| `files`, `share create`, `share link` | Paths in the user's own files. An admin's task is not limited to them. With `--type talk`, only the conversations that `talk share-file` can post to, an admin's task included | an error that names the path |
| `share list`, `get`, `update`, `revoke`, `delete` | Shares that the bot made of files in the user's own folder. An admin's, all, with those others shared with the bot (`--shared-with-me`) | `not_your_share` |
| `files trash` | Admins only, since the bin holds what every user deleted | `admin_only` |
| `talk rooms`, `room`, `participants`, `mentions`, `read`, `search` | The conversation the task was asked in, and those the user is a member of in Istota | `not_your_conversation` |
| `talk send`, `talk share-file`, `share create --type talk` | The conversation the task was asked in, and those that nobody but the user and the bot is in | `shared_room`, or `audience_unavailable` when the members cannot be read |
| `talk rename`, `describe`, `invite`, `leave`, `delete` | Conversations that nobody but the user and the bot is in | the same two |
| `notify`, `activity` | Talk entries of those conversations and file entries of the user's own files. The rest for admins only | `not_your_notification` |

Membership is as Istota last saw it. A conversation that the user hid, or was added to a moment ago, is refused until they write there again.

**In a conversation where the bot is [switched off](../how-to/chat/switch-istota-off-in-a-room.md)**, `talk read` and `search --token` refuse with `room_switched_off`, also from a task that was already running there. A `search` without `--token` and `notify list` leave its messages out, and so does `!search`. Both searches say so. `talk rooms`, `room` and `participants` still answer, since they return no messages. Switching the bot on again lifts the refusal.

**One-use links are for you, not for the bot.** You use them in Talk as usual. In what a task reads back:

| Command | The [secret link](credentials.md#secret-links), [held mail](messaging/email.md#held-drafts) and [job approval](../how-to/automate/give-a-job-network-access.md) messages |
|---|---|
| `talk read`, `notify` | A fixed text stands in their place, such as "the job approval notice" |
| `talk search` | They are left out |

In any other message, `talk read` and `notify` take the token out of the address of a one-use Istota page, and `talk search` leaves the message out. Other links stay whole.

Run by an operator in a shell, the Talk, notification and activity commands do not limit whose entries they show. Tokens of one-use links are taken out there too.

`notify list` and `activity list` return 25 entries unless told otherwise. `notify list` looks only at the newest 25 of the account, so on a busy install it can leave out older ones of the user. Istota does not send Nextcloud notifications.

Text from Nextcloud, such as messages and names, reaches the bot marked as untrusted.

## Checking the server

```bash
sudo istota nextcloud capabilities
sudo istota nextcloud capabilities --check sharing.public,talk
```

`--check` exits 1 when one of the names is missing on the server.

| Name | Meaning |
|---|---|
| `sharing`, `sharing.api` | Sharing is there, and its API is on |
| `sharing.public` | Public links are allowed |
| `sharing.public.password_enforced` | Links need a password |
| `sharing.public.expire_date`, `sharing.public.expire_date_enforced` | Links can expire, and have to |
| `sharing.resharing`, `sharing.federation`, `sharing.email` | Resharing, shares to other servers, shares by mail |
| `talk` | Talk is installed |
| `notifications`, `activity` | Those apps are installed |
| `files.versioning`, `files.undelete` | File versions, the trash bin |
| `dav.chunking` | Large uploads in parts |

## Errors

```json
{"status": "error", "error": "...", "http_status": 200, "ocs_status": 997, "endpoint": "/cloud/users/alice"}
```

`ocs_status` 997 on a user or group command usually means that the server wants admin rights for it. The bot's account needs none for what Istota does. `user search` works without them.

## The status file

At the top of the bot's Nextcloud files the daemon keeps `status.json`: the bot's name and version, its start time, the numbers of its workers and queued tasks, and `updated_at`. It is written when the numbers change, checked once a minute, and otherwise every five minutes. A reader should take the bot for stopped only when `updated_at` is clearly older than five minutes.

## Used by

- [How to connect a Nextcloud](../how-to/connect/connect-nextcloud.md)
- [How to share a calendar with Istota](../how-to/connect/share-a-calendar-with-istota.md)
- [How to connect your contacts](../how-to/connect/connect-contacts.md)
