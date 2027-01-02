---
sidebar_label: Security
---

# Security settings

The `[security]` tables: the task sandbox, the proxies around it, credentials and purchases. [The task sandbox](../sandbox.md) lists what these settings switch on, and [about Istota's security](../../explanation/security.md) says why. [`config.toml`](index.md) lists every table.

## `[security]`

### Sandbox

| Setting | Default | Description |
|---|---|---|
| `sandbox_enabled` | `true` | Run every task in a bubblewrap sandbox. Linux only. While it is on, a daemon on Linux that cannot build the sandbox does not start. With it off, tasks run with no isolation ([without the sandbox](../sandbox.md#without-the-sandbox)) |
| `passthrough_env_vars` | `["LANG", "LC_ALL", "LC_CTYPE", "TZ"]` | Variables of the daemon that a task's environment also gets. A shell-startup variable, such as `BASH_ENV`, or a model credential is ignored with a warning |
| `sandbox_ro_paths` | `[]` | More paths to mount read-only in every sandbox. Everything below an entry becomes readable to tasks, so an entry should be as narrow as possible. The database directories are covered after this list is applied |
| `sandbox_cache_dir` | `""` | Root of the package caches (`uv`, `npm`, `XDG_CACHE_HOME`) where `[developer]` is not set up. Each user gets `{root}/{user_id}`. Not read when `[developer] enabled` and `repos_dir` are set: the cache is then `{repos_dir}/{user_id}/.package-caches`. Empty, with no `[developer]`, keeps caches in memory for one task. The root must exist and be writable. A path that is relative, missing, not writable, under a database directory, or at or above something the sandbox mounts (`temp_dir`, `~/.cache`, `~/.local`, `repos_dir`) is ignored with one warning |
| `sandbox_cache_sweep_enabled` | `true` | Clean the package caches every `[scheduler] sandbox_cache_sweep_interval` with `uv cache prune` and `npm cache verify`, and with the tools' `clean` commands when a cache is still over the limit below. Where the image has no npm, its cache is only removed when over the limit. A user with a task running is skipped, and a cache that belongs to no configured user is reported and left |
| `sandbox_cache_max_gb` | `10.0` | Limit for one user's cache directory, at least 1. One large `uv sync` can write about 1.8 GB. What another tool puts there counts too, and is reported rather than deleted |

### Skill and network proxies

| Setting | Default | Description |
|---|---|---|
| `skill_proxy_enabled` | `true` | Run skill commands outside the sandbox and give each only its own credentials. Required wherever `sandbox_enabled` is on, [below](#turning-the-skill-proxy-off) |
| `skill_proxy_timeout` | `300` | Seconds one skill command may run. Never more than `skill_client_wait_seconds` minus 30 |
| `skill_client_wait_seconds` | `600` | Seconds a task waits for a skill command's answer. Every skill timeout is capped at this minus 30, so one over 570 seconds needs this raised too |
| `skill_proxy_max_connections` | `64` | Connections one task may hold open. One more is refused as busy |
| `skill_proxy_max_concurrent` | `8` | Skill commands one task may run at once. The next waits for a free place, for what is left of `skill_client_wait_seconds` after its own timeout and 30 seconds, and is then refused as busy |
| `skill_proxy_max_output_mb` | `16` | Output one skill command, `command:` job or `shell-command` check may produce. Over it, the command is killed and nothing is returned |
| `network_proxy_max_connections` | `128` | Connections one task may hold open on the network proxy. One more gets a 503 |

### Stored credentials

[Credentials](../credentials.md) describes the store and the broker.

| Setting | Default | Description |
|---|---|---|
| `vault_fetch_limit_per_task` | `10` | How many different stored credentials one attempt of a task may read. Reading one again on the same channel is free, and a whole entry counts once. A name that does not exist or is refused counts each time. Listing names is free. `0` is unlimited |
| `vault_writes_per_task` | `3` | Requests one attempt may make to create a credential (`istota-credential new`), refusals included. `0` lets tasks create none; it never means unlimited |
| `alias_mints_per_task` | `3` | Requests one attempt may make for an [alias address](messaging.md#emailalias) or an [address for feeds](../modules/feeds.md#addresses), refusals included. `0` lets tasks make none. It needs the skill proxy: without it, tasks make none |
| `allow_unsandboxed_multi_user_vaults` | `false` | Use stored credentials with several users and no working sandbox. Every task then runs as one system user, and a task of one user can read the credentials of another. It takes a restart |
| `credential_history_days` | `180` | Days an old version of a credential is kept, up to ten per field. A value under 1 is ignored with a warning, and the default applies |
| `credential_audit_days` | `365` | Days the record of credential use is kept. A value under 1 is ignored in the same way |
| `credential_exports_per_day` | `3` | Exports one user may make in the web app in 24 hours. A value under 1 counts as 1 |
| `credential_backup_retention` | `30` | Scheduled credential backups kept |

### Jobs and purchases

| Setting | Default | Description |
|---|---|---|
| `scheduled_job_max_unapproved` | `"public"` | The most network access a new scheduled job gets without approval: `limited`, `public` or `full`. A job that asks for more runs as `limited` and asks its owner. An unknown value is read as `limited`. **With `full`, any task that can write a user's `CRON.md` can make a job with full access and no approval.** See [network access of a job](../files/cron-md.md#network-access) |
| `wallet_requests_per_task` | `3` | [Purchase](../wallet.md) requests one task may make, retries included. `0` allows none |
| `wallet_fills_per_purchase` | `3` | Checkout fills one approved purchase may use. `0` allows none |
| `wallet_authorization_minutes` | `30` | Minutes an approved purchase stays usable, 5 to 240 |

`sandbox_admin_db_write` is retired and ignored with a warning. No task has a database mounted, an admin's included.

### Turning the skill proxy off

`skill_proxy_enabled = false` with the sandbox on leaves every configured credential in the task's environment, where the model can read it. It also leaves skill commands inside the sandbox, where the databases are hidden, so they refuse to run. The daemon warns about it when it starts.

### Checks

| `istota doctor --only` | Reports |
|---|---|
| `security.sandbox_effective` | Whether the sandbox can be built here |
| `security.sandbox_credentials` | The sandbox and skill proxy settings together, and whether the sandbox is in force. Skipped with both off |
| `security.room_scope_confinement` | A shape where a guest's turn can still reach the host's files |
| `security.task_cgroups` | Whether each task gets its own cgroup |
| `runtime.task_control_dir` | A mount that overlaps the control directories |
| `security.egress_open_jobs` | Jobs that run with full access |

## `[security.skill_proxy_timeouts]`

A timeout for one skill, in seconds, in place of `skill_proxy_timeout`. The key is the skill's name. A value may be lower or higher, and the cap of `skill_client_wait_seconds` minus 30 applies to it too.

```toml
[security.skill_proxy_timeouts]
browse = 90
```

`code_review` has 540 seconds when it has no entry here, whatever else the table holds.

## `[security.network]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Give each task a network of its own, whose only way out is a proxy with an allowlist ([network access](../sandbox.md#network-access)) |
| `allow_pypi` | `true` | Allow PyPI |
| `extra_hosts` | `[]` | More hosts to allow every task, as `host:port`. An entry may be a private, loopback or link-local address. No Anthropic host is allowed by default, so a task that calls its API from Bash needs `api.anthropic.com:443` here. To open one public site to chats and to jobs with full access, an admin can [allow it](../sandbox.md#allowed-and-blocked-sites) instead, without a restart. A site that an admin blocked stays closed, also when it is listed here |

`private_hosts` in this table is retired and ignored with a warning. The top-level [`[private_hosts]`](core.md#private_hosts) is a different permission.

## `[security.outbound]`

What happens to a web address that a task put together itself and that [fails a check](../sandbox.md#checks-on-addresses). It applies to what the WebFetch tool and the browser open. A restart makes a change take effect. Read [the counts of your install](../../how-to/operate/review-task-traffic.md#turn-on-holding) before you set `hold`.

| Setting | Default | Description |
|---|---|---|
| `url_checks` | `"record"` | `record` counts the address and opens it. `hold` asks the user first, or [refuses it](../sandbox.md#when-an-address-is-held) when nobody can be asked. A value that is neither is read as `hold`, with a warning |
| `url_classifier` | `false` | With `hold`, ask a small model before the user. It can clear an address, except one with a private value in coded form. What the user asked for and the address go to the model provider |
| `url_classifier_model` | `"classifier"` | The model that is asked |
| `url_classifier_timeout_seconds` | `15.0` | How long to wait for its answer. At least 1. No answer clears nothing |

A task held to its approved hosts, a public job and the research for a briefing are not checked this way.

## `[security.credential_broker]`

The broker puts a credential into a request on its way out, for the hosts that credential is bound to, so that a task can use it without holding it. It needs the sandbox and the network proxy. See [credential broker](../../explanation/credentials.md#how-the-bot-uses-a-password-it-cannot-see).

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` on Linux with `sandbox_enabled` and `[security.network] enabled`, otherwise `false` | Turn the broker on. The default is worked out only when the key is absent |
| `enforce_reveal` | the value of `enabled` | Refuse to show a task the value of a stored credential for which "Tasks may read the secret" is off (`istota-credential get` and `run`), and of any other credential (`env`). `false` shows it and logs each time (`credential_reveal`, `action=would_refuse`). A stored credential's [access](../credentials.md#access) is checked either way. No effect while the broker is off |
| `scan_max_bytes` | `1048576` | How much of a request body is scanned, counted unpacked. A larger response is streamed, with values still removed |
| `leaf_validity_hours` | `24` | Lifetime of the certificates the broker makes for each host |

`scan_max_bytes` and `leaf_validity_hours`, `skill_proxy_max_connections`, `skill_proxy_max_concurrent`, `skill_proxy_max_output_mb`, `network_proxy_max_connections` and `sandbox_cache_max_gb` must be more than 0. Any other value is refused with a warning and the default kept.

## Used by

- [The task sandbox](../sandbox.md)
- [Credentials](../credentials.md)
- [How to run devboxes](../../how-to/operate/run-devboxes.md)
