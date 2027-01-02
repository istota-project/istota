---
sidebar_label: Credentials
---

# Credentials

Every password, key and token Istota holds: whose it is, where it is kept, and the rules for the ones that users store. [About credentials](../explanation/credentials.md) explains how they reach a task, or do not.

## Credentials of the install

The account is the bot's own, or the install's. On the stack each one with a variable is a file in `/srv/app/istota/secrets/`, named like the variable in lower case ([credential files](stack.md#credential-files)). The variable wins over a value in `config.toml`.

| Credential | Setting | Variable | Used by |
|---|---|---|---|
| Sending mail (SMTP) | `[email]` | `ISTOTA_EMAIL_SMTP_PASSWORD` | `email` skill, and the mail Istota sends |
| Receiving mail (IMAP) | `[email]` | `ISTOTA_EMAIL_IMAP_PASSWORD` | `email` skill, and the mail check |
| CalDAV, with Nextcloud | taken from `[nextcloud]` | `ISTOTA_NEXTCLOUD_APP_PASSWORD` | `calendar` and `location` skills |
| CalDAV, other server | `[caldav]` | `ISTOTA_CALDAV_PASSWORD` | `calendar` and `location` skills. A field set here wins over the one from Nextcloud |
| Nextcloud | `[nextcloud]` | `ISTOTA_NEXTCLOUD_APP_PASSWORD` | `nextcloud` skill, Talk, and the workspace mount |
| GitLab and GitHub tokens | `[developer]` | `ISTOTA_DEVELOPER_GITLAB_TOKEN`, `ISTOTA_DEVELOPER_GITHUB_TOKEN` | Nothing but [one copy](configuration/integrations.md#retired-account-settings) to the users' own Git accounts |
| Google OAuth client secret | `[google_workspace]` | `ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET` | Connecting a user's Google account |
| Arr API keys | `[servarr.apps.<app>]` | `ISTOTA_SERVARR_<APP>_API_KEY` | `servarr` skill, one for each app |
| Nextcloud sign-in client secret | `[web]` | `ISTOTA_WEB_OAUTH2_CLIENT_SECRET` | Signing in with Nextcloud |
| Web session signing key | `[web]` | `ISTOTA_WEB_SESSION_SECRET_KEY` | Session cookies |
| Twilio (SMS) | `[sms.twilio]` | `ISTOTA_SMS_TWILIO_AUTH_TOKEN`, `ISTOTA_SMS_TWILIO_API_KEY_SID`, `ISTOTA_SMS_TWILIO_API_KEY_SECRET` | SMS |
| Telnyx (SMS) | `[sms.telnyx]` | `ISTOTA_SMS_TELNYX_API_KEY` | SMS |
| WhatsApp Cloud API | `[whatsapp.cloud]` | `ISTOTA_WHATSAPP_ACCESS_TOKEN`, `ISTOTA_WHATSAPP_APP_SECRET`, `ISTOTA_WHATSAPP_VERIFY_TOKEN` | WhatsApp, with the `whatsapp_cloud` adapter |
| Paired WhatsApp session | none | none: files in `/data/db/whatsapp` | WhatsApp, with the `baileys` adapter. [Pairing](../how-to/connect/connect-whatsapp-by-pairing.md) makes it |
| Model provider API key | `[providers.<id>]` | `ISTOTA_PROVIDER_<ID>_API_KEY` | Requests to that provider, from either brain, and the `code_review` skill. A file for `anthropic` and `openrouter`; for a provider of your own it stays in `config.toml` |
| Model provider extra headers | `[providers.<id>]` | `ISTOTA_PROVIDER_<ID>_EXTRA_HEADERS`, a JSON object | Headers of each request to that provider, which can hold a token. Replaces the table |
| Claude subscription token | none | `CLAUDE_CODE_OAUTH_TOKEN`, file `claude_code_oauth_token` | The `claude` program, with `[brain.claude_code] auth = "subscription"` |
| Anthropic API key, old name | none | `ANTHROPIC_API_KEY`, file `anthropic_api_key` | Still read as the key of `anthropic` ([old names](models.md#names-from-before-providers)) |
| Native brain key and headers, old names | `[brain.native]` | `ISTOTA_BRAIN_NATIVE_API_KEY`, `ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS` | Still read for the native brain's provider ([old names](models.md#names-from-before-providers)) |
| Anthropic model-listing key | `[models] anthropic_listing_key_file`, a path | none: file `istota_anthropic_listing_key` | [Reading Anthropic's list of models](models.md#the-model-listing-key), and nothing else |
| APNs key | `[push] apns_key_path`, a path | `ISTOTA_APNS_KEY_PATH`, the path | Push notifications straight to Apple |
| Push signing key | `[push] signing_key_path`, a path | `ISTOTA_PUSH_SIGNING_KEY_PATH`, the path | Push notifications with private content. `istota-stack push-key create` makes it |
| Browser API token | none | file `istota_browser_api_token`, made by `istota-stack` | Tells the browser service which user a request is for. Not in Admin > Configuration |
| Browser console password | none | file `istota_browser_vnc_password`, made by setup or `istota-stack`. `VNC_PASSWORD` in `.env` wins | The console on port 6080 asks for it, and the one in the web app answers it itself. Not in Admin > Configuration |
| VPN private key | none | none: file `istota_vpn_wireguard_private_key` | Connects the VPN of [`[vpn]`](configuration/core.md#vpn). Only the VPN container gets it |
| VPN preshared key | none | none: file `istota_vpn_wireguard_preshared_key` | The same, for a provider that gives one. `airvpn` needs it |
| Cloudflare tunnel token | none | none: file `istota_cloudflare_tunnel_token` | Connects the [tunnel container](stack.md#the-tunnel-container), the only one that gets it. [`istota-stack public-address`](cli/istota-stack.md#the-public-address) stores it. Not in Admin > Configuration |
| Master key | none | `ISTOTA_SECRET_KEY`, kept at `/data/.secret_key` | Encrypts what users store. At least 32 characters |
| Key for web tokens | none | `ISTOTA_WEB_TOKEN_KEY` | Encrypts users' Nextcloud tokens, with `[web] token_storage = "encrypted"`. Separate from the master key |

SMS, WhatsApp and push credentials are used by the daemon and the web service only. No task or skill gets them.

### Where each one is held

Admin > Configuration shows a badge beside each credential that has a field there. The keys and headers of `anthropic` and `openrouter` are in the `[providers]` section under the names of their files. The headers are entered as one JSON object.

| Badge | Meaning |
|---|---|
| Set, Not set | In its file, or nowhere |
| In config.toml | Written in the text of the configuration. It works, and doctor warns. "Move to secret file" moves it on the machine, without the value reaching the browser |
| Set outside the stack | A variable that the stack did not set. Change it there |
| Unknown here | The web service cannot see it, and doctor has not run yet |

[How to manage the stack](../how-to/operate/manage-the-stack.md#replace-a-credential) shows how to replace one. A development checkout reads variables from an `istota.env` file: the one named with `--env-file`, else the one beside the config named with `-c`, else `~/.config/istota/istota.env`.

## Services a user connects

The account is the user's. The values are encrypted under the master key in the database. The user enters them in Settings, and an operator can with [`istota secret ensure`](cli/istota.md#secrets), under the names below. A key with a star is optional.

| Service | Name and keys | Entered at | Used by |
|---|---|---|---|
| Karakeep | `karakeep`: `base_url`, `api_key` | Connections | `bookmarks` skill |
| Google Workspace | None: Google's consent page | Connections | `google_workspace` skill, and others that read Google data |
| Git accounts | None of these: a server address, an access token, and optional names, one account each for GitLab, GitHub and Gitea or Forgejo | Connections | `developer` and `code_review` skills, and the user's devbox if `[devbox] forge_users` lists them. For users who may have the bot write code, and those in `forge_users`. The command line cannot set one, and no export or settings plan holds it |
| Garmin Connect | None: the address and password of the account, and a code if Garmin asks | Connections | Health and location |
| ntfy | `ntfy`: `topic`, `server_url`\*, `username`\*, `password`\*, `token`\* | Connections | Notifications |
| Provider keys | `provider_keys`: the provider's id | Command line only | [The user's own key](models.md#whose-key-a-request-carries) for a model provider |
| Monarch Money | `monarch`: `session_id`, `csrftoken` | Money settings | Importing transactions |
| Tumblr | `feeds`: `tumblr_api_key`\* | Feeds settings | Reading Tumblr feeds |
| Overland | `overland`: `ingest_token` | Location settings | The old shared location token. Each device now has [its own](modules/location.md#devices), stored as a hash. The shared one still works, and nothing makes a new one. A value that you set yourself needs at least 32 characters |
| CARTO basemap | `carto`: `api_key`\* | Location settings | The user's maps. Setting it makes CARTO that user's map, whatever [`[web.map] provider`](configuration/core.md#webmap) says |
| A skill plugin's | `plugin_…`: the keys that its manifest names | Plugins | The plugin. A key that no manifest marks as sensitive is shown to its owner |

**The CARTO key reaches the browser.** It is part of the address of each map tile, so anybody who loads the map can see it. CARTO gives such keys out for this use.

An ntfy or Karakeep server on a private address is used only when the operator [grants its host](configuration/core.md#private_hosts) to `ntfy` or `bookmarks`.

A user's own mail accounts are in Settings > Email, when the install allows them. Google and [Garmin](../how-to/connect/connect-garmin.md) tokens refresh by themselves.

## Stored credentials

Logins and keys that a user gives the bot for other sites, in Settings > Credentials.

| Label | Comes from | Changed by |
|---|---|---|
| Istota | Added in Settings, saved from a [link](#secret-links), or imported from KeePass | The user |
| Generated | Made by the bot, or by `istota secret vault-new`. The name starts with `generated_` | Retired by the user. The value is never shown |
| Git account | A [Git account](../how-to/connect/connect-a-git-account.md) of the user's. Only its access is chosen here | The user, in Settings > Connections |

On an install with several users and no working sandbox, stored credentials are off, unless the operator [allows them](configuration/security.md#stored-credentials) and accepts that one user's task can then read another's. `istota doctor --only security.credential_isolation` says which it is.

### Fields

| Field | Rule |
|---|---|
| Name | At most 64 lower-case letters, digits and single underscores, starting with a letter. `generated_`, `forge.` and `ocm_share_` are reserved |
| Secret | At most 8 KiB, with no spaces at either end. Never shown again. Left empty while editing, the stored one stays |
| Username | The same limits. Left empty while editing, the stored one stays |
| Two-factor (TOTP) | The secret behind the codes. Needs a site. Never shown again |
| Site | `https://host`, with a port if it is not the usual one, and no path. Required when you add a credential, unless "Also used on" names a host, "Tasks may read the secret" is on, or the broker is off |
| Also used on | More hosts |
| Headers | More headers that may carry it, besides `Authorization`, `Private-Token`, `X-API-Key` and `X-Auth-Token`. `Proxy-Authorization` never may |
| Tasks may read the secret | Off. On, a task that has access can read the value itself. Such a credential needs no site; without one it is only read, never sent |

### Access

Access decides which rooms and scheduled tasks can use a credential, whether it is sent or read. A credential can have access once it has a site or "Tasks may read the secret" is on.

| Credential | Sent to its site | Read by a task |
|---|---|---|
| With a site | Where it has access | Never |
| With a site, and "Tasks may read the secret" | Where it has access | Where it has access |
| No site, and "Tasks may read the secret" | Never | Where it has access |

| Part of the access | Default when you save it | Meaning |
|---|---|---|
| Room scope | All rooms | All rooms of the user, or the selected ones. Assignments and jobs without a room are [approved one by one](#assignments-and-jobs-without-a-room) |
| Allow scheduled tasks | Off | Jobs and briefings that run in one of those rooms may use it |
| Allow HTTP | Off | It may be sent without encryption. Not there for a credential without a site |

| How the credential was made | Access it starts with |
|---|---|
| Added in Settings | What the form says |
| Saved from a link | The conversation where you asked. The task that asked for the link, and tasks it started, cannot use it |
| Made by the bot | The conversation of that task. No scheduled tasks |
| First import from an `istota` group in a KeePass file, with a site or tagged `istota:reveal` | All rooms and scheduled tasks, unless it is tagged `istota:nogrant` |
| Import of a changed entry | What you set stays, and so does having no access on one you added in Istota. One that an earlier import left without access, for want of a site or an `istota` group or because of the tag, gets it as on a first import. The preview says which |
| Import from a file without an `istota` group, or of an entry under `generated` | None |
| Restored from history after it was deleted | None |
| Already there when the broker was first turned on | All rooms and scheduled tasks, once, for each credential that has a site or that tasks may read, unless it was declined or its access was revoked. "Allow all existing" is the same action |
| Stored without a site and readable by tasks, before such a credential had access settings | All rooms and scheduled tasks, once, unless it was declined |

These tasks get no stored credential at all: a guest's turn, a task that nobody asked for in a shared room, one that answers mail from somebody else, an SMS turn, a heartbeat check, and a task with no room other than the two below, such as one from `TASKS.md`. No setting changes that.

What a task may use is fixed when it starts, and checked again at each use. Taking access away stops a running task at its next request. Giving access does not reach a task that is already running.

While access exists, the last site cannot be removed unless "Tasks may read the secret" is on, and that cannot be turned off without a site.

#### Assignments and jobs without a room

An assignment, and a scheduled job without a `room`, have a stored credential only after the user approved that one credential for it, under "Credentials" on its page in Settings. Room scope and "Allow scheduled tasks" do not count for them.

| | |
|---|---|
| Asking | The bot, or a `credential:<name>` entry in [the job's `egress`](files/cron-md.md#network-access), can ask by name. The page shows the request and the bell says that there is one. Asking gives nothing |
| Approving | Only the signed-in user, on that page. Not the operator's command line, "Approve all", the card in web chat or a link in Talk or WhatsApp |
| Takes effect | At the next run |
| Still holds | The credential's sites and headers, encryption, and "Tasks may read the secret". Its site, if it has one, also has to be approved under "Network access" |
| Covers | That assignment or job. Not the tasks it starts |
| Ends | When it is removed on the page, the credential is deleted, or the assignment is completed or abandoned. For a job also when its text changes, the job is deleted or renamed, its entry is taken out of `egress`, or it gets a `room`, public access or mail from other people to answer |

A job with a `room` follows the credential's own access. A job that runs one skill command has no stored credential to use.

### History

| | |
|---|---|
| Kept | Ten versions of each field, for `[security] credential_history_days`, 180 by default |
| A deleted or retired credential | Can be restored from "Recently deleted credentials" until its versions expire or are purged. Its access is not restored |
| Restore | Puts the current values into the history. Refused if another credential has taken the name |
| Purge history | Deletes the versions for good. Backups and exports that were already made still have them |
| Recovery codes | A restored set does not know which codes were used, so the bot cannot fill them. You can still read them |
| Needs confirmation | Restore and purge |

The activity list on the page shows who did what with which name, for `credential_audit_days`, and never a value.

### Confirming an action

Export, showing recovery codes, changing the backup key, and restoring or purging history ask for a six-digit code. It goes to the address you sign in with and holds for ten minutes. On an install without mail, the account password is asked instead. With neither, an operator has to set one up: `istota auth reset <user> --print-link` where `[web] auth` includes `email`, or mail for the install.

## Using a stored credential

In a task, `{{cred:NAME}}` stands for the value. The network proxy puts the value in when the request goes to a site of that credential, in one of its headers. In a Basic header the placeholder can be the password. A placeholder in the address, or in the part of the body that is scanned, stops the request; elsewhere it goes out as plain text.

```bash
istota-credential list
istota-credential placeholder portal_token
curl -H 'Authorization: Bearer {{cred:portal_token}}' https://portal.example.com/api
```

These commands run inside a task. The bot uses them itself:

| Command | Does |
|---|---|
| `istota-credential list` | Names, sites and access. Never values |
| `istota-credential placeholder NAME` | Prints the placeholder |
| `istota-credential get NAME`, `run VAR=NAME -- COMMAND` | Reads a value, where the credential has access. Refused unless "Tasks may read the secret" is on, while [`enforce_reveal`](configuration/security.md) is |
| `istota-credential env VAR` | A credential of a skill, by the name of its variable. [Refused by default](sandbox.md#asking-for-a-value-by-name) |
| `istota-credential new NAME --url URL` | Makes a password and stores it as `generated_NAME`. Prints names only |
| `istota-credential otp-set NAME` | Stores the secret of a two-factor sign-in, once, from stdin |
| `istota-credential recovery-set NAME` | Stores recovery codes, from stdin |
| `istota-credential request-link NAME --url URL` | Sends the user a [secret link](#secret-links) |
| `istota-credential request-access NAME` | In an assignment or a job without a room, [asks the user](#assignments-and-jobs-without-a-room) for a credential. The answer does not say whether it exists. Five in one run |
| `istota-skill browse interact --fill-credential`, `--fill-otp`, `--save-recovery` | Fills a sign-in form, or saves the codes from a page, in the browser service. The task does not get the value |

A two-factor secret and recovery codes cannot be read by a task, whatever the settings say. The user can see recovery codes in Settings, after a confirmation.

### Refusals

| Reason | Meaning | What helps |
|---|---|---|
| `credential_not_granted` | This task has no access | Edit access, or approve it on the page of the assignment or the job without a room. The next task gets it |
| `credential_not_bound` | The host is not a site of the credential | "Site" or "Also used on" |
| `credential_header_not_allowed` | The header is not in the list | "Headers" |
| `credential_https_required` | The request was not encrypted | Use `https` |
| `credential_changed` | The credential was changed after the task started. For a Git account: it was disconnected or got another address | Ask again |
| `credential_brokered` | A task asked for the value itself, and "Tasks may read the secret" is off | A placeholder, or a skill for that service |

The name of a proxy's refusal is in the `X-Istota-Refused` header of the answer.

### Limits of the broker

- It works with HTTP/1.1 only. A client that needs HTTP/2, or that accepts only one certificate, cannot use a site that has a credential.
- A request may be compressed with gzip, and no other way. Compressed answers to a request that carried a value, trailers and protocol upgrades are refused on such a site.
- Values are removed from what the site answers, up to a point. A site that sends a credential back in a changed form can still show it to the task. Do not give access to a site that repeats what it was sent.
- A credential for something other than a web request cannot be a placeholder. It needs a skill, or "Tasks may read the secret".
- The devbox is outside it. A user named in `[devbox] forge_users` has the tokens of their own Git accounts there as plain values.

`istota doctor --only security.credential_broker` reports whether it works, and how many credentials of each user no task can use, for want of a site or of access. The [settings](configuration/security.md#securitycredential_broker) say when it is on.

### Limits for each task

`vault_fetch_limit_per_task` (10) and `vault_writes_per_task` (3) in [`[security]`](configuration/security.md#stored-credentials). A link counts as a write.

## Secret links

A one-use link to a form where a user enters a value that Istota should store.

| | |
|---|---|
| Works | Once. A save, a cancel or the fifth refused value uses it up. Opening it does not |
| Expires | After 15 minutes, or `[secret_links] ttl_seconds` |
| Unused links | At most five for each user. A new one for the same name cancels the old one |
| Needs a sign-in | No. A browser signed in as another user is refused, and the link stays usable |
| Also stops when | The account is removed or disabled, or stored credentials are turned off for it |
| Can set | One credential, on the site the link names. For a new name, it gets access in the conversation you asked from. For a name you have, the value and the username, if it asks for one; sites, headers and access stay |
| Cannot replace | A generated or deployment credential |

A link that can no longer be used shows the same page whatever the reason.

### A link that opens a relic

"Add a device" in Files > Relics shows the same kind of link to one of the user's own [relics](configuration/core.md#relics), as a QR code and as text. `istota-skill relics link NAME` sends one to a private chat. "Open on this device" lets that browser open the page from then on without a sign-in. It opens that page and nothing else.

| | |
|---|---|
| Works | Once, for one browser. Opened again there, it goes to the page |
| Devices | Ten for each relic. A further one is refused, and the link stays usable. Files > Relics lists them and removes one at once |
| Reaches | Other devices, on an install with a public address. On one at `localhost` alone, this computer only |
| Refused | In a browser signed in as another user. The link stays usable |
| Not cancelled by | Closing the dialog. A new link for the same relic cancels an unused one |
| Ends | When the relic is removed, when the user changes their password or signs out everywhere, when their account is disabled or removed, or after 400 days in which the browser did not open it |
| In one task | One link for each relic |

### A link that shares a relic

`istota-skill relics share NAME` sends the user a one-use link to a page where they look at the relic and press Share, or cancel. With `--with WHO`, repeated for each person or group, Share gives those people access. Without it, Share makes a public link. Files > Relics does both without a one-use link.

People and groups get no link of their own. They open the relic at its address, `/istota/relics/<id>/`, signed in, and the address opens for nobody it is not shared with.

| | One-use link | Public link |
|---|---|---|
| Address | `/istota/secret?token=…` | `/r/…` |
| Works | Once, for the version it was made for. After a newer save it shares nothing | As often as it is opened, for anyone who has it, without a sign-in |
| Expires | As a secret link | After 7 or 30 days, or when it is stopped. The people and groups of the same relic lose access at the same time |
| Opens | A preview without the user's saved entries, the names the link adds, and the names of those who have access already. It lists no other user, because it opens without a sign-in | The version that was shared, or the newest one if "This and later versions" was chosen. Never the user's saved entries |
| Ends early | When it is replaced by a newer one for the same relic | When "Anyone with the link" is unticked, when the relic or the account is removed, or the account is disabled. Not when the user signs out everywhere |

The public link is stored encrypted, so its owner can copy it again. The bot can read it on its owner's own turn, and not in a scheduled job. A scheduled job can stop a share or take somebody out of it (`istota-skill relics unshare NAME --with WHO`), and cannot ask for one. A relic has one public link, and sharing it again keeps that link unless it was stopped, turned off or had expired.

### Where a link is sent

A link made in Files > Relics is shown there and sent nowhere. When a relic is shared from a chat, its public link, or its own address where it was shared with people, goes to the same place as the one-use link did.

| You asked in | It goes to |
|---|---|
| A private Talk or web room, or your own WhatsApp chat | That room |
| A WhatsApp group | Your own WhatsApp chat with Istota |
| A shared Talk room | Your private Talk room |
| Anywhere else, or when that room does not exist | The first you have of: your default web room, your private Talk room, your WhatsApp chat |

Never to a shared room, SMS, mail or the bell. With no private room, none is sent.

### When no link is sent

| Reason | Meaning |
|---|---|
| `not_owner_turn` | The task did not answer your own message: a guest wrote, or mail from somebody else, or nobody asked |
| `scheduled_turn` | A job, briefing or heartbeat check, or a task one of them started |
| `incognito` | The room is incognito |
| `vault_isolation` | Stored credentials are off for you: an install with several users and no working sandbox |
| `no_external_origin` | `[site] hostname` is not set |
| `bad_name` | The name breaks the rule for names |
| `not_local` | The name is a generated or deployment credential |
| `bad_url` | The site is not a host name or an `https://` address without a path |
| `no_private_room` | You have no private room |
| `too_many_links` | Five links are unused, or the task sent three to share the same relic |
| `vault_write_limit` | The task has used its writes |
| `link_already_sent` | The task sent a link of this kind to this relic already. A link to share a newer version, or to share with other people, may be sent |
| `too_many_devices` | Ten devices can open the relic |
| `file_missing` | The relic's file is gone, so there is nothing to share |
| `unknown_recipient` | No other user with an enabled account, and no group of yours, has the name after `--with`. From `unshare`: the relic is not shared with anybody of that name |
| `ambiguous` | More than one could be meant. The answer names them |
| `not_needed` | The name is your own |
| `too_many_readers` | More than 50 people and groups would have the relic |

### What is recorded

The server stores a digest of the link's token and deletes the record seven days after the link expires. Logs have the number of the link and the name of the credential, and never the token, the value or the username. The page is not cached, sends no referrer, cannot be framed and is not indexed.

A reply that quotes the link's message shows the bot "the secret link message" in its place, and so does reading the conversation back from Talk. The iOS app's alert for a link in a web room does not show it. Talk and WhatsApp may show the link in their own notifications, also on a locked screen.

## KeePass files

### What an import reads

| | |
|---|---|
| Format | KDBX 3.1, 4.0 and 4.1, encrypted with AES or ChaCha20. A file encrypted with Twofish is refused: save it again with AES or ChaCha20 |
| To open it | A passphrase, with or without a key file. Hardware keys are not supported |
| Size | At most 8 MiB, 512 entries and eight levels of groups |
| Opening the file | In a process of its own, for up to 15 seconds and 1 GiB of memory, one at a time in the install, together with uploaded installation backups. A file whose key derivation needs more is refused; lower it in your password manager |
| How often | 12 previews and imports in ten minutes for each user, in the web app |
| Part of the file | The top-level group `istota`, if there is one. Otherwise everything but the recycle bin |
| Names | The groups and the title, in lower case with underscores |
| Fields | Password, username, address, two-factor secret and custom fields |
| `istota_hosts`, `istota_headers` | Custom fields for "Also used on" and "Headers" |
| Tags `istota:reveal`, `istota:nogrant` | "Tasks may read the secret" on; no access from an import, as long as the entry has the tag |
| Group `generated` | Stays generated |

| In the preview | Meaning | Selected |
|---|---|---|
| New | The name is not there yet | Yes |
| Changed | The name is there, and a value, a site, a header or a tag differs | No |
| Unchanged | The same | Cannot be |
| Conflicts | The name belongs to a generated, deployment or other credential | Cannot be |
| Skipped | The name cannot be used, two entries make the same name, a field is empty or over 8 KiB, or the two-factor secret cannot be read. A stored field that is empty, too large or unreadable in the file stays when you import a changed entry. One that two entries fill in differently is removed | Cannot be |

An entry without a title is left out and not listed. A file protected by a hardware key cannot be opened, and a backup of the installation is refused.

### What an export has

A KDBX 4 file with a random password of 24 characters. It holds everything in Settings > Credentials except the deployment's: values, usernames, sites, headers, tags, generated passwords, two-factor secrets and recovery codes. It does not hold connected services, mail accounts or wallet cards.

Up to `[security] credential_exports_per_day` (3) in the web app in 24 hours. Each one is announced by mail and in the bell.

An [installation backup](backups.md) is another file. Neither can be used in place of the other.

### Scheduled backups

| | |
|---|---|
| File | `istota-credentials-YYYY-MM-DD.tar.age` in `exports/credential-backups/` of your bot folder. The date is UTC, and a second one on the same day replaces the first |
| Encryption | [age](https://age-encryption.org), to the public key you saved. Only X25519 keys, which start with `age1` |
| In it | `credentials.kdbx`, with the same content as an export, and `PASSWORD.txt` |
| When | Every `[scheduler] credential_backup_interval`, daily by default |
| Kept | The newest `credential_backup_retention`, 30 by default, and never fewer than one |
| Failures | A notice after three in a row. `istota doctor --only security.credential_backup` reports failed and late ones |

## Used by

- [How to add a credential](../how-to/connect/add-a-credential.md)
- [How to enter a secret from a link](../how-to/connect/enter-a-secret-from-a-link.md)
- [How to import and export credentials](../how-to/connect/import-and-export-credentials.md)
