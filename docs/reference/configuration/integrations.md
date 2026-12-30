---
sidebar_label: Integrations
---

# Integration settings

The services Istota works with outside its message channels: Nextcloud, Google, open sharing protocols, WordPress, the arr apps, code forges and the development containers. [`config.toml`](index.md) lists every table.

## `[nextcloud]`

See [Nextcloud](../nextcloud.md).

| Setting | Default | Description |
|---|---|---|
| `url` | `""` | The server's URL. A workspace is then required ([`workspace_path`](core.md#top-level-settings)) |
| `username` | `""` | The bot's user name |
| `app_password` | `""` | The bot's app password. On the stack, the secret file `istota_nextcloud_app_password` |
| `dav_prefix` | `""` | The folder of the bot's files that holds the workspace, put before every DAV and OCS path. Empty when the workspace is the root of those files. `istota setup` asks for it. A Nextcloud moved out of an old stack uses `"Shared Files"` ([how to move the bundled Nextcloud](../../how-to/install/move-the-bundled-nextcloud.md)) |
| `auto_share_bot_dir` | `true` | Share the bot's folder in the workspace with its user when the daemon starts. `false` where that user already sees it another way |
| `share_default_expire_days` | `14` | Days until a link that the bot creates expires. `0` sets no expiry |

### `[nextcloud.sharing]`

The most access a user may give the bot to their calendars and address books in Settings > Connections. It limits raising the access only. A share made by hand above the limit is shown as it is, and may always be lowered or removed.

| Setting | Default | Description |
|---|---|---|
| `calendars` | `"full"` | `"off"`, `"readonly"` or `"full"`. An unknown value is read as `"off"` with a warning, and `istota apply` refuses it |
| `contacts` | `"full"` | The same for address books |

## `[google_workspace]`

See [Google Workspace](../google-workspace.md).

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on the Google Workspace skill |
| `client_id` | `""` | The Google OAuth client's id |
| `client_secret` | `""` | Its secret. `ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET` overrides it |
| `scopes` | `["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/spreadsheets.readonly", "https://www.googleapis.com/auth/documents.readonly", "https://www.googleapis.com/auth/contacts.readonly", "https://www.googleapis.com/auth/contacts.other.readonly"]` | The most access a user may grant |

## `[sharing]`

Calendars and folders shared with Istota over open protocols. See [sharing](../sharing.md). A server on a private address, or on plain HTTP, needs a `sharing` grant in [`[private_hosts]`](core.md#private_hosts).

| Setting | Default | Description |
|---|---|---|
| `ics_poll_interval` | `900` | Seconds between reads of one calendar feed, at least 300 |
| `ics_max_bytes` | `2097152` | Largest feed read (2 MiB) |
| `ics_max_feeds_per_user` | `10` | Feeds one user may add. `0` allows none |
| `events_per_task` | `10` | Changes one attempt of a task may make to Istota's own calendar. `0` allows none |

### `[sharing.ocm]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Accept Open Cloud Mesh folder shares sent to `<user_id>@<hostname>`, on `[site] hostname`. That host must not be the one in `[nextcloud] url`, or the config does not load |
| `max_pending_per_user` | `20` | Offers that may wait for one user's answer |
| `pending_days` | `14` | Days after which an unanswered offer is declined, from the last time it was sent |
| `max_discovery_fetches_per_minute` | `30` | Requests to sending servers per minute, for all of them together |

## `[wordpress]`

| Setting | Default | Description |
|---|---|---|
| `max_upload_mb` | `25` | Largest file in one media upload |

Sites and their passwords are [credentials](../credentials.md) of each user. A site on a private address needs a `wordpress` grant in [`[private_hosts]`](core.md#private_hosts). See [WordPress](../wordpress.md).

## `[servarr]`

Sonarr, Radarr, Lidarr and Prowlarr, connected once for the whole install. See [servarr](../servarr.md). The skill is offered when at least one app has a table. A problem in these tables is a warning and never stops the daemon.

| Setting | Default | Description |
|---|---|---|
| `requesters` | `[]` | Users, besides admins, who may search, request with the defaults below, and see the queue and their own requests. Matched in any case. Empty leaves the skill to admins |
| `lookup_timeout_seconds` | `30` | Timeout of a search, which the app passes on to TMDB, TVDB or MusicBrainz. Must be above 0 |
| `release_search_timeout_seconds` | `120` | Timeout of a release search (`why --releases`) and an indexer test (`indexers --test`). Must be above 0. A value that leaves less than 60 seconds of the skill's own timeout gets a warning |

### `[servarr.apps.<app>]`

`<app>` is `sonarr`, `radarr`, `lidarr` or `prowlarr`. `bazarr` is reserved and ignored. Any other name is ignored with a warning.

| Setting | Default | Description |
|---|---|---|
| `url` | required | Base URL, with the app's own URL base, such as `http://192.168.1.10:7878`. A table without it is left out |
| `api_key` | required | The app's API key (Settings > General > Security). On the stack, the secret file `istota_servarr_<app>_api_key`, read as `ISTOTA_SERVARR_<APP>_API_KEY`, which overrides this. The app is left out until it has one |

An app on a private address, or on plain HTTP, needs a `servarr` grant in [`[private_hosts]`](core.md#private_hosts). It must not be in `[security.network] extra_hosts`: the skill reaches it from outside the sandbox, and such an entry would let every task's shell reach it as well.

### `[servarr.defaults.<app>]`

What a request uses when no option names a value, which for a requester is always.

| Setting | Apps | Description |
|---|---|---|
| `quality_profile` | sonarr, radarr, lidarr | Name of the quality profile |
| `root_folder` | sonarr, radarr, lidarr | Path of the root folder on the app's machine |
| `metadata_profile` | lidarr | Name of the metadata profile |
| `minimum_availability` | radarr | `tba`, `announced`, `inCinemas` or `released`, which is the default. No option sets it |
| `monitor` | sonarr, lidarr | What is monitored; `all` by default. Sonarr, for a new show: `all`, `future`, `missing`, `existing`, `firstSeason`, `lastSeason`, `pilot`, `none`. Lidarr, for a whole artist: `all`, `future`, `missing`, `existing`, `latest`, `first`, `none` |

Without a value, an app with exactly one profile or folder uses it, and otherwise the request answers `choice_required`. A name that the app does not have is reported as `stale_default`. A setting that does not apply to its app is ignored with a warning.

## `[developer]`

Git repositories, forges and code review. For admins, and for users an admin [gives the permission](../../how-to/operate/manage-users.md#let-the-bot-write-code-for-a-user) `develop`. Each user [connects their own account](../../how-to/connect/connect-a-git-account.md), which has the token, the default owner and the reviewer.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on the developer skill |
| `repos_dir` | `""` | Root of the repositories. Required for the skill. A clone is `{repos_dir}/{user_id}/{namespace}/{project}.git`, with its worktrees beside it. A task sees only `{repos_dir}/{user_id}`. The root must exist and belong to the daemon's user; the rest is created. A tree from before user directories is moved with [`repos_relocate`](../../how-to/operate/upgrade-from-an-old-release.md#if-you-set-repos_dir-by-hand) |
| `gitlab_url` | `"https://gitlab.com"` | The GitLab instance that the form suggests, and that a task without an account reads public repositories from. An account on this host needs no [grant](core.md#private_hosts), whatever its address. A user name or password in the URL fails the load |
| `github_url` | `"https://github.com"` | The same for GitHub |
| `gitea_url` | `""` | The same for Gitea or Forgejo, which has no public default. A token goes in a user's account, never here |
| `author_credit` | `""` | Text added at the end of every commit message, such as a `Co-Authored-By:` line |
| `forge_cli_extra_denied` | `[]` | More commands that `gh`, `glab` and `tea` refuse, written as typed (`"gh repo delete"`). Without a program's name it applies to all three |
| `forge_cli_permit` | `[]` | Built-in refusals to lift. Each entry removes a protection. A command's other names, such as `gh secret remove` for `gh secret delete`, need an entry of their own. One that matches no refusal gets a warning |
| `gh_bin_path` | `"/usr/local/bin/gh"` | The real `gh`, which the [wrapper](../stack.md#files) starts. Another path is used as written. With the default, the image's `/usr/local/lib/istota_forge/gh` and then `gh` on the daemon's `PATH` are tried too |
| `glab_bin_path` | `"/usr/local/bin/glab"` | The same for `glab` |
| `tea_bin_path` | `"/usr/local/bin/tea"` | The same for `tea`, the Gitea and Forgejo client |
| `worktree_reap_enabled` | `true` | Remove a worktree when all its commits are upstream, squashed and rebased ones included, it has no changed, untracked or ignored files, it is not locked, and it has been idle for the time below. Upstream is what the last developer task fetched. `git worktree lock` keeps one. Runs every `[scheduler] worktree_reap_interval` |
| `worktree_retention_hours` | `24.0` | Idle hours before that, at least 1. This is all that protects a worktree a task is using |
| `devbox_proxy_enabled` | `true` | Run the proxy that gives the devboxes of `[devbox] forge_users` their user's own forge tokens, and every devbox the name and email for its user's commits |
| `devbox_proxy_socket_dir` | `"/var/run/istota"` | Where its sockets are, one directory per user |
| `devbox_proxy_audit_log` | `""` | File for its audit log. Empty logs to the journal only |

A task keeps large throwaway files in `<repos_dir>/<user>/scratch-<task id>/`. Every half hour the daemon removes the ones whose task has completed, failed or been cancelled, or is no longer in the database. A task that waits for a confirmation keeps its directory.

`gh`, `glab` and `tea` take their refusals, forge addresses and program paths from a file the daemon writes, in the sandbox and in a devbox alike, and not from the environment. Without a usable forge address they refuse to run and do not fall back to a public host.

### Retired account settings

These described the one account that admins shared. They can still be set, and all but one are read once.

| Setting | Default | Copied to the user's account as |
|---|---|---|
| `gitlab_token` | `""` | Access token. On the stack, the credential file `istota_developer_gitlab_token` |
| `gitlab_username` | `""` | Username |
| `gitlab_default_namespace` | `""` | Default namespace |
| `gitlab_reviewer` | `""` | Reviewer |
| `gitlab_reviewer_id` | `""` | Nothing. No part of Istota reads it |
| `github_token` | `""` | Access token. On the stack, `istota_developer_github_token` |
| `github_username` | `""` | Username |
| `github_default_owner` | `""` | Default owner |
| `github_reviewer` | `""` | Reviewer |

- At the first start with a token whose address is https, the daemon copies the token and the names beside it to every admin, and to every user in `[devbox] forge_users`, who has no account for that forge.
- After the copy nothing reads them. A new value has no effect, and a user who disconnects the copy does not get it again. To give the bot another token, see [How to connect a Git account](../../how-to/connect/connect-a-git-account.md#for-the-operator-replace-a-token-from-the-config).
- A token for a server on plain http is not copied, and no task uses it.

`istota doctor --only developer.forge_accounts` says whether a token was copied and can be removed.

### `[developer.review]`

The `code_review` skill: one reviewer reads the change, and the code around it in a copy of the reviewed commit under `{temp_dir}/.review/`. Where the copy or the sandbox cannot be made it reads the change alone, and `reviewer.tools` in the result says so.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | `false` turns reviews off. A workflow that asks for one is told it is not available and goes on |
| `model` | `"smart:high"` | Alias or model, with an effort if wanted |
| `file_budget` | `8` | Files the reviewer may read besides the changed ones |
| `snapshot_max_bytes` | `104857600` | Size of the copy (100 MiB). Changed files go in first, and what does not fit is listed as skipped |
| `snapshot_max_file_bytes` | `2097152` | Largest file in the copy (2 MiB) |
| `max_diff_chars` | `200000` | Characters of the change in the prompt. The copy has all of it |
| `timeout_seconds` | `480` | Seconds for one review. Lowered to fit under the skill's own timeout |
| `max_calls_per_task` | `8` | Reviews in one task. One that is refused or skipped before a model is asked does not count. Over the limit a review answers `skipped`. `0` or less allows none |

`file_budget`, `snapshot_max_bytes` and `snapshot_max_file_bytes` must be above 0; any other value is refused with a warning and the default kept. `bughunt_model` is read as `model` when that is not set. `conformance_model`, `both_agents_threshold_lines`, `boundary_patterns`, `max_context_chars`, `max_file_chars`, `max_callers_per_symbol` and `max_need_files` are retired and ignored.

### `[developer.container]`

The connection that runs builds in a user's [devbox](#devbox). A user's builds go there when `[developer] enabled`, `[developer] repos_dir` and `[devbox] enabled` are all set and `[devbox] users` lists the user. Otherwise they run in the task's sandbox.

| Setting | Default | Description |
|---|---|---|
| `exec_socket_dir` | `"/run/istota-exec"` | Parent of the sockets, which are `{exec_socket_dir}/{user_id}/exec.sock`. An absolute path |
| `connect_timeout_seconds` | `5.0` | Seconds to wait for a connection |
| `idle_timeout_seconds` | `3600` | Seconds without traffic after which the container closes a connection. A lower value can end a long build step that prints nothing |
| `shim_commands` | `["npm", "npx", "pnpm", "yarn", "node", "uv", "uvx", "pip", "pip3", "cargo", "rustc", "rustup", "go", "bundle", "gem"]` | Commands that run in the container instead of the sandbox |

- A listed command need not be installed in the container. `cargo`, `rustc` and `rustup` are not in the image; they are installed when needed, and a `devbox reset` removes them. A command that is missing says so and exits with 120.
- `python`, `python3`, the shells, `env`, `git`, `gh`, `glab`, `tea` and `istota-skill` are refused here, because the sandbox needs its own.
- `make` is not in the list. With it, every command a Makefile starts runs in the container, `git`, `gh` and `python3` included. Without it, a recipe that calls a program by its path, such as `./node_modules/.bin/<tool>`, runs it in the sandbox.
- The container's user must have the daemon's uid, 10001 on the stack. With another one the container cannot write to the worktrees, or the daemon cannot delete what it wrote there, and no error message names the cause.
- `backend` is retired and ignored with a warning. To keep builds out of the container, set `[devbox] enabled = false`.

`istota doctor --only developer.container` checks the settings against the running daemon, the connection, the uid and the repositories' path on both sides, the package cache in the container, and the clean-up of its commands.

## `[devbox]`

A Linux container for each listed user, in which the bot installs packages and builds software. [How to run devboxes](../../how-to/operate/run-devboxes.md) sets one up, and [the stack](../stack.md#devboxes) lists what each contains.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on the devbox skill for the listed users, and with `[developer]` set up, their builds in the container |
| `users` | `[]` | The users who get one. Everyone else is not offered the skill, and their builds run in the task's sandbox. An empty list is nobody |
| `forge_users` | `[]` | The users whose devbox may fetch the tokens of their own Git accounts, whether or not they have the `develop` permission. Any code in that devbox can read and copy them, so a token should allow as little as possible. A task's own `git`, `gh`, `glab` and `tea` do not need this. A build that clones a private dependency does |
| `container_prefix` | `"devbox-"` | A container is named `{prefix}{user_id}` |
| `max_output_bytes` | `102400` | Most output returned from each stream of a command |
| `mem_limit` | `"4g"` | Memory of one container |
| `cpus` | `2.0` | CPUs of one container |
| `pids_limit` | `512` | Processes of one container |
| `disk_limit` | `"25%"` | What one user's home volume and repositories may take together: a percentage of the machine's disk, or a size such as `"20g"`. `"0"` is no limit |
| `disk_min_free` | `"10%"` | Free space on the machine's disk below which devbox commands are stopped, in the same form. `"0"` is no limit |
| `log_max_size` | `"10m"` | Size at which a container's log rotates |
| `log_max_file` | `3` | Log files kept per container |
| `network_subnet` | `"172.30.0.0/24"` | The network of the devboxes. The machine drops traffic from this range to metadata, link-local, RFC 1918 and CGNAT addresses, so both must name the same range |

The two disk limits stop a running command. They delete nothing. The server in the container checks them while a command runs, and stops every command in that container at once, because nothing says which of them wrote the files. A command that starts over a limit may add 256 MB, so one that frees space can run. Each command may, so several in a row can go further over. A very fast write can pass `disk_limit` before it is measured. What a command writes outside the home and the repositories, such as in `/tmp`, counts only toward `disk_min_free`. The limits guard against accidents: they are kept by a server that runs as the same user as the commands, so a program can stop it.

The container runs with no capabilities and with `no-new-privileges`, so nothing in it can become root, and `sudo` and `apt install` do not work there. See [the development container](../../explanation/security.md#the-development-container).

A reset empties `/home/dev`, if it is a mount point, and restarts the container. No Docker socket and no `docker` program is given to a task. `docker_cli`, `docker_socket`, `exec_timeout_seconds` and the `api_proxy_*` settings are retired and ignored.

## Used by

- [How to run devboxes](../../how-to/operate/run-devboxes.md)
- [Nextcloud](../nextcloud.md), [Google Workspace](../google-workspace.md), [sharing](../sharing.md), [WordPress](../wordpress.md) and [servarr](../servarr.md)
