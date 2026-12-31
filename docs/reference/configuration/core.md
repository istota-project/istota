---
sidebar_label: Core
---

# Core settings

The top level of `config.toml`, and the tables that belong to no single channel or module: logging, the public name, the web app, languages, relics, private hosts, the browser, the VPN, calendars and experimental features. [`config.toml`](index.md) lists every table and says how the file is read.

## Top-level settings

| Setting | Default | Description |
|---|---|---|
| `bot_name` | `"Istota"` | The name used in chat, email and folder names. In folder names it is reduced to lower-case ASCII letters, digits, `_` and `-`, with spaces turned into `_`, and to `istota` if nothing is left |
| `emissaries_enabled` | `true` | Include `emissaries.md`, the constitutional principles, in the system prompt |
| `worldview_enabled` | `true` | Include `worldview.md` in the system prompt, between the emissaries and the persona. See [why there is one](../../explanation/persona-and-emissaries.md#the-worldview) |
| `db_path` | `"data/istota.db"` | The SQLite database. On the stack, `/data/db/istota.db` |
| `module_data_dir` | unset | Root of the per-user module databases (feeds, health, location, money). Unset means `{db_path.parent}/modules`. It must be on local disk. A path under `workspace_mount_path` is refused when a module opens its database. The files users see, such as health uploads, ledgers and feed exports, stay in the workspace |
| `workspace_path` | unset | Root of the bot's file tree. Unset means `workspace_mount_path`. One of the two is required when `[nextcloud] url` is set, and the config does not load without it. On the stack it is `/data/workspace` for a local workspace and `/mnt/shared` for a mounted one, written by `istota setup`. [How to move to a local workspace](../../how-to/install/move-to-a-local-workspace.md) changes it |
| `workspace_mount_path` | unset | The mountpoint the workspace is on, when it is on one: the rclone mount of the bot's Nextcloud files, or a host folder shared into a VM. `istota doctor` and the backups check that it is mounted. With `[nextcloud] url`, set means the workspace is the bot's Nextcloud files, and unset means it is a plain local directory; Talk and the `nextcloud` skill work either way. On the stack, `istota setup` writes `/mnt/shared` for `--workspace mount` and `--storage host-folder`, and it has to agree with `STORAGE` in `host.env`: the daemon refuses to start on a mount of another kind. The old name `nextcloud_mount_path` is read with a warning. Both names set to different paths fail the load |
| `skills_dir` | `"config/skills"` | The operator's own skills and overrides |
| `disabled_skills` | `[]` | Skills switched off for the whole install |
| `temp_dir` | `"/tmp/istota"` | Working files of tasks |
| `max_memory_chars` | `0` | Cap on the characters of memory in one prompt, applied after the most relevant memory has been picked. `0` is unlimited |
| `max_knowledge_facts` | `50` | How many facts go into one prompt. [Lasting facts about the user](../memory.md#which-facts-are-loaded) are always loaded, and at least half this number is kept for facts that match the request. `0` is unlimited |
| `model` | `""` | Retired. Moved to `[brain.claude_code] model` when the file is loaded, with a warning. It never reaches the native brain |
| `effort` | `""` | Retired, and moved to `[brain.claude_code] effort` the same way |

## `[logging]`

| Setting | Default | Description |
|---|---|---|
| `level` | `"INFO"` | `INFO` or `DEBUG` |
| `output` | `"console"` | `console`, `file` or `both` |
| `file` | `""` | Path of the log file. On the stack, a config with no `file` key logs to `/data/logs/istota.log`, and an `output` of `console` becomes `both`. `file = ""` opts out |
| `rotate` | `true` | Rotate the log file |
| `max_size_mb` | `10` | Size at which it rotates |
| `backup_count` | `5` | Rotated files kept |

## `[site]`

| Setting | Default | Description |
|---|---|---|
| `hostname` | `""` | The public DNS name, with the port when it is not 443 (`istota.example.com:8443`). Used for the OAuth2 redirect, the origin check, webhook addresses and links. `localhost:<port>` is a local install, [described below](#a-local-install) |
| `public_hostname` | `""` | A second name for an install whose `hostname` is `localhost:<port>`, answered over HTTPS on port 443 through a tunnel or a proxy on the same machine. A DNS name of two labels or more, without a scheme, port, path or wildcard; an international name in its `xn--` form. Links, webhook addresses, the calendar feed and federated addresses then use it. Any other value, or one beside a `hostname` that is not local, stops the config from loading |
| `tunnel` | `""` | `"cloudflare"`: the stack runs a [Cloudflare tunnel](../stack.md#the-tunnel-container) for `public_hostname`. Empty: nothing does, and a front of your own is expected. Another value, or one without `public_hostname`, is ignored with a warning |

The origin check compares scheme, name and port. While `hostname` is empty, a location device cannot be added: creating its token answers 409. SMS and one-use links need it too.

On the stack, `istota setup --hostname` writes it. In `direct` and `proxied` ingress its name must equal `DOMAIN` in `host.env`, which has no port, or the daemon refuses to start. `istota-stack setup --force` changes both. The local VM writes `localhost:<port>`.

[`istota-stack public-address`](../cli/istota-stack.md#the-public-address) writes `public_hostname` and `tunnel`. The stack refuses to start with `public_hostname` under any ingress but `local`, and Open Cloud Mesh refuses one that is the host of `[nextcloud] url`. The web app answers at both names. Each has its own sessions, and a page at one cannot post to the other.

A task's web tools do not open the install itself. The browser and `WebFetch` refuse `hostname` and `public_hostname` on any port, and at every redirect. A name with letters outside ASCII is compared in its `xn--` form; write one that contains `ß` in that form yourself. The rule is for the exact name, so a subdomain or a sibling name is open like any other site. A Nextcloud or a [static site](../../how-to/operate/set-up-ingress-and-tls.md#serve-your-own-site-at-the-root) on the same name is refused with it. A grant in [`[private_hosts]`](#private_hosts) or an approval on a job's page does not open the name.

`enabled` and `base_path` are retired and ignored with a warning. Istota serves no directory that a task can write.

### A local install

An install whose `hostname` is `localhost:<port>` answers at `http://127.0.0.1:<port>` as well. No setting names that address.

| What | Which address |
|---|---|
| Links, one-use links, the calendar feed, and what `istota-stack` prints and opens | `public_hostname` if there is one, else `127.0.0.1` |
| Sessions | One for each address. Signing in at `localhost` does not sign you in at `127.0.0.1` |
| Posts from a page | Only to the address that the page is at |
| Nextcloud sign-in | The one in `oauth2_redirect_uri`, else `localhost`. A browser at the other of the two is sent there first |
| Google Workspace | The address the browser is at, so each is registered as a redirect URI |
| Any other port, and `[::1]` | Not accepted by the origin check |

Istota uses `127.0.0.1` because `localhost` can also mean the IPv6 address `::1`, where the install does not listen and another program can.

## `[web]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on the web app |
| `port` | `8766` | Its port |
| `auth` | `["nextcloud"]` | Sign-in methods, [below](#sign-in-methods). A single string is accepted. An unknown name is dropped with a warning. `ISTOTA_WEB_AUTH`, comma-separated, overrides it |
| `session_secret_key` | `""` | Key that sessions are signed with. `ISTOTA_WEB_SESSION_SECRET_KEY` overrides it |
| `trusted_proxy_hops` | `0` | Trusted proxies in front of the web app. It picks the client address out of `X-Forwarded-For` for `auth_throttle_max_ip`. Safe only when the web app cannot be reached around those proxies. Leave out the front of `[site] public_hostname`: it is counted by itself, unless this is `0` |
| `token_storage` | `"ephemeral"` | Where users' Nextcloud tokens are kept. `"ephemeral"`: in the session only. `"encrypted"`: in the database, which posting to Talk as the user and syncing read state to Talk need. A Nextcloud OAuth token gives full access to the account. `"encrypted"` needs `ISTOTA_WEB_TOKEN_KEY`, at least 32 characters, in the web process only. Any other value is read as `"ephemeral"` with a warning. `istota setup` writes `"encrypted"` on the stack, whose entrypoint makes the key in `/data/.web_token_key`. `ISTOTA_WEB_TOKEN_STORAGE` overrides it |
| `oauth2_provider` | `""` | Public URL of the Nextcloud users sign in at, with no trailing slash |
| `oauth2_client_id` | `""` | The Nextcloud OAuth 2.0 client's id |
| `oauth2_client_secret` | `""` | Its secret. `ISTOTA_WEB_OAUTH2_CLIENT_SECRET` overrides it |
| `oauth2_token_endpoint` | `""` | Token URL for server-to-server requests, when it differs from the public one |
| `oauth2_userinfo_endpoint` | `""` | The same for the user information URL |
| `oauth2_redirect_uri` | `""` | Redirect URI. Empty uses `public_hostname` when the browser is at it, else `[site] hostname`. One on either of those two gives way to the other when the browser is there. On a [local install](#a-local-install) it can name `127.0.0.1` in place of `localhost` |
| `auth_enrol_ttl_hours` | `168` | Lifetime of an enrolment link |
| `auth_reset_ttl_hours` | `1` | Lifetime of a password reset link |
| `auth_step_up_ttl_minutes` | `10` | Lifetime of a confirmation for a sensitive action: an emailed code, or the account password for admin actions and wherever mail is not set up |
| `auth_session_max_days` | `30` | Days from a sign-in to the next one, however often the session is used. Seven days without use end a session sooner; those are fixed |
| `auth_sign_in_code_ttl_minutes` | `10` | Lifetime of an emailed sign-in code. A code works only in the browser that asked for it |
| `auth_min_password_length` | `12` | Shortest password. A value under 8 counts as 8. With a value above 128 no password can be set. A password from a short list of common ones is refused at any length |
| `auth_new_browser_code` | `false` | After the right password, ask for an emailed code in a browser that the user has not signed in from. Without mail set up it has no effect, and the password is enough. Where mail is set up and does not arrive, `istota auth sign-in-code` prints the code |
| `auth_throttle_window_seconds` | `900` | Window for the two limits below |
| `auth_throttle_max_email` | `10` | Password attempts and code requests per email address in the window. Requests for a password reset link have the same limit, counted apart. A browser that the user has signed in from counts under a separate limit of the same size, one for each user |
| `auth_throttle_max_ip` | `30` | The same per client address. All of an IPv6 /64 network counts as one address. Not applied while `trusted_proxy_hops` is `0`, since no client address is read, nor to a browser that the user has signed in from |
| `auth_mail_link_max_email` | `3` | Reset links and sign-in codes mailed to one address per hour, together. As many again for requests from browsers that the user has signed in from |
| `auth_step_up_mail_max` | `20` | Confirmation codes mailed to one signed-in user per hour, counted apart from the row above |
| `max_avatar_kb` | `4096` | Largest profile picture upload, in KB. `0` turns uploads off for users and admins (503); stored pictures are still served and `istota bot-icon set` still works |
| `avatar_import_from_nextcloud` | `true` | Import the profile pictures users set in Nextcloud, every `[scheduler] avatar_import_interval`. A picture Nextcloud generated is not imported. No effect with local storage |

The four lifetimes, `auth_session_max_days`, `auth_throttle_max_email`, `auth_throttle_max_ip`, `auth_mail_link_max_email` and `auth_step_up_mail_max` must be at least 1. A `0` is refused with a warning and the default kept. It never means unlimited.

### Sign-in methods

| Method | Signs in with |
|---|---|
| `"nextcloud"` | OAuth2 against Nextcloud |
| `"email"` | An email identity, with a password or an emailed code. Identities are managed with [`istota auth`](../cli/istota.md#web-login-identities). Codes work without passwords once SMTP is set up |
| `"local_code"` | The Mac app's one-use codes from `istota web login-code`. Needs `[site] hostname = "localhost:<port>"`, or the config does not load. The web app then answers only at `localhost` and `127.0.0.1` on that port, and at `[site] public_hostname`, where these codes are refused. The stack refuses it under any ingress but `local` |
| `"none"` | Nothing. It must be the only method, and only `istota serve` on the loopback address accepts it; the stack and a direct uvicorn refuse it. It answers only at `localhost`, `127.0.0.1` and `[::1]` on the port `serve` bound, and accepts a POST only from that origin or the Vite dev server on port 5173. A public proxy in front of it gives everyone access |

`istota setup` writes `"nextcloud"` when it is given `--oauth-client-id`, and `"email"` unless `--no-email-login`. [How to move sign-in to email](../../how-to/operate/move-sign-in-to-email.md) has the safe order for replacing one with the other.

### `[web.chat]`

Limits and timing of web chat. Chat itself is on whenever the web app is.

| Setting | Default | Description |
|---|---|---|
| `max_prompt_chars` | `32000` | Longest message accepted |
| `max_attachment_mb` | `25` | Largest attachment. nginx's own limit on the stack is higher ([upload limits](../stack.md#upload-limits)) |
| `attachment_extensions` | `["pdf", "png", "jpg", "jpeg", "heic", "webp", "gif", "txt", "md", "csv", "wav", "mp3", "m4a", "ogg", "webm", "weba", "docx", "xlsx"]` | File types accepted. A list with `webm` also admits `weba`, the name some browsers give a voice recording |
| `rate_limit_messages` | `30` | Messages one user may send in the window below |
| `rate_limit_window_seconds` | `300` | That window |
| `sse_poll_interval_ms` | `200` | How often the server reads new events of a running task for its stream |
| `client_poll_interval_ms` | `1500` | How often the browser asks when it has no stream |
| `talk_read_sync_interval` | `60` | Seconds between reads of Talk's read state. `0` turns the sync off |
| `room_stream_poll_interval_ms` | `1000` | How often the server reads new messages for the room stream, the one connection per open tab that carries all of a user's rooms |
| `room_stream_keepalive_seconds` | `20` | Seconds between the comment frames that keep an idle stream open through a proxy |
| `room_stream_max_batch` | `500` | Messages behind which the browser is told to reload instead of being sent each one |
| `room_stream_max_bytes` | `2000000` | The same limit in bytes |
| `room_stream_room_check_seconds` | `10` | Seconds between checks for changed rooms on each connection. `0` turns them off |

### `[web.map]`

The background tiles of the location maps. The browser fetches them from the provider, so the provider sees which areas are viewed.

| Setting | Default | Description |
|---|---|---|
| `provider` | `"openfreemap"` | `openfreemap`, `carto`, `osm` or `custom` |
| `api_key` | `""` | CARTO's key, free from <https://carto.com/basemaps/apikey/>. It is part of every tile address, so each browser that loads a map has it. It is not a secret |
| `dark_style` | `""` | For `custom`, a MapLibre style URL |
| `light_style` | `""` | For `custom`, the same for the light theme. One URL covers both themes |
| `attribution` | `""` | For `custom`, the attribution line, shown beside the one the style carries. Text and `<a>` links to `http` and `https` addresses; other markup is left out |

| Provider | Needs | Tiles |
|---|---|---|
| `openfreemap` | Nothing | OpenStreetMap vector tiles, dark and light |
| `carto` | `api_key` | Raster tiles, dark and light. CARTO is retiring this service |
| `osm` | Nothing | Light raster tiles only. OpenStreetMap's tile policy discourages use by applications |
| `custom` | A style URL | Your own |

An unknown provider, `carto` with no key, and `custom` with no `http(s)` URL all fall back to `openfreemap`. `istota doctor --only web.basemap` says which provider is in use and why; it makes no request, so it cannot tell a wrong CARTO key from a right one.

A user may store a CARTO key of their own in the Location settings. That user's maps then come from CARTO whatever `provider` says.

### `[web.workspace]`

| Setting | Default | Description |
|---|---|---|
| `max_upload_mb` | `100` | Largest file one upload in Files may carry. Above 100, raise nginx's own limit on the stack too ([upload limits](../stack.md#upload-limits)) |

## `[i18n]`

The language of Istota's own fixed messages: held-mail notices and their replies, the `/secret` pages and link messages. Each user picks one in Settings. A model translates the English text in the background, and a message goes out in English until its translation has passed the checks. See [languages](../languages.md).

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Off: everyone reads English, the field in Settings is hidden and nothing is translated. Stored translations are kept |
| `languages` | `["en", "cs", "de", "es", "fr", "it", "nl", "pl", "pt", "sv", "uk"]` | Tags a user may choose. `en` is always offered. A tag that cannot be parsed fails the load |
| `model` | `"general"` | Alias or model that translates |
| `check_model` | `"classifier"` | Alias or model that judges the back-translation of safety messages |
| `timeout_seconds` | `120` | Seconds for one translator call, at least 5 |
| `batch_size` | `20` | Messages in one call, 1 to 50 |
| `max_strings_per_hour` | `500` | Messages translated per hour. `0` stops new translation |

## `[relics]`

Relics are pages, documents, dashboards and small apps Istota makes for a user, each one HTML file served from the install's own address. Only the person who asked for one can open it, signed in or in a browser they [let in](../credentials.md#a-link-that-opens-a-relic), until they [share it](../../how-to/chat/make-a-small-app.md#share-it-with-other-people) with other users, with groups or by a [public link](../credentials.md#a-link-that-shares-a-relic). [How to make a page or a small app](../../how-to/chat/make-a-small-app.md) shows how they are used.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Off: no relic opens and none is made. Those already there are kept. Relics goes from the sidebar of Files too |
| `max_per_user` | `50` | Relics one user can have. Saving an existing one again is never refused for this |

The rest is fixed:

| | |
|---|---|
| File | One HTML file in UTF-8, at most 10 MB, with its styles, scripts, pictures and fonts inside it |
| Refused when saved | A page that loads something from elsewhere, and one that openly uses WebRTC, WebTransport or a connection hint such as `preconnect`. A script that hides such a use is not found. A page that takes longer than 15 seconds to check is refused too |
| Saved entries | At most 1 MB and 500 keys for each relic, the same on every device of the owner. Where the owner chose "Used together", the people it is shared with use the same ones, within the same limit. Anybody else it opens for has as much in their own browser |
| Not available | Other hosts, the microphone, the camera, downloads, use without a connection |
| Can send out what it holds | Not in a current Chrome or Edge. In Safari, in Firefox and in every browser on an iPhone or iPad, code in the page could |
| Browser | One that sends `Sec-Fetch-Dest`, over HTTPS or at `localhost`. Any other is shown a page that says it cannot open the relic |
| Devices | 10 for each relic |
| Share | One for each relic, for 7 days, 30 days or until it is stopped: with up to 50 people and groups, by a public link, or both. All of them get the same version |
| Openings of a public link | About 300 an hour for the link, and 150 an hour from one address. Past that, "Too many people are opening this" |
| Backup | The titles, saved entries, devices and links are in the database and its snapshots. The HTML files are not. After a restore onto a new machine, Files > Relics shows each one as missing until it is saved again, and one shared as "This version" opens for nobody else until it is shared again |

Relics are made on the user's own turn or in their own scheduled job. A guest, somebody else's mail, a job with [Public access](../../how-to/automate/give-a-job-network-access.md#let-it-read-the-open-web) and an incognito room cannot make one, and neither can a text message, unless the user [added `relics`](../messaging/sms.md#what-a-text-can-reach) to what texts may reach.

## `[private_hosts]`

Hosts that parts of Istota may reach on a private, loopback or reserved address. Every other address must be public. Each key is a host, and its value lists the parts, called consumers, that the grant is for:

```toml
[private_hosts]
"wiki.example.internal" = ["browser"]
"rss.example.internal" = ["browser", "feeds"]
"*.lab.example.com" = ["feeds", "wordpress"]
"10.0.0.5" = ["servarr"]
```

A grant reaches only the consumers it names, and lets a different thing happen for each:

| Consumer | Who chooses the address | What a grant allows |
|---|---|---|
| `browser` | The model, and any page it loads | Chrome reaches the host through its proxy, and on a VM the firewall opens the addresses it resolves to, refreshed every five minutes. Loopback, the VM's own address and [Istota's own names](#site) stay refused. A change restarts the stack |
| `wordpress` | The user who connects a site | The [`wordpress` skill](../wordpress.md) sends that site's credentials to the host. HTTPS is still required |
| `mail_accounts` | The user who types a server name | The daemon sends that user's mail password to the host. [Certificates are still verified](../../how-to/connect/set-up-the-bot-mailbox.md) |
| `sharing` | A user who adds a calendar feed, or the server a share names | The daemon [fetches from the host](../sharing.md), over plain HTTP too. A redirect may reach a private address only on the same listed host |
| `servarr` | The operator, in `[servarr.apps.*]` | The [`servarr` skill](../servarr.md) sends the app's API key to the host, over plain HTTP too |
| `feeds` | A user, or a task through `feeds add` | The poller [fetches from the host](../modules/feeds.md) on a timer. Plain HTTP is allowed to any feed, listed or not. Each redirect is checked again |
| `heartbeat` | The author of `HEARTBEAT.md`, which a task can write | A [`url-health` check](../files/heartbeat-md.md#url-health) fetches from the host, from the daemon's network. Here a public host needs a grant too, and so does every redirect |
| `egress` | A job's owner, on the job's page | The owner may grant that job `<host>:<port>`, at any port, and a [limited job](../sandbox.md#what-each-task-may-reach) may then reach it from its shell. Nothing opens until a job is granted it, and only for that job |
| `ntfy` | The user who enters an ntfy server in Settings > Connections | The daemon [sends that user's pushes](messaging.md#ntfy-push-notifications) to the host, with the token or password they entered. Plain HTTP is allowed to any server, listed or not |
| `bookmarks` | The user who enters a Karakeep address there | The [`bookmarks` skill](../skills.md) sends that user's API key to the host. Plain HTTP is allowed to any server, listed or not |
| `developer` | The user who connects their own Git account there | That user's tasks reach the host from their shell, with the account's access token. HTTPS is still required. The two addresses in [`[developer]`](integrations.md#developer) need no grant, each on its own port |

- A key is a host name or an IP address, matched exactly, or a [wildcard](#wildcards). Case and a trailing dot are ignored. A key with a scheme, port or path matches nothing, and the load warns about it.
- A name with letters outside ASCII is written in its punycode form (`xn--…`), here and in the address of the site.
- A host name with a dot must be quoted. TOML reads `wiki.internal = ["browser"]` as a nested table, which is discarded and grants nothing.
- Each host has one line. A second line for the same host is a TOML error.
- A host with `[]` grants nothing. An unknown consumer is discarded and the others on the line still apply. `istota apply` and Admin > Configuration refuse the change.

Admin > Configuration shows the table as `private_hosts` under General, written as TOML with the `[private_hosts]` line included. An edit there needs the typed confirmation.

This table does not affect [`[security.network] extra_hosts`](security.md#securitynetwork), which opens a host to every task's shell.

### Wildcards

`"*.lab.example.com"` grants every name below `lab.example.com`, at any depth: `wiki.lab.example.com` and `a.b.lab.example.com`. It does not grant `lab.example.com` itself, which needs its own line.

- The asterisk stands alone at the start, and at least two labels follow it. `"*"` and `"*.com"` grant nothing, and the load warns about them.
- Use a wildcard only for a domain whose DNS you control. Whoever can add a name below it can point that name at any private address, and Istota then connects there.
- `heartbeat`, `egress` and `developer` take exact names only. A task writes the host that the first two reach, and a `developer` grant opens the host to a task's shell. A wildcard that names one of them is discarded for it and kept for the others.
- `browser` needs the address of each server too. Chrome's proxy reads the wildcard, but the firewall outside it opens only addresses. A wildcard with neither an IPv4 address nor a name below it granted to `browser` logs a warning.

```toml
[private_hosts]
"*.lab.example.com" = ["browser"]
"10.0.0.5" = ["browser"]
```

### Old keys

`private_hosts` under `[browser]`, `[wordpress]`, `[mail_accounts]`, `[sharing]`, `[servarr]` and `[feeds]` is still read, and a later release removes it. Its hosts are added to the table for that consumer, and each non-empty one logs a warning that says what to write.

- Any edit to the table in Admin > Configuration moves every old key into it in the same change. The raw editor moves nothing. No web edit may add to an old key, and a history entry that holds one cannot be restored until the key has been moved.
- A move can leave an empty section header, such as `[feeds]`, which has no effect.
- A release from before the table refuses every private host in it. After going back to one, the old keys are needed again. A change made in Admin > Configuration keeps the old file as `config.toml.bak.<timestamp>`. After an edit by hand or a settings plan, you put them back yourself, so keep a copy.

## `[browser]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on browsing through the [browser container](../stack.md#the-browser-container) |
| `api_url` | `"http://localhost:9223"` | The container's API |
| `vnc_url` | `""` | Address of the noVNC page, from which each live browser's viewer link is built. Tasks get it as `BROWSER_VNC_URL`. The page lists live user ids to anyone who can reach it, so it is for operators only ([console and API access](../stack.md#console-and-api-access)). The console in Admin > Browsers does not need it |

An internal site for Chrome is a `browser` grant in [`[private_hosts]`](#private_hosts).

## `[vpn]`

A WireGuard VPN for reading web pages. What `uses` names reaches the hosts listed here, or every host with `all_sites`, through it, and every other host directly. Mail, chat, models and all other services never use it. When the VPN fails, reads of its hosts fail too, until it is back or [suspended](../cli/istota-stack.md#the-vpn-for-web-reads). While it is suspended, they do what `when_down` says.

```toml
[vpn]
enabled = true
provider = "mullvad"
hosts = ["example.com"]
countries = ["Poland"]
address = "10.64.0.2/32"
```

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Use the VPN. Only `true` without quotes turns it on. The other settings are kept while it is off |
| `provider` | `""` | `"airvpn"`, `"fastestvpn"`, `"ivpn"`, `"mullvad"`, `"nordvpn"`, `"protonvpn"`, `"surfshark"` or `"windscribe"`, or `"custom"` for any other WireGuard server. An enabled VPN needs one |
| `uses` | `["browser", "web_fetch", "feeds"]` | What reads through the VPN. `browser` is the bot's browser, PDFs included. `web_fetch` is pages read without the browser. `feeds` is RSS and Atom feeds, Tumblr and Are.na. What is left out reads every site directly, also one in `hosts`. `[]` is nothing |
| `hosts` | `[]` | Sites to read through the VPN. Each entry covers its subdomains too, and a whole top-level domain works: `"pl"` covers every `.pl` site. `"*.pl"` means the same as `"pl"`. An IP address covers only itself |
| `all_sites` | `false` | Read every website through the VPN, whatever `hosts` says. A host on a private address is still reached directly |
| `direct_hosts` | `[]` | Sites never read through the VPN, with their subdomains, written as in `hosts`. Wins over `hosts` and `all_sites` |
| `when_down` | `"direct"` | What reads of the VPN's sites do while the VPN is suspended. `"direct"` reads them from the server's own address (fail open). `"block"` refuses them (fail closed) |
| `countries` | `[]` | Countries the VPN may leave from, by their English names. Not possible with `windscribe`, whose servers are listed by city |
| `cities` | `[]` | Cities it may leave from. With `countries` set, a server must match both |
| `relays` | `[]` | Exact servers of the provider, such as `"pl-waw-wg-101"`. `countries` and `cities` are then ignored |
| `owned_only` | `false` | Needs `provider = "mullvad"`. Leave only from servers that Mullvad owns, not from those it rents. It narrows `countries`, `cities` and `relays`, and every one of `exits`. Where Mullvad owns none, the VPN does not connect, or reads by the exit fail. With another provider the VPN does not start |
| `exits` | `{}` | Needs `provider = "mullvad"`. Other places to leave from, by a name of your choice: a [place or a list of relays](#named-exits). A name is up to 32 lowercase letters, digits and underscores, starting with a letter, and not `default`. At most 16 exits |
| `host_exits` | `{}` | Needs `provider = "mullvad"`. The exit for a site and its subdomains, such as `{ "*.pl" = "malmo" }`, or `"default"` for the VPN's own exit. The site is written as in `hosts`, in quotes, and is read through the VPN whether or not `hosts` has it. The most exact entry wins, and `direct_hosts` wins over all of them |
| `address` | `""` | The IPv4 address on the `Address` line of the provider's WireGuard configuration. Leave out the IPv6 address beside it |
| `endpoint` | `""` | For `custom` only: the server, as an IPv4 address and port, such as `"192.0.2.10:51820"`. A host name is not accepted, and a server on a private address cannot be reached |
| `public_key` | `""` | For `custom` only: the server's public key |

- With several servers to choose from, one is picked at random each time the VPN starts. With `countries`, `cities` and `relays` all empty, it can be in any country. [`istota-stack vpn rotate`](../cli/istota-stack.md#the-vpn-for-web-reads) picks again.
- `cities` and `countries` are compared without case, but an accent counts: `Malmö`, not `Malmo`.
- The list of a provider's servers is fetched when the stack starts and before a suspended VPN is tried again, if the stored one is more than a day old or lacks one of the `relays`. With an entry in `exits` it is also fetched once a day while the stack runs, which restarts nothing. The request goes to the provider from the server's own address. If it fails, the VPN uses the list it has. `protonvpn` always uses the list that came with this version.
- A server in `relays` that the provider does not have is left out. `istota-stack up` and [`istota-stack vpn status`](../cli/istota-stack.md#the-vpn-for-web-reads) name it. They also say when no server matches `countries`, `cities`, `relays` and `owned_only` together.
- With `custom` the exit is that one server, and `countries`, `cities` and `relays` are ignored.
- An invalid entry in a list or table is dropped with a warning, and `istota apply` and Admin > Configuration refuse the change. If nothing valid is left in `countries`, `cities` or `relays`, the VPN does not start, because an empty list would mean any country. If nothing valid is left in `uses`, everything uses the VPN, as when `uses` is not set. Any other value of `when_down` is read as `"block"`, and any value of `owned_only` that is not `true` or `false` without quotes as `true`.
- Site lists apply to the address a read goes to. Tumblr and Are.na are read from `api.tumblr.com` and `api.are.na`, so `tumblr.com` and `are.na` in `hosts` or `direct_hosts` cover them.
- The private key is not a setting. It is the [credential file](../stack.md#credential-files) `istota_vpn_wireguard_private_key`. A provider's preshared key goes in `istota_vpn_wireguard_preshared_key`, and `airvpn` needs one. Another provider needs a new private key, and the old preshared key emptied, since one left behind stops the new tunnel.
- An enabled VPN that cannot start stops nothing else. `istota-stack up` prints the reason and starts the rest, and the VPN is suspended within a few minutes.
- The machine checks the VPN every minute, restarts it when it is down, and suspends it when that does not help. Each admin gets an [alert](../delivery-routing.md) when it is suspended and another when it is back in use.
- There is one VPN connection, so all sites leave from the same place, except those in `host_exits`. A named exit is reached through that connection, by a proxy that each Mullvad relay has.
- A read by a named exit fails when none of its relays answers. It never uses another exit instead. It fails too when the exit has no relay, or when `host_exits` names an exit that is not in `exits`. While the VPN is suspended, the sites in `host_exits` do what `when_down` says.
- With another provider, `exits` and `host_exits` are refused by `istota apply` and Admin > Configuration, and [setup](../setup-questions.md) asks for them to be removed. A `config.toml` edited by hand still loads, and reads of the sites in `host_exits` then fail, those with `"default"` too.
- With `browser` in `uses`, a task can open [one page through a named exit](../stack.md#reads-through-a-named-exit).
- Admin > Connections shows these settings and the result of the last check: whether the VPN works, the address, city and country it leaves from, and which named exits work. The daemon checks it every hour, for the first time a few minutes after a restart. "Check now" on the card checks it at once. While the VPN is suspended, the card shows the reason, what reads of its sites do, how many servers were tried and the time of the next try instead.

### Named exits

```toml
[vpn.exits]
malmo = { country = "Sweden", city = "Malmö" }
usa = { country = "USA" }
warsaw = ["pl-waw-wg-101", "pl-waw-wg-102"]
```

| Form | Its relays |
|---|---|
| `{ country = "…", city = "…" }` | The first ten by name of Mullvad's WireGuard relays in that place. `country` is required. Without `city` it is the whole country, and the ten can all be in one city |
| `["…", "…"]` | The ones written, at most ten. Give it two or more |

- The relays are tried in that order, so a site keeps seeing one address. One that gave no answer is tried last for five minutes.
- A place has to be the whole name in [the provider's list](../../how-to/operate/send-web-reads-through-a-vpn.md#change-where-it-leaves-from), such as `USA` and `New York NY`. Case, accents and punctuation do not count: `Malmo` is `Malmö`, and `New York, NY` is `New York NY`.
- The relays of a place are taken from the latest list at each connection, by every part in `uses`. A new list needs no restart. A list that cannot be renewed is used however old it is, and [`runtime.vpn`](../doctor-checks.md) warns once it is more than three days old.
- With `owned_only`, a relay that the list does not show as owned by Mullvad is not used, in a place or a written list. A written list without `owned_only` is used as it is.
- An exit with no relay left fails its reads. `istota-stack vpn status`, `runtime.vpn` and Admin > Connections give the reason.
- `istota apply` and Admin > Configuration refuse a place with another key in it, without a `country`, or with a name of more than 64 characters or with anything but letters, spaces, hyphens, apostrophes, full stops and commas. They do not check that Mullvad has the place. In a `config.toml` edited by hand, such an exit is kept without relays.

## `[caldav]`

The calendar server. Each setting left empty is taken from `[nextcloud]`: its `url` with `/remote.php/dav`, its `username`, its `app_password`. An install without Nextcloud uses this table for a server such as Radicale, Fastmail or Google.

| Setting | Default | Description |
|---|---|---|
| `url` | `""` | Base URL |
| `username` | `""` | User name |
| `password` | `""` | Password. On the stack, the secret file `istota_caldav_password`, read as `ISTOTA_CALDAV_PASSWORD` |

Set all three or none. The settings fall back one by one, so a URL without a password sends the Nextcloud app password to that server, and a password without a URL goes to Nextcloud's. `istota setup` refuses a URL without a password, and offers this table when there is no Nextcloud.

A user's calendars are those whose `DAV:owner` is that user's principal: `principals/users/<user id>` on Nextcloud. On another server the owner must be beside the connecting account's own principal and end in the Istota user id, so a Radicale calendar owned by `/alice/` is the user `alice`'s. A server whose principals do not end that way shows no calendars.

## `[experimental]`

| Setting | Default | Description |
|---|---|---|
| `features` | `[]` | Feature flags to turn on, for the whole install. `istota experimental list` shows what this release has. An unknown name logs a warning at start. See [experimental features](../experimental-features.md) |

## Used by

- [How to set up sign-in](../../how-to/operate/set-up-sign-in.md)
- [How to go through setup again](../../how-to/operate/manage-the-stack.md#go-through-setup-again)
- [How to set up ingress and TLS](../../how-to/operate/set-up-ingress-and-tls.md)
- [How to move sign-in to email](../../how-to/operate/move-sign-in-to-email.md)
- [How to run the browser container](../../how-to/operate/run-the-browser-container.md)
- [How to send web reads through a VPN](../../how-to/operate/send-web-reads-through-a-vpn.md)
