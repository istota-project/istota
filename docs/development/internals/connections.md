# Connections

This page covers the code behind the connected services: Nextcloud, Google, open sharing, WordPress, the arr apps and the wallet. The user-facing behaviour is in the reference pages [Nextcloud](../../reference/nextcloud.md), [Google Workspace](../../reference/google-workspace.md), [Contacts](../../reference/contacts.md), [Sharing over open protocols](../../reference/sharing.md), [WordPress](../../reference/wordpress.md), [Servarr](../../reference/servarr.md) and [Wallet](../../reference/wallet.md). Those pages carry no source paths, so a change to the code below has to be carried to them by hand. `tests/test_docs_inventories.py` holds some of their tables to the code.

## The Nextcloud client

`src/istota/nextcloud/`:

| Module | Contents |
|---|---|
| `_http.py` | `ocs_request` and `ocs_get/post/put/delete`, `dav_request`, `OcsError`, the OCS status table, path scoping |
| `capabilities.py` | The capabilities probe, the feature map, `--check` |
| `shares.py` | Shares, the link helper, download addresses |
| `users.py` | `whoami`, autocomplete search, groups |
| `dav.py` | PROPFIND, SEARCH, versions, trash, upload and download, favorites, quota |
| `notifications.py` | Notifications and activity reads |
| `compat.py` | The `None`-returning variants for four best-effort daemon paths: user hydration at startup, the check before `ocs_share_folder`, the shared-file organizer's owner lookup and `!search` |

A Nextcloud hiccup must not fail the daemon's start, so those four keep the `None` contract. Only the CLI takes the raising path. Its error envelope is the shape that `scheduler._execute_command_task` detects, so a failed verb fails the task.

**Everything runs as the bot's account.** There is no `--as-user`. Istota holds per-user Nextcloud OAuth tokens, but their key is in the web service only and never reaches a task. The Nextcloud card uses the token from the web process.

**The path prefix.** `dav_prefix` is put before every path on the way out and stripped on the way back, in the request layer. Paths that the skill takes and returns stay logical. The credentials reach the skill as `NC_URL`, `NC_USER`, `NC_PASS` and `NC_DAV_PREFIX`. Only `NC_PASS` is `sensitive`.

**No file verbs.** `read`, `write`, `mkdir`, `rm`, `mv` and `cp` do not exist in the skill, because the workspace already offers them. `upload` and `download` are for large files and files outside the workspace: chunked above a threshold, one `PUT` below it or when the server has no `dav.chunking`.

**Talk from the CLI.** The skill is a one-shot process without the daemon's event loop, so it uses `nextcloud.talk.transient_client(config)`, the one exemption from the rule that no `TalkClient` is built outside the singleton. The transport keeps inbound polling and outbound delivery.

**Searching one conversation.** Unified search's `from` parameter means "the page I am on" and leaves that conversation out. `talk search --token` therefore fetches more than asked for and filters on `attributes.conversation`. A search that filters reads further pages until it has as many results as asked for, at most ten, so a message that is left out does not show as a missing result.

**Link expiry** is computed from UTC, since the server judges it by its own clock. A server ahead of UTC can still take a one-day expiry for the same day.

**`status.json`** is written by the scheduler for a Nextcloud app to read: once a minute it compares, and it writes on a change of the worker or queue counts, otherwise every five minutes.

## Google

`credentials/google_scopes.py` is the one table of services and scopes behind the user's picker, the display of a grant and the reference page. `credentials/google_tokens.access_token_for` is the one way to a token, for the skill, the contacts, the briefing source and Drive.

- A grant is cut to the ceiling when it is stored and again at each refresh, by asking Google for `scope` = grant within ceiling. The scope list travels through the browser, so the server does not rely on it. If Google refuses the narrower token, the row is marked refused and the user is asked to reconnect.
- The connect flow sets `access_type=offline` and `prompt=consent`. Without the second, Google can leave out the refresh token when the user has consented before.
- The token goes to the skill as `GOOGLE_WORKSPACE_CLI_TOKEN`, `sensitive`, so the proxy holds it. `gws` runs with a fresh private config directory outside the sandbox for each call. It keeps Google's API descriptions there and sends the token to the address they name, so the directory must not be writable by a task.
- `modelarmor` and `--sanitize` are refused because Model Armor builds its host from an argument. Gmail's send and read verbs are refused because mail has one gate and one [check on what a task may see](email.md#istotas-own-auth-mail), both in the email skill. What may run under `gmail` is a list, so a verb that a later `gws` adds is refused until it is on it. `users watch` would name a Pub/Sub topic of the caller's choice. All these refusals have to be checked again when the `gws` pin moves.
- A job that answers connected-account mail gets a token with the Gmail scope alone. It is not stored. When Google does not narrow it, the job is refused with `gmail_narrowing_refused`.

The image ships `gws`. For an install outside the image, put the pinned release from [googleworkspace/cli](https://github.com/googleworkspace/cli/releases) on `PATH`. `ISTOTA_SECRET_KEY` encrypts the stored tokens and has nothing to do with the client secret.

## Open sharing

`src/istota/sharing/`: `sources` (the store and its reach), `ics` (feeds and their poll), `events` (Istota's calendar and the feed token), `itip` (invitations and replies), `ocm`, `ocm_routes` and `ocm_files` (Open Cloud Mesh), `feed_routes`. The rules are in `.claude/rules/sharing.md`.

## WordPress

The skill's CLI runs host-side, so every address is checked against the public-address rule and the connection goes to the address that was checked. The credential is resolved over the private channel. The connector plugin is in `integrations/wordpress/istota-connector/`. It registers abilities with the Abilities API and adds no REST route. The zip is built with `git archive` from committed files, `HEAD` by default or the ref given.

`tests/test_wordpress_integration.py` runs against a real site. It is marked `integration` and skipped without `ISTOTA_WP_TEST_URL`, `ISTOTA_WP_TEST_USER` and `ISTOTA_WP_TEST_APP_PASSWORD`. It writes, so point it at a local copy, never at a production site, and revoke the application password afterwards. The module's docstring lists the optional variables.

```bash
uv run pytest -m integration tests/test_wordpress_integration.py -n0 -v
```

## The arr apps

`skills/servarr/access.py` has the tables of who may use which verb and flag. The API keys are in the daemon's environment and are handed to this CLI alone. No manifest declares them, so no credential lookup can list them. Every request goes to the configured URL, with the key in the `X-Api-Key` header. No argument becomes a host or a path segment. The client sends no `DELETE`.

An album is added as Lidarr's own page does it:

1. The search by title uses `search?term=`, because `album/lookup` leaves out albums that the search finds.
2. `POST album` adds it. A new artist goes in the same request, tagged, with `addOptions.monitor: none` and `albumsToMonitor` naming this album.
3. The refresh that follows stores the artist as unmonitored whatever the request said, and undoes a write to `artist/editor` that arrives while it runs. So the add polls `GET command` until `RefreshArtist` has finished, for up to 60 seconds.
4. Then it monitors the artist, with new albums off, and starts the search. Lidarr's Wanted list holds an album only when its artist is monitored too.

A show that is there but unmonitored is tagged first and monitored after, with the season pass. A monitored item answers `already_present`, so with the other order a failure in between could not be finished by the same request.

A run ends 30 seconds before the skill proxy's timeout for `servarr` (300 seconds), so that it can still answer. `!arr` has 45 seconds.

The default suite uses a fake transport built from the apps' API documentation. It proves the shape of the requests and the parsing. After a change to a request body, compare it with a running stack: a film, a show, an album with a new artist and one with an existing artist, an artist, `queue --problems` against the app's Activity page, and `indexers` against Prowlarr's list. Remove what was added in the apps.

## Wallet

`src/istota/wallet/` has cards, policy, purchases, hosts and amounts. The rules are in `.claude/rules/wallet.md`. Amounts are integers in the currency's smallest unit, with the decimals of `wallet/money.py`, which the web page receives as `currency_precision`, so that neither side relies on the browser's own table. A fill releases the card's values over the private credential channel, once for each browse call, and is counted before the browser has checked the page.
