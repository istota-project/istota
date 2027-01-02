---
sidebar_label: Doctor checks
---

# Doctor checks

`istota doctor` runs every check below against the loaded config and reports each as `ok`, `warn`, `fail` or `skip`, with a remedy on everything that is not `ok`. It exits 1 on any `fail`. The same checks run at daemon start-up (silent unless something is wrong), every hour from the scheduler (`[scheduler] doctor_check_interval`), from the `self-check` [heartbeat](files/heartbeat-md.md#self-check), and in Admin > Health, which shows the runs the daemon records. An hourly run that moves a check into `fail` alerts each admin's alerts channel.

Select checks by name prefix with `--only` (`istota doctor --only security.` or `--only nextcloud.rclone_rc`). `--scope image` runs only the checks a bare `docker run` of the image can answer (marked *image* below); `--scope deployment` runs the rest. Three checks are opt-in: `sandbox.masks` and `skills.plugin_imports` run with `--deep`, and `runtime.model_execution` runs with `--live` and from the `self-check` heartbeat, where `execution_test` (on by default) asks for it. It calls the configured model and is billed for it, so `istota doctor` without `--live` skips it even when named with `--only`. After changing a model, a key or a provider, `istota doctor --live --only runtime.model_execution` answers whether a task can run without waiting for the next heartbeat.

A `skip` is not a pass. Some of the forge checks skip when no user has connected a Git account, and most connection checks skip when their service is off, so a run with no `fail` says nothing about a feature whose checks skipped. Run inside a task, checks that need the daemon's environment skip rather than fail.

## Runtime

| Check | What it answers |
|---|---|
| `config.loaded` | Printed alone, and only when no configuration file was found: nothing else is checked then. It fails, or skips inside a task |
| `runtime.platform` | The operating system and architecture. *image* |
| `runtime.bwrap` | bubblewrap is installed and can run. *image* |
| `runtime.model_cli` | The `claude` CLI the `claude_code` brain runs is installed. *image* |
| `runtime.gitleaks` | `gitleaks` with its `git` subcommand is installed wherever developer tasks commit. *image* |
| `runtime.gws` | The `gws` binary is installed when Google Workspace is enabled. *image* |
| `runtime.pdf_tools` | `pdftotext` and `pdftoppm` are installed for the health module. *image* |
| `runtime.speech_model` | The [speech model](transcription.md) in `[transcription] model` is downloaded and the machine has the memory for it. Warns when it is not there yet, fails when the setting names no model, skips while transcription is off |
| `runtime.document_languages` | Tesseract has data for every user's [document languages](languages.md#document-languages) and every language in `[i18n] languages`. Warns with the missing ones, skips without Tesseract |
| `memory.vector_search` | sqlite-vec loads, so memory search uses vectors as well as BM25; warns with the load error when it does not, skips on an install without the memory-search extra. *image* |
| `runtime.native_brain` | The native brain names a provider, and that provider has a key. Warns when `prompt_caching = false` is set for a model that caches only what is marked |
| `runtime.framework_db` | The framework database opens, passes `quick_check` and has a schema |
| `runtime.task_failure_rate` | Whether most of the last hour's tasks failed |
| `runtime.writable_dirs` | The directories the daemon writes to exist and are writable |
| `runtime.mount_liveness` | A configured workspace mount is mounted, and a host folder carries its `.istota-workspace` marker |
| `runtime.workspace_xattr` | Extended-attribute calls on a workspace file fail cleanly rather than with `EIO` |
| `runtime.workspace_mode` | The configured storage mode agrees with the mount the workspace is on |
| `runtime.egress_hold` | Whether `istota-stack hold` keeps the stack's containers off the network; warns while it does |
| `runtime.egress_rules` | `istota-devbox-egress.service`, which writes the machine's firewall rules, was active when the stack started. Fails when it was not: the browser is then not started, nor nginx in `proxied` mode, nor the tunnel of a [public address](stack.md#the-tunnel-container). All three are started when only `HOST_PRIVATE_BLOCK` or `HOST_PRIVATE_ALLOW` is not valid, and the check fails with that |
| `runtime.vpn` | Whether the VPN of [`[vpn]`](configuration/core.md#vpn) works, and which address, city and country web reads leave from. Fails when it leaves from this server's own address. Warns when it is suspended, with the reason, what reads of its sites do and the next try, and when it cannot start, has no key or has no connection. Those three fail instead where the machine does not [check the VPN every minute](cli/istota-stack.md#the-vpn-for-web-reads). Also warns when the exit is in another country than the settings say, when nothing limits it, when no site uses it, and when the exit cannot be read. Names the [named exits](configuration/core.md#named-exits) that work, with the relay only when the ones before it gave no answer. Warns when an exit has no relay, with the reason, and when none of its relays answered, when it left by a relay that is not its own, when the list its relays come from is more than three days old, when a host names an exit that does not exist, and when the provider is not `mullvad`. Asks `am.i.mullvad.net` once directly, once through the VPN and, if that worked, once through each named exit. Asks nothing while the VPN is off or suspended, nor when `uses` is empty, which is a warning |
| `runtime.workspace_disk` | The local workspace's disk has room left: warns under 10% or 2 GiB free, fails under 2% |
| `runtime.data_disk` | The disk holding the databases (on a VM, also Docker's images and volumes) has room left. The remedy names `istota-stack reclaim` |
| `runtime.session_log_dir` | Where native-brain transcripts are written, and that no task can read them |
| `runtime.task_control_dir` | The daemon-owned directory holding each task's prompt and attachments sits where no task can write above it |
| `runtime.bare_metal_import` | Whether this install was imported from a bare-metal one; warns on every run for a rehearsal copy |
| `runtime.subscription_usage` | The Claude Code plan's usage against its limits, with reset times |
| `runtime.model_execution` | A real model call answers through the tool harness. Costs a call; runs with `--live` and from the `self-check` heartbeat |

## Models

| Check | What it answers |
|---|---|
| `models.cli_auth` | How the `claude` CLI authenticates, and whether that credential is present and used as configured |
| `models.catalogue` | Every configured model resolves on the brain that runs it, each provider's model list is fresh, and the model-listing key file is private |

## Storage and backups

| Check | What it answers |
|---|---|
| `backups.off_volume` | The database snapshots are not on the same disk as the databases they protect |
| `backups.stack_files` | Where the workspace is a mount, its `Backups/config/` has the copies of `.env` and `host.env` that a restore needs |
| `nextcloud.connection` | The bot signs in to Nextcloud as the configured account, and Talk is installed when it is used. An outage warns; a wrong password or account fails |
| `nextcloud.rclone_rc` | In full Nextcloud integration, the mount's control socket answers with its password and refuses a caller without one |

## Security

| Check | What it answers |
|---|---|
| `security.skill_proxy` | The `istota-skill` entry point the proxy runs resolves on the daemon's PATH, and, as `security.skill_proxy.forge_posture`, where the token of a user's Git account sits while the proxy is off |
| `security.sandbox_effective` | The sandbox the config asks for is in force |
| `security.cli_network` | Whether the `claude` program runs in a [network namespace of its own](sandbox.md#the-claude-programs-connections), from which it reaches its proxy and nothing else. Starts a small program in its place that tries a listener of the daemon's and a host that is not allowed, and fails if either answers. Without a namespace only the program's proxy settings hold it. That is a skip, with the reason, on a system other than Linux, and with `sandbox_enabled` or `enabled` in `[security.network]` off, and a warning when bubblewrap cannot make one. `security.cli_network.proxy` warns when the configured proxy is a SOCKS one, which the program does not support. Skips where no brain runs the program |
| `security.task_cgroups` | Each task gets a cgroup of its own with its memory, process and CPU limits written |
| `security.linked_resource_binds` | This bubblewrap can bind from a file descriptor, which linked folders need |
| `security.sandbox_credentials` | What `skill_proxy_enabled = false` exposes while the sandbox is on |
| `security.proxy_peer_check` | The skill proxy can tell its own task's processes from others |
| `security.credential_broker` | The credential broker is ready, without generating a CA or reading a secret |
| `security.skill_model_credential` | A skill CLI that calls a model of its own (the code review) can authenticate |
| `security.secret_key` | The encrypted secrets store has a master key of sufficient length, in the generated form of 64 hex characters; with no key and backups on, says the snapshots leave the host unencrypted |
| `security.admins` | Fails when two or more users are configured and nobody is an admin |
| `security.key_separation` | Key files are not stored beside the databases or backups they protect |
| `security.key_file_modes` | The master key, the web token key, the stack's secret files and `istota.env` are not open to group or others |
| `security.google_oauth_sealed` | Every stored Google OAuth token is sealed with the master key, counted without decrypting |
| `security.credential_library` | The libraries for KeePass files and for credential backups are installed. *image* |
| `security.credential_isolation` | Credential vaults for several users are kept apart by the sandbox |
| `security.credential_backup` | Scheduled credential backups to registered recipients are not failing or overdue |
| `security.wallet` | The wallet's payment cards are ready, without showing card details |
| `security.egress_open_jobs` | How many scheduled jobs still run on full access |
| `security.room_scope_confinement` | A guest's turn in a shared room is kept out of the host's files on disk, which needs the sandbox |
| `security.signup_tags` | No signup address stays open after its credential was removed |
| `security.inline_credentials` | No installation credential is written inline in `config.toml` rather than in its secret file |
| `security.devbox_netfilter` | A devbox cannot reach what the VM's egress rules drop |
| `sandbox.masks` | A real sandbox namespace hides the databases. Runs with `--deep` |

## Browser

| Check | What it answers |
|---|---|
| `browser.api_token` | The browser API accepts the token this process holds |
| `browser.chrome_version` | Which Chrome the browser runs, and whether it has trailed a stable release for more than seven days. The version is pinned: `istota-stack update` installs a newer pin once a release has one |
| `browser.challenge_presses` | Whether pressing Cloudflare's checkbox still gets the browser through. It warns when the last five presses or more all failed, on at least two sites. The browser counts its own presses and starts again when its container restarts, which the watchdog does once a day. The check presses nothing and names no site |

## Developer

These skip when `[developer]` is off. The first three also skip while no user has connected a Git account and `[developer]` holds no token that is still to be copied to the users. What they say about `tea`, the Gitea and Forgejo client, skips while no user has connected an account there.

| Check | What it answers |
|---|---|
| `developer.forge_binaries` | The `gh`, `glab` and `tea` binaries the wrapper runs exist and are executable. *image* |
| `developer.forge_config_drift` | The configured forge binary path is the one that resolves. A config that does not name `tea_bin_path` passes when `tea` is found |
| `developer.forge_wrapper_shadowing` | Nothing resolves `gh`, `glab` or `tea` by name to an unexpected binary. *image* |
| `developer.forge_policy` | Every `forge_cli_permit` entry matches a rule |
| `developer.forge_accounts` | Every saved Git account can be read, and each server on a private address has a `developer` grant in `[private_hosts]`. It also warns about a token in `[developer]` that was copied to the users and can be removed, or that cannot be copied because its address is not https or there is no master key. It names users, forges and hosts, and no token |
| `developer.gitlab_reviewer` | The reviewer in each user's GitLab account is a username `glab` can resolve |
| `developer.forge_transport` | `[developer] gitlab_url`, `github_url` and, if set, `gitea_url` are https, which an account needs, and hold no credential |
| `developer.repos_layout` | Clones are in the per-user layout the daemon reads |
| `developer.container` | The development container's backend, transport, identity and the rest of what fails silently, as separate results |

## Messaging

| Check | What it answers |
|---|---|
| `talk.signaling_reachable` | The Talk high-performance backend answers |
| `talk.signaling_chat_relay` | The signaling server relays chat messages, not only refresh hints |
| `talk.signaling_auth` | Talk is in external signaling mode and has a token key |
| `talk.signaling_watchers` | Every live room has a connected watcher and none has fallen behind |
| `sms.common` | SMS is configured locally, without contacting a provider. Warns when the provider could not reach the install, which answers at `localhost` alone |
| `sms.twilio` | Twilio's settings are complete |
| `sms.telnyx` | Telnyx's settings are complete |
| `whatsapp.common` | WhatsApp is configured locally, without contacting Meta |
| `whatsapp.billing` | Whether the Cloud API's spending stop is open, and what this month has spent |
| `whatsapp.media_staging` | The inbound image staging directory is private and empty |
| `whatsapp.gif_decoder` | A GIF sent over Baileys can be shown to the model |
| `whatsapp.baileys_bridge` | The Baileys sidecar is connected and its session is alive. Fails, and so alerts from the hourly run, when the paired session has stayed closed for more than 15 minutes |
| `whatsapp.baileys_release` | Whether a newer Baileys on the pinned line has been on npm for more than 14 days. The remedy is `scripts/bump-baileys.sh` |
| `whatsapp.baileys_session` | Every paired-session credential on the host is private |
| `whatsapp.pairing_relay` | The pairing relay file is private, and whether a pairing is in progress |
| `email.confirmation_answers` | A user whose alerts reach only email can answer a held task by mail |
| `email.sender_match` | Whether mail from a user's own address is trusted on its `From:` header alone |
| `email.sender_flags` | Whether suspected-injection flags can be recorded against a sender on this deployment |
| `email.catch_all_trust` | Warns with a count when a user's trusted senders hold a pattern that matches every address, such as `*`. The remedy is a narrower pattern, or the user's own Sending mail setting, which offers unheld mail only when `[email] outbound_approval_floor` is `off`. With a higher floor the remedy says to lower it first. A user who wants strangers answered is pointed at their own setting for that |
| `email.answer_unknown_senders_auth` | Warns with a count when users answer mail from people they don't know and `[email] authserv_id` is unset, so that mail is passed on to a person instead of answered, and sender flags never count. Skipped with email off |
| `email.shared_address` | The [shared address](messaging/email.md#the-shared-address), if there is one. Warns when `shared_address` is set and cannot be used, and names the shared blocks and group briefings that are on and read mail while there is no such address. Skipped with email off |
| `email.alias_config` | With `[email] catchall_domain`: where the MX of the bot's domain points, by a DNS lookup of at most four seconds. Warns when there is none or it is not the chosen provider's, names the users whose ID cannot be an address there or is one of the mail server's names, those with an own address at the domain, and those whose address is an alias as well, and counts mail to the server's own names. Also warns when `catchall_domain` or `send_as` is set in the file and read as off. A lookup that fails is only noted. Skipped with the mode off |
| `email.alias_recipient_header` | Which headers named the alias on the last 50 mails to one, within 30 days. Warns when only To and Cc did, since mail sent to an alias by Bcc is then not matched. Skipped with the mode off or without such mail |
| `email.alias_feeds` | Whether every address whose mail is read as feeds has them. Warns with the number and the user when the feeds are gone, as after a restore from an older backup, when the user has Feeds off or their feeds cannot be read, and when mail of the last day found no feeds. Never names an address. Skipped with the mode off |
| `email.alias_volume` | Counts the last day's mail to aliases in use, to aliases turned off, to addresses nobody has, and over an alias's hourly limit. Warns on any over the limit, and at 1,000 to addresses not in use. Never names an alias or a sender. Skipped with the mode off |
| `mail.connect_verified` | The TLS context every IMAP and SMTP connection uses verifies the server. *image* |
| `mail.account_isolation` | One user's task is kept away from another user's mail account passwords |
| `push.credentials` | The APNs signing key's metadata, without opening the key or sending. Skipped under relay delivery |
| `push.signing_key` | With `[push] content = "private"`: the private push signing key is a regular file, mode 0600, owned by the service user, parses as Ed25519, and matches its `.pub` file. Reports the key ID. Skipped when push is disabled or content is legacy |
| `push.relay` | With `[push] delivery = "relay"`: the relay URL is a normalized `https://` base URL, and the relay answers `GET <relay_url>/healthz` with 200. An unreachable relay or a 5xx is a warning, a redirect or a 4xx a failure. Fails when the push credentials directory is not a directory, has a mode looser than 0700, or holds a `.cap` file readable by others; warns when it cannot be written or created. Warns when devices are waiting to enroll again (their route expired or was revoked, or its credential file is missing), when route revocations have been queued for more than a day, and when APNs settings are set, since relay delivery ignores them. Skipped when push is disabled or delivery is direct |
| `push.delivery` | Warns when one or more devices' latest notification was not delivered, counting devices by the recorded error, such as `400 relay_envelope_refused` or `400 BadTopic`. A device's error clears when an alert to it is delivered. Devices waiting to enroll again are left to `push.relay`. Skipped when push is disabled |

## Web

| Check | What it answers |
|---|---|
| `web.auth` | Login prerequisites: methods, hostname, mail, identities, admins, proxy IP checks and the session secret, as seven results |
| `web.static` | The web UI's build exists. *image* |
| `web.tls` | In `direct` ingress, nginx serves a certificate a client accepts |
| `web.public_address` | On an install with a [`[site] public_hostname`](configuration/core.md#site), a visitor there reaches this install. Otherwise names what is in the way: no DNS record, no connected tunnel, a refused certificate, Cloudflare Access, or a proxy that sends another `Host`. A name that cannot be looked up, one that this network's own DNS answers with a private address, and a tunnel that is down are warnings, what somebody has to correct is a failure. Asks from the install's own network. Skipped at start-up |
| `web.build_current` | The served web bundle is current for this checkout. Skips on the stack |
| `web.basemap` | The map pages have a background that will render. Opens no connection |
| `web.avatar_import` | How the last import of Nextcloud profile pictures went |
| `web.config_applier` | The host is taking the web config editor's requests |

## Connections and sharing

| Check | What it answers |
|---|---|
| `servarr.connection` | Each configured arr app answers with its key, one result per app |
| `sharing.ics_feeds` | How the calendar feeds users shared with Istota are doing, as counts |
| `sharing.ocm` | A remote server can reach the Open Cloud Mesh receiver at `[site] public_hostname`, or without one at `[site] hostname` |
| `services.user_addresses` | Every ntfy and Karakeep server that users entered may be reached. Warns for one on a private address with no grant, with the [`[private_hosts]`](configuration/core.md#private_hosts) line to add, and for an address that cannot be used, as a count. It names the host and no user. Skipped where the master key is missing |

## Users and configuration

| Check | What it answers |
|---|---|
| `config.skill_overlays` | Every per-skill user overlay loads, or is named with the reason it does not |
| `skills.plugins` | Which [skill plugins](../how-to/extend/fix-a-plugin-that-does-not-load.md) loaded, with their distribution and package. `skills.plugins.problems` fails for an installed plugin that did not load, with the reason; `skills.plugins.wheels` fails for a wheel in `/app/plugins/src` that loaded as no plugin (never synced, or hidden by a distribution of the same name in the image); `skills.plugins.entry` warns for a `cli: true` plugin with no `__main__.py` |
| `skills.plugin_imports` | With `--deep` only: each loaded plugin's package imports in a child process, one result per plugin (`skills.plugin_imports.<skill>`) |
| `config.operator_persona` | Which persona is in force, and whether a shipped update is waiting to be merged |
| `users.email_address_uniqueness` | No email address is held by more than one user |
| `accounts.unmonitored` | Warns when an account that answers to a user or a group has nobody left to receive its notices, is an admin account, or does not answer unknown senders while email is on. Also when an account is set to send from its own address and its mail still leaves from the bot's, with the reason. Names the accounts. Absent when no account has either setting |
| `i18n.catalog` | How far system messages are translated into each language users chose, in counts; warns for strings the translator gave up on, which go out in English |

Checks report names and counts, never credential values.

## Used by

- [`istota doctor`](cli/istota.md#doctor)
- [How to check a new install](../how-to/install/check-a-new-install.md)
