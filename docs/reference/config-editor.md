---
sidebar_label: Configuration page
---

# The Configuration page

Admin > Configuration in the web app, at `/istota/admin/config`. It changes the keys in `config.toml`, the install's credential files and the admins file. Only an admin named in the admins file can open it.

## What a change goes through

The web app cannot write the configuration. It stores a request, and `istota-stack config-apply` on the machine carries it out. The request is taken by `istota-config-apply.path` when it is made, or by `istota-config-apply.timer`, which runs every five minutes. A request that the web app could store and not announce is found within an hour. `istota-stack update` and `provision.sh` install these units.

One request is open at a time. Credentials in it are encrypted with the master key until the machine takes it.

| State | Meaning |
|---|---|
| `pending` | Waiting for the machine. It can be cancelled |
| `taken` | Being checked and written |
| `building` | An image with Claude Code is being built, because the new settings need one. If the build fails, the request is refused |
| `applied` | Written, and the stack restarted |
| `unchanged` | There was nothing to change. Nothing was restarted |
| `refused` | A check failed. Nothing was written |
| `failed` | A step failed. The output says what was written before it. If anything was, the stack was restarted |
| `cancelled` | Cancelled before it was taken |

The machine checks the whole request before it writes anything. Then it writes the credentials and the admins, then `config.toml`, of which it keeps the newest ten previous versions as `config/config.toml.bak.<time>`, then a restored push signing key, and restarts the stack.

Finished requests are kept for 180 days, with a diff that shows no credential, and with the machine's output. The other admins get a notification when a change is applied or fails.

`istota doctor --only web.config_applier` warns when a request has been pending for ten minutes or taken for an hour.

## Confirmation

A change, and a backup with credentials, need the account password of the admin or a code sent to their sign-in address. Without mail on the install, only the password works. Where mail is set up and does not arrive, [`istota auth step-up-code`](cli/istota.md#web-login-identities) prints the code on the server. An admin with no email sign-in can do neither.

### Settings that need a typed confirmation

| Table | Settings |
|---|---|
| `[web]` | `auth`, `auth_new_browser_code`, `oauth2_provider`, `oauth2_client_id`, `oauth2_client_secret`, `oauth2_token_endpoint`, `oauth2_userinfo_endpoint`, `trusted_proxy_hops`, `auth_throttle_window_seconds`, `auth_throttle_max_email`, `auth_throttle_max_ip` |
| `[email]` | `outbound_approval_floor`, `outbound_approval_default`, `answer_unknown_senders_default`, `answer_senders_without_dmarc`, `confirm_sender_match`, `catchall_domain`, `send_as` |
| `[security]` | `sandbox_enabled`, `sandbox_ro_paths`, `passthrough_env_vars`, `scheduled_job_max_unapproved`, `skill_proxy_enabled`, `allow_unsandboxed_multi_user_vaults`, `enabled` and `extra_hosts` in `[security.network]`, `url_checks` in `[security.outbound]`, `enabled` and `enforce_reveal` in `[security.credential_broker]` |
| `[brain]` | `kind`, `fallback`, `room_selectable`, `extra_hosts` in `[brain.claude_code]`, and `base_url` in `[brain.native]` |
| `[providers.<id>]` | `base_url` |
| Others | `forge_users` in `[devbox]`, `enabled` in `[sharing.ocm]`, all of `[private_hosts]` |
| Admins | Any change to the list |

## What is refused

| Change | Rule |
|---|---|
| A value that Istota would discard | Refused, also when it was in the file before |
| `[web] auth` | Must keep `email`, and cannot be `none` |
| The admins | The list cannot be empty, must keep the admin who makes the change, and can name only users with a working email sign-in |
| A stale change | Refused when `config.toml` changed on the machine since the page was loaded. This covers `config.toml` only: a credential or an admins file written on the machine in between is overwritten for the names the request changes |
| A managed resource | Refused when a plan took it over since the request was made |
| Any change, while `config.toml` cannot be parsed | Refused until the file is corrected on the machine |

## Read-only settings

| Settings | Changed with |
|---|---|
| The paths that setup writes, such as `db_path` and `workspace_path` | Not changed on a running stack |
| `workspace_mount_path` | `istota-stack setup --force`, or `istota-stack localize-workspace` to move to local disk |
| `hostname` in `[site]`; `url`, `username`, `dav_prefix` and `app_password` in `[nextcloud]` | `istota-stack setup --force` |
| `public_hostname` and `tunnel` in `[site]` | [`istota-stack public-address`](cli/istota-stack.md#the-public-address), or Public Address in the Mac app's Settings |
| `enabled` and `port` in `[web]`; `network_subnet` in `[devbox]` | On the machine |
| `enabled` and `api_url` in `[browser]`; `enabled` and `url` in `[talk.signaling]`; `enabled` and `provider` in `[whatsapp]` | On the machine, since they choose which containers run |
| `skills_dir`; `gh_bin_path`, `glab_bin_path` and `tea_bin_path` in `[developer]`; `sidecar_command` in `[whatsapp.baileys]` | In `config.toml` on the machine, since the daemon runs what they name |
| The key that signs web sessions | `istota-stack put-files`. A new one signs everyone out |
| `[users.<id>]` | As text only, where it seeds a user who is not in the database. Per-user settings are on the Users page |
| A setting that an environment variable overrides | Where the variable is set |
| `[[default_briefings]]` | Retired. [How to migrate group briefings](../how-to/install/migrate-group-briefings.md) |

`host.env`, `.env`, TLS certificates, the persona and the other prompt files are not on the page.

## Managed resources

The configuration, the credentials and the admins can each be managed by something else. They are then read-only here. `config/managed.json` on the machine records it.

| Resource | Managed when | Released by |
|---|---|---|
| Configuration | A plan with `managed = true` under `[meta]` was applied | Applying it once with `managed = false` |
| Credentials | The Ansible role sets them in `istota_secrets` | Taking them out of the variable and running the play |
| Admins | The Ansible role sets them in `istota_admins` | The same |

A `managed.json` that cannot be read makes all three read-only until `istota-stack apply` writes it again.

A configuration that the role applies without `managed = true` can be changed here, and the page does not say that a role writes it. The next play replaces the change.

## Warnings about `config.toml`

The page lists keys that Istota does not know, retired keys, and credentials that are in `config.toml` while their file is set too, in which case the file wins. Each has a Remove button, apart from a key in an array of tables, which is removed in the text.

Every change rewrites the file, and comments in it are lost.

When a credential moves from `config.toml` to its own file, the next write also takes it out of the `config.toml.bak.<time>` files and `config.toml.pre-localize`, and the next database backup takes it out of the copies in `Backups/config/`. Nextcloud's own versions and trash can still hold an older copy.

## Used by

- [How to change the configuration from the web](../how-to/operate/change-configuration-from-the-web.md)
- [How to back up and restore the configuration](../how-to/operate/back-up-and-restore-the-configuration.md)
