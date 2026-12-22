---
sidebar_label: Servarr
---

# Servarr

The `servarr` skill requests media and shows downloads through the operator's Sonarr (shows), Radarr (films), Lidarr (artists and albums) and Prowlarr (indexers). There is one connection to each app for the whole install. The settings are under [`[servarr]`](configuration/integrations.md#servarr).

It needs Sonarr 4, Radarr 5, Lidarr 2 and Prowlarr 1, or later. An older app is refused with `unsupported_version`.

## What each person may do

| Command | What it does | Who |
|---|---|---|
| `apps` | The connected apps, and what this user may do | requester |
| `status` | Versions and health checks | requester |
| `search` | Looks a title up, and says whether it is there | requester |
| `add` | Requests an item | requester |
| `queue` | Downloads, problems first | requester |
| `why` | The state of one item. `--releases` asks every indexer, which is slow and counts against their limits | requester |
| `search-now` | Has the app search for one item | requester |
| `requests` | What a user has asked for | requester |
| `describe` | Profiles, folders, and the defaults of a request | admin |
| `wanted` | Items still missing, or with `--cutoff` below their quality | admin |
| `indexers` | Prowlarr's indexers. `--test` tests every one | admin |

- An admin is somebody in the [admins file](configuration/index.md#the-admins-file) and may do all of it.
- A requester is somebody in `requesters`. They cannot use `--profile`, `--root`, `--metadata-profile` or `--kind artist` with `add`, and use `search-now` only for their own requests.
- Nobody else may do anything.

In an email thread an admin counts as a requester. A guest's request and a task nobody asked for in a [shared room](shared-rooms.md) can do nothing. A [limited job](sandbox.md#what-each-task-may-reach) needs its owner's approval of `skill:servarr`.

These limits hold where the sandbox and the skill proxy are on, as in every supported install.

## What it changes

| Action | Effect in the app | Asks first |
|---|---|---|
| `add` for a film, show or album | Adds and monitors it, tags it `req-<user>`, and searches unless `--no-search` | No |
| `add` for something there but not monitored | Monitors and tags it, and searches. Its own settings stay | No |
| `add` for something monitored | Nothing. The answer says who asked for it | |
| `add --kind artist` | Adds an artist with all albums, which can be very large | Yes. Refused without `--confirmed`, with the number of albums. Never accepted in an email thread |
| `search-now` | Starts a search | No |

It never deletes anything, changes an app's settings, or picks a release. Subtitles (Bazarr), the download programs, and more than one instance of an app are not supported.

### Shows

`--monitor` takes `all`, `future`, `missing`, `existing`, `firstSeason`, `lastSeason`, `pilot` or `none`. Without it, the operator's default applies, or else `all`. `none` is refused for a show that is there but not monitored, since it would change nothing.

### Albums

- `search --kind album` looks for the title, whoever it is by. `--artist NAME` lists the albums of one artist.
- A new artist is added with only this album monitored. The request waits up to a minute for Lidarr to read the artist. If that takes longer, it answers `artist_refreshing`, and the same request later finishes it.
- For an artist who is there but not monitored, the artist is monitored too. Their other monitored albums are then wanted as well, and the answer says so.
- An album by an artist who was there before has no tag, because the tag belongs to the artist. It is not in `requests`, and a requester cannot use `search-now` for it.

### Downloads and indexers

`queue --problems` shows only what needs attention: a failed or blocked import, a warning, or an import that has waited over an hour. `--mine` shows the user's own requests. An answer that says `truncated` did not read the whole queue. `why` ends with a `hint`.

`indexers` gives each one as `ok`, `disabled_by_user` or `failing` until a time. Indexers behind a Cloudflare check often fail the test.

## The `!arr` command

| Command | |
|---|---|
| `!arr search film\|show\|album TITLE`, or without `search` | Lists up to 8 matches with their ids |
| `!arr add film\|show\|album ID` | Requests by TMDB, TVDB or MusicBrainz id |
| `!arr add film\|show\|album NUMBER` | Requests that match of your last search in this room |
| `!arr add show ID MODE` | With one of the values for `--monitor` |

`movie`, `tv` and `series` work too. For a film or show, a number without a search before it is taken as an id. `add` with a title only searches. The same limits apply as to the bot. The command has 45 seconds.

## Reasons

| Reason | Meaning |
|---|---|
| `not_authorized` | Neither admin nor requester, or not from here |
| `verb_requires_admin`, `flag_requires_admin` | Only for admins |
| `confirmation_not_allowed_here` | `--confirmed` in an email thread |
| `confirmation_required` | A whole artist |
| `not_your_request` | `search-now` for somebody else's item |
| `not_monitored` | `search-now` for an item that is not monitored. Request it first |
| `app_not_configured` | The app is not connected |
| `choice_required` | Several profiles or folders, and no default |
| `stale_default` | The default no longer exists in the app |
| `connection_failed` | No answer. Often a firewall |
| `unauthorized` | The API key is wrong |
| `outcome_unknown` | The connection broke after a change was sent. The answer has a command that shows whether it arrived. Nothing is sent twice |
| `time_budget` | The time ran out. The answer names what was not reached |

Of several apps, each answers for itself. One that is down does not spoil the others.

## Keys and network

The API keys stay with the daemon, which gives them to this skill alone. No task and no user can read them. Requests go only to the configured URLs and follow no redirect. Texts from the apps reach the bot marked as untrusted.

## Used by

- [How to connect Sonarr, Radarr, Lidarr and Prowlarr](../how-to/connect/connect-servarr.md)
- [How to request films, shows and music](../how-to/chat/request-films-shows-and-music.md)
