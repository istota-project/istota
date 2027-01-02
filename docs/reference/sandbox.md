---
sidebar_label: Task sandbox
---

# The task sandbox

Every task's tools run in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox of their own. This page lists what the sandbox shows, what it hides, what a task may ask for from outside it, and where it may connect. [About Istota's security](../explanation/security.md) says why, and what stays open.

It applies on Linux with `[security] sandbox_enabled = true`, the default.

## What runs in it

There is one tool server for each attempt at a task, and it is in the sandbox. It runs every Read, Write, Edit, Grep, Glob, Bash, BashOutput and KillShell call, on either brain. The `claude` program itself runs outside, with its own tools that act on the machine denied, and reaches the tool server through one MCP server. Each run of it gets a fresh configuration directory, so your own `~/.claude/settings.json` does not apply to tasks. WebFetch and WebSearch are not in the sandbox.

`command:` jobs in `CRON.md`, a job's `precheck` and `shell-command` checks in `HEARTBEAT.md` run in the same kind of sandbox, with the same split of the environment and the same proxies.

The sandbox has its own mount and PID namespaces, and its own network namespace when `[security.network] enabled = true`. Nested user namespaces are off where bubblewrap supports that (0.8 or later). A task's processes are also in a cgroup, where [the task limits](configuration/scheduler.md#per-task-cgroups) on memory, swap, processes and CPU apply.

| Limit | Value |
|---|---|
| A foreground Bash call that names no `timeout` | Stopped after 120 seconds |
| A foreground Bash call that names one | At most the task's own, `[scheduler] task_timeout_minutes` |
| A background job | No timeout unless the call names one. It ends with the attempt |
| Background jobs running at once | 8 |
| Grep | Checks a 120-second deadline between files, and returns what it found so far |

A command blocked in a read on a FUSE mount survives its kill until the read returns. The call still comes back as timed out.

## What a task sees

| Path | Access | When |
|---|---|---|
| `/usr`, with `/bin`, `/lib`, `/lib64` and `/sbin` | Read-only | Always |
| In `/etc`: `ssl`, `ca-certificates`, `alternatives`, `resolv.conf`, `hosts`, `nsswitch.conf`, `ld.so.cache`, `localtime`, `passwd`, `group` | Read-only | Always |
| `/proc`, `/dev` | Its own | Always |
| `/tmp` | Its own, empty at the start of each attempt. It is memory, not disk, and holds at most `[scheduler] task_tmp_max_mb` (512 MB). A write past that fails with "No space left on device" | Always |
| Istota's Python environment and source | Read-only | Always |
| The task's temporary directory | Read-write | Always |
| `.developer` and `.istota` in it, which hold the credential helpers and the `gh`, `glab` and `tea` policy | Read-only | When they exist |
| The task's control directory: the prompt files and copies of its attachments | Read-only | Always |
| Its own two proxy sockets | Read-only | When that proxy is on |
| The user's workspace, `Users/<id>/` | Read-write | Unless files are withheld |
| The room's folder, `Channels/<token>/` | Read-write | Unless the room's notes are withheld, as for a public job |
| `Groups/<id>/`, for each group the task may use | Read-write. All users is read-only unless the user is an admin | Not for a guest, someone else's mail or a text message |
| Linked resources (`istota resource`) | As the resource says | Unless files are withheld |
| The user's repositories, `<repos_dir>/<id>/`, with the package cache in them | Read-write | A user with the permission `develop`, with the developer skill on and not withheld |
| A package cache under `sandbox_cache_dir` | Read-write | When that is set and the row above does not apply |
| The Hugging Face model cache | Read-only | When it exists |
| The directory of the user's devbox socket | Read-write | When a devbox is configured, the developer skill is authorized and devbox is not withheld |
| Each path in `[security] sandbox_ro_paths` | Read-only | None by default |

A linked resource is opened without following a symbolic link in any part of its path, and mounted from what was opened. One that is not a directory or a regular file reached that way is left out. With a bubblewrap that cannot mount from an open file, every linked resource is left out, and `istota doctor` warns under `security.linked_resource_binds`.

## What is hidden

| Path | How |
|---|---|
| The directory of the framework database, `/data/db` on the stack. It also holds session transcripts and the credential broker's certificate authority | Covered by an empty, read-only tmpfs, mounted last |
| The root of the users' module databases (health, money, location, feeds and briefings) | The same |
| `/run/istota-rclone`, the control socket of the Nextcloud mount, in full Nextcloud integration | The same |
| `/data/config`, with `config.toml`, the guidelines and the admins file | Not mounted |
| `/data/.secret_key` and the credential files in `/run/secrets` | Not mounted |
| Other users' workspaces, repositories and temporary directories | Not mounted |
| Other rooms' folders, and the bot's `Talk/` folder of attachments | Not mounted |
| Another task's control directory, the same user's included | Not mounted |
| The Docker socket | Not mounted, and no `DOCKER_HOST` is set. A `docker` program that is in `/usr` fails to connect |
| The credential sockets of the devboxes | Not mounted |

Admins are no exception. An admin's task sees no other user's folder and no other user's repositories.

A mask covers a path and does not revoke it. Paths in `sandbox_ro_paths` are mounted before the masks, so a broad entry is covered where a mask applies and exposes everything else below it. Istota warns when it loads an entry that overlaps the control directories. A database directory that contains the workspace or the source tree is not masked, and the log says so.

The database snapshots are in the workspace's `Backups/`, outside every user's own folder, and the Chrome profiles are in the browser container's own volume. No task sees either.

## The environment

Every task starts from a minimal environment:

- `PATH`, `HOME`, `PYTHONUNBUFFERED`, `USER`, `LOGNAME`
- the names in `[security] passthrough_env_vars`: `LANG`, `LC_ALL`, `LC_CTYPE` and `TZ` by default. An entry that names a shell-startup variable, such as `BASH_ENV`, or a model credential is ignored with a warning
- `ISTOTA_CLI_AUTH` (the sign-in mode, not a credential), `ISTOTA_ADMINS_FILE`, `ISTOTA_CONFIG_PATH` and `SHELLOPTS=pipefail`

Values that belong to the task are added to that, less the credentials below. No task environment holds the `claude` program's credential or a model provider's key.

## Credentials

With `[security] skill_proxy_enabled = true`, the default, secret variables are taken out of the task's environment. The skill proxy, outside the sandbox, gives each skill command the ones that skill declares and no others.

Every variable that a skill's manifest marks `sensitive` is taken out:

- `CALDAV_PASSWORD`, `CARDDAV_PASSWORD`, `NC_PASS`, `ISTOTA_NEXTCLOUD_APP_PASSWORD`, `SMTP_PASSWORD`, `IMAP_PASSWORD`
- `KARAKEEP_API_KEY`, `TUMBLR_API_KEY`, `NTFY_TOKEN`, `NTFY_PASSWORD`
- `GITLAB_TOKEN`, `GITHUB_TOKEN`, `GITEA_TOKEN`, `GOOGLE_WORKSPACE_CLI_TOKEN`, `GOOGLE_CONTACTS_TOKEN`, `GOOGLE_CONTACTS_SCOPES`, `MONARCH_SESSION_ID`, `MONARCH_CSRFTOKEN`, `RELICS_SHARE_TOKENS`
- the sensitive variables of an installed [skill plugin](plugin-packages.md#environment-variables)

A skill may use a credential when that credential exists for this user, whether or not the skill was picked for the prompt. A fallback value that only the daemon's environment holds does not authorize a skill for every user.

### Asking for a value by name

`istota-credential env <VAR>` asks the proxy for one value. While the credential broker enforces reveal, which is the default, every such request is refused. The reason is `credential_brokered` for a value the task could otherwise have, and `not_authorized_credential` or `credential_not_present` for the others.

With `[security.credential_broker] enforce_reveal = false`, a task can ask by name for the Karakeep, Tumblr, ntfy, Monarch and Google values above when they exist for its user, and the forge tokens of that user's own Git accounts. These are refused either way:

- the bot's own mailbox, calendar, contacts and Nextcloud passwords
- `ISTOTA_SECRET_KEY`, the master key, which no skill command's environment holds either
- model credentials, and the outbound proxy settings given to the one skill that calls a model
- the servarr API keys and the browser API token
- any variable of a skill plugin

[Stored credentials](credentials.md#stored-credentials) has the rules for the ones that users add.

### Who may use the socket

A proxy socket has mode 0600, and only the task's own is mounted in its sandbox. The two are named `istota-proxy-<pid>-<task>.sock` and `istota-net-<pid>-<task>.sock`, with the process ID of the program that made them. The proxy also asks the kernel which process connected, and serves it only when it descends from a process the task registered. Each registered process is tied to its start time. A background process whose parent has exited is refused. The network proxy does the same.

Without the sandbox, one task can still change a file that another task runs, and so act inside it. Where the kernel lets one process of a user attach to another (`kernel.yama.ptrace_scope = 0`), it can read that task's memory too. `istota doctor` warns about that shape under `security.proxy_peer_check`. It fails on a platform where the connecting process cannot be read, since the proxy then refuses every connection.

### Host paths

A skill command runs outside the sandbox, so its path arguments are checked first. A read must be in the user's workspace, the room's folder, the task's temporary directory or the task's attachments. A write, or a file that leaves the machine, has a narrower set. The path is then opened without following a link. A refusal has `reason: host_path_refused`. The `google_workspace` skill's arguments go to another program and are scanned rather than declared, which is a weaker check. [A skill plugin](plugin-packages.md#path-arguments) has to make these checks itself.

### Limits

| Limit | Default | Setting in `[security]` |
|---|---|---|
| Open connections of one task | 64 | `skill_proxy_max_connections` |
| Skill commands running at once | 8 | `skill_proxy_max_concurrent` |
| Output of one command | 16 MB | `skill_proxy_max_output_mb` |
| Run time of one command | 300 seconds | `skill_proxy_timeout` |
| Size of one request, and the time it may take to arrive | 4 MiB and 10,000 arguments, 30 seconds | Fixed |

Skill commands run in the task's cgroup, so its memory, process and CPU limits cover them. A task that uses a heavy skill may need a higher memory limit. When a task ends, the proxy closes its connections and kills any command still running.

### Refusals

A refusal's `reason` goes back to the task. The common ones:

| `reason` | Means |
|---|---|
| `peer_not_in_task` | The process that connected is not the task's |
| `unknown_skill` | No such skill, or not one this task may run. The answer lists `authorized_skills` |
| `egress_not_approved` | The skill sends data out, and the owner of this unattended task has not approved it |
| `not_authorized_credential` | The credential is not in this task's allowed set |
| `credential_not_present` | It is allowed, and has no value |
| `credential_brokered` | Tasks may not read its value |
| `vault_credential_not_present` | No stored credential of that name |
| `vault_credential_limit` | More than `vault_fetch_limit_per_task` stored credentials read |
| `vault_write_limit` | More than `vault_writes_per_task` requests to create a credential |
| `alias_mint_limit` | More than `alias_mints_per_task` requests for an alias address or an address for feeds |
| `proxy_busy` | Too many connections or commands at once |
| `request_too_large` | The request is over its size limit |

The first five are logged as warnings with the task's id. `proxy_busy` and `request_too_large` are not logged.

```
proxy_rejected task_id=42 type=skill skill=evil_skill reason=unknown_skill
proxy_rejected task_id=42 type=credential name=NC_PASS reason=not_authorized
```

In the log the first five are `peer`, `unknown_skill`, `egress_not_approved`, `not_authorized` and `not_present`. The [log lines on skills](skills.md#what-is-loaded) show which skills the task had.

## Network access

With `[security.network] enabled = true`, the default, the sandbox has no network of its own. Programs in it reach the outside through a proxy that allows a list of `host:port` pairs, matched exactly, with no wildcards.

| Hosts, port 443 unless it says otherwise | When |
|---|---|
| `pypi.org`, `files.pythonhosted.org` | `allow_pypi = true`, the default |
| Each entry of `extra_hosts`, at the port it names | In every task |
| Each [site approved for the user's chats](#sites-approved-for-a-users-chats) | In the user's own turns, except by text message |
| Each [site allowed for everyone](#allowed-and-blocked-sites) | In the same turns, and in the user's own jobs with full access |
| The hosts of the user's Git accounts. For a forge without one, the host of `[developer] gitlab_url`, `github_url` or `gitea_url` | The developer skill is on and authorized |
| `api.github.com`, `results-receiver.actions.githubusercontent.com` | The same, with GitHub at github.com. The second serves job logs |
| `registry.npmjs.org`, `index.crates.io`, `static.crates.io` | The developer skill is on and authorized |
| The host of `[nextcloud] url` | The nextcloud skill is authorized |
| `www`, `oauth2`, `sheets`, `docs`, `drive`, `calendar-json`, `chat`, `gmail`, `people` and `admin`, each `.googleapis.com` | The google_workspace skill is authorized |

The developer skill is authorized in every task of a user who [may have the bot write code](../how-to/operate/manage-users.md#let-the-bot-write-code-for-a-user), also without a Git account, and not only in tasks about code.

A [site that an admin blocked](#allowed-and-blocked-sites) is refused also when it is on the list.

No Anthropic host is on the list. A task that calls Anthropic's API from Bash needs `api.anthropic.com:443` in `extra_hosts`.

### What each task may reach

| Task | Its reach |
|---|---|
| Your own turn on the web, in Talk, by mail or in WhatsApp, and a task from the command line | Open |
| The web research for a briefing or a shared block | Open, and it holds nothing private |
| A public job | Open, and it holds nothing private |
| A job on full access | Open |
| Any other scheduled job, and every assignment's wake | Limited to what its owner approved |
| A line in `TASKS.md` | Limited, and nothing can be approved for it |
| A personal briefing | Limited, and its model has no tools. Istota gathers the sources before |
| A `shell-command` health check | The operator's hosts |
| A guest's turn, mail that somebody else wrote, a text message | Set by [what the task has at all](#tasks-with-less) |

A subtask, and a task run again with `!retry`, has the reach of the one it came from. If Istota cannot read what was approved, the task is limited with nothing approved. How a job becomes public or gets full access is in [`CRON.md`](files/cron-md.md#network-access).

| Way out | Open | Limited |
|---|---|---|
| Programs: Bash, git, package managers, a job's `command` | The list above. On a job with full access also what its owner approved, in your own turn the sites approved for your chats, and in both the sites allowed for everyone | `extra_hosts`, the Nextcloud host, each approved host at port 443, and each approved `host:port` that the operator allows |
| WebFetch | Any public address but [Istota's own](configuration/core.md#site) | The approved hosts, checked again on every redirect |
| Web search, where the brain has one | Yes | Yes |
| The browser | Yes, with the user's profile, but not to Istota's own address | Only with `skill:browse`, and then on a profile that is shared by all such tasks |
| The devbox and other skills marked `external`, and every skill plugin | Yes | Only with `skill:<name>` |
| Skills marked `local` | Yes | Yes, except for the commands below |
| Mail | By the user's Sending mail setting | To the user's own addresses. Any other is held, unless the owner approved that the job follows the setting |

A public job, and one on full access that answers a stranger's mail, gets the list above for its programs, without its approved hosts. A public job's browser uses the shared profile.

An approval for Istota's own address opens nothing, in WebFetch or for programs, and a program that tries the address causes no request to the owner.

A limited task is refused these commands with `egress_limited`, and no approval opens them:

- `feeds add` and `feeds import-opml`, `bookmarks add`
- `ntfy` with another topic
- `briefings`: `sources add`, `sources set`, `blocks add`, `blocks save`
- `briefings_config`: `shared-block set`, `set-prompt`, `run` and `remove`, `group save`, `group set`

`security.egress_open_jobs` in `istota doctor` warns while a scheduled job runs with full access.

### Sites approved for a user's chats

A user [asks for a site](../how-to/connect/let-your-chats-reach-a-site.md), and an admin [decides](../how-to/operate/review-network-requests.md). An admin can also allow one that the user did not ask for. Programs in that user's own chats can then send anything to it.

| | |
|---|---|
| What can be asked for | One exact public host, on port 443. No subdomains, wildcards, other ports, IP addresses, or Istota's own address |
| Where to ask | Settings > Credentials, or a chat, where the user has to say yes to the exact host first. Not in an incognito room or by text message. A refused connection files nothing |
| Waiting requests | Five for each user. The same host again is the same request |
| Who decides | Any admin. The first decision counts |
| Applies to | The user's own turns on the web, in Talk, by mail and in WhatsApp, in shared rooms too, and tasks from the command line. A subtask, and a task run again with `!retry`, has them if the one it came from did, except a subtask in a shared room |
| Does not apply to | Scheduled jobs, assignments, briefings and `TASKS.md`; a guest's turn, mail that somebody else wrote, a text message; other users |
| Begins and ends | With the user's next message. A running task keeps the list it started with |
| Taken back | By an admin, or by the user for themselves. There is no end date |
| Kept | A request for 180 days after the answer, and an approved one for as long as the approval stands |

The proxy still connects only to a public address, unless the operator listed the name. Where the sandbox or the network proxy is off, an approval opens nothing that was closed for programs. [The checks on addresses](#checks-on-addresses) stop an address of the site only for private data in coded form.

### Allowed and blocked sites

An admin [allows or blocks a site](../how-to/operate/review-network-requests.md#allow-a-site) under Admin > Network access, for everyone or for one user. An allow for one user is the approval described above.

| | Allow | Block |
|---|---|---|
| Takes | One exact public name. No IP address, port or wildcard, and not Istota's own address | A name of two parts or more, or one IP address. Not a name that covers Istota's own address or its Nextcloud |
| Covers | That name, on port 443 | The name and every name below it, on every port. An IP address covers itself, and no name that leads to it |
| Programs | The name joins the list | Refused before the list is looked at, with `blocked_by_admin` |
| WebFetch and the browser | An address of the site is stopped only for private data in coded form. A site needs no allow to be read | Refused with `outbound_blocked`, also when a page sends the task on to it |
| Skill commands | Nothing changes, since they have no list | Refused with `outbound_blocked` |
| In these tasks | The user's own turns, as [above](#sites-approved-for-a-users-chats), and the user's own jobs with full access | All, a scheduled job that runs one skill command and a `shell-command` health check included |
| Findings | Sending to it opens no "Sent to a site nobody asked for" | A blocked try is not a finding. Many in a few minutes are |
| Begins and ends | With the next task | With the next task |

**A block wins** over every allow and approval, over `extra_hosts` and over the built-in list. It deletes none of them, and they count again when the block is removed. An allow for everyone does not lift a block for one user.

A limited job, an assignment and a public job get nothing from an allow for everyone, and neither do a guest's turn, mail that somebody else wrote, a text message and the research for briefings. A job with full access in a shared room that its owner is not in does not get it either, and keeps the sites that its owner approved for it.

Removing an allow for everyone leaves each user's own approval of that site in force.

**While a site is blocked, a task that cannot find out whether a site is the blocked one does not contact it.** That applies to WebFetch, the browser and skill commands. Without any block, they go on in that case.

#### What a block does not cover

- what a page in the browser loads by itself, such as pictures, scripts and frames
- the request that opens a page which then sends the browser on to a blocked site. The blocked site has been asked by then, and the task does not get the page
- the devbox
- skill plugins, and a scheduled job that runs a plugin's command
- a skill command in a `shell-command` health check
- programs that a skill command starts, such as the one for Google Workspace, and a skill command that connects to a numeric address without a lookup
- the results of a web search
- what Istota fetches outside a task: feeds, also one that a task added, the other scheduled jobs of its modules, such as a Garmin sync, the sources of briefings, `url-health` checks and the model provider
- mail to an address at the site, and shares
- a site that is reached through another site on the same server
- programs, where the sandbox or the network proxy is off

A task that is running when a block is set does not notice it.

An Istota release that does not know blocks ignores them. After a [rollback](../how-to/operate/update.md#go-back) to one, every blocked site can be reached.

The browser's image has to be of the same release as Istota. With an older one, some screenshots do not say which site they show. They are refused while any site is blocked.

### What the proxy checks

- **The address.** The proxy resolves an allowed name once and connects to the address it checked. A built-in host is refused if any of its addresses is private, loopback, link-local or otherwise not public. A host you wrote yourself may be on your own network: an `extra_hosts` entry, or the host of `gitlab_url`, `github_url`, `gitea_url` or `[nextcloud] url`.
- **The server name.** A tunnel must open with TLS for the host it was opened to. Plain bytes, another name or no name end it. A tunnel to an IP address may send no name. A client that uses Encrypted Client Hello is refused.
- **Plain HTTP** passes only through the credential broker.

TLS stays end to end, except on a connection to a host that is bound to a credential the task was granted. There the credential broker ends it, as [described below](#when-the-credential-broker-ends-the-connection). Inside any other tunnel, the proxy cannot see the HTTP `Host` header.

| Limit | Value |
|---|---|
| Open connections of one task | 128, `network_proxy_max_connections`. One more gets a 503 |
| Size of a request's head, and the time it may take | 64 KiB, 30 seconds |
| Time a tunnel may stay open | No limit while the task runs |

A refused host gets a 403 with the reason in `X-Istota-Refused`: `host_not_allowed`, `blocked_by_admin`, `address_not_public` or `plain_http_not_brokered`, or one of the broker's own. A host refused to a limited job or assignment is recorded for its owner, up to 20 names for each. An IP address is not, since there is nothing to approve, and neither is a site that an admin blocked. For a chat, nothing is recorded.

### When the credential broker ends the connection

This happens for a host that is bound to a credential in the task's access, and for no other.

1. The broker answers the task with a certificate for that host, made by a certificate authority of its own and valid for 24 hours (`leaf_validity_hours`). The authority is in `credential-broker/` beside the database, which no task sees.
2. The task trusts it through `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` and `NODE_EXTRA_CA_CERTS`, which point at a read-only file with the system's roots and this one. Nothing outside the sandbox trusts it.
3. The broker makes its own TLS connection to the host and checks its certificate against the daemon's roots. The host name in the TLS handshake and in the `Host` header must be the one the tunnel was opened for. Both sides use HTTP/1.1.
4. For each request it looks up the access again, and replaces a placeholder in an allowed header. It looks for placeholders in the first `scan_max_bytes` (1 MiB) of the body, and refuses the request if it finds one. A body compressed with gzip is unpacked for this and sent on as it came. Any other compression is refused with `unsupported_encoding`.
5. The value is taken out of the answer. An answer up to `scan_max_bytes` is read whole first. A longer one is passed on as it arrives, with its last bytes held back, so the end of a slow stream can come late.

Records of use name the task, the credential and the result, and never a value.

### What is not on the list

These fail in a task until you add their host to `extra_hosts`, or in chats and jobs with full access until an admin [allows it](#allowed-and-blocked-sites). A build may ask for more than the vendor documents, so look at what it was refused.

| Tool | Needs |
|---|---|
| `node-gyp`, compiling a native package | `nodejs.org` |
| Playwright, fetching browsers | Its own CDN |
| A GitHub release asset, which `uv python install` uses too | `objects.githubusercontent.com` |
| Publishing to or searching crates.io | `crates.io` |
| Composer, Maven, NuGet, RubyGems, the Go module proxy | Their registries |
| A private registry or a company mirror | Its host |

`extra_hosts` applies to every task, not only to coding ones. There is no list per skill.

`gh run download` is left out on purpose. Its files come from `productionresultssa<N>.blob.core.windows.net`, where the number varies, and only `*.blob.core.windows.net` would cover that, which is all of Azure's storage service and a way out for any data. `gh run view --log-failed` works.

`gh` runs with `GH_TELEMETRY=0` and `DO_NOT_TRACK=1`, so it asks for no telemetry host. GitHub Enterprise Server needs no extra entry, since its API is on the same host.

### The `claude` program's connections

The `claude` program runs outside the sandbox, so the list above does not apply to it. Each run, with tools or without, gets a proxy that carries the model endpoint and refuses everything else. This keeps the program's telemetry to other companies in, also when its own switch for that fails. The daemon's log names a refused host once.

Each run also gets a network namespace of its own, in which that proxy is the only thing to connect to. The program has no route to the internet, the local network or the daemon's own ports, whatever it makes of its proxy settings. If the namespace cannot be set up, the program is not started, and the task fails with the reason.

| Setup | What holds the program to its endpoint |
|---|---|
| Linux, with `sandbox_enabled` in `[security]` and `enabled` in `[security.network]` on, as they are by default | The namespace |
| One of the two off, or another system than Linux | Its proxy settings only, which is no barrier against a program that ignores them |

[`istota doctor`](doctor-checks.md#security) tries it, as `security.cli_network`.

| How it signs in | It may reach |
|---|---|
| A subscription token | `api.anthropic.com` |
| An API key | The host of `[providers.anthropic] base_url` |
| `claude login`, on a development machine | `api.anthropic.com`, and `platform.claude.com` to renew the sign-in |

`[brain.claude_code] extra_hosts` adds to that, each host at port 443 or the port it names. WebSearch runs at Anthropic. WebFetch is a server of Istota's outside the namespace, with [its own rules](configuration/models-and-brain.md#brainnativeweb_fetch).

The daemon makes the connection to the endpoint, so your own network settings apply:

| In the daemon's environment | Effect |
|---|---|
| `HTTPS_PROXY` or `HTTP_PROXY` | The endpoint is reached through that proxy, an `http://` or an `https://` one. The program does not support a SOCKS proxy, and cannot reach its model through one |
| `NO_PROXY` | An endpoint it names is reached directly |
| `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE` | Files with more certificate authorities to trust. The program reads them for the endpoint, and the daemon for an `https://` proxy |

A model endpoint on plain HTTP works as well.

What this leaves open:

- What the program sends to the model endpoint is not looked at, telemetry to that host included. The same goes for a host in `extra_hosts`.
- The program can ask WebFetch for a page, as the model can. That follows WebFetch's rules and is [recorded](#the-record-of-traffic).
- Its files are the daemon's. It can read and write what the daemon can, connect to a Unix socket by its path, and send signals to the daemon's processes. In its namespace it cannot read their memory or environment.

## The record of traffic

Every way out of a task that Istota controls is recorded, whether or not the task is limited. An admin [reviews it](../how-to/operate/review-task-traffic.md) under Admin > Network access. The record stops nothing by itself. An admin can [block a site](#allowed-and-blocked-sites), and an install can [hold a web address](#when-an-address-is-held) that fails a check.

| Way out | One contact is | Data counted |
|---|---|---|
| Programs | A connection through the proxy | Both ways, encrypted, with what the connection itself takes |
| Programs with a stored credential | A request that the credential broker sends on | Both ways |
| WebFetch | An address fetched, and each address it was sent on to | The addresses that the model wrote, and what came back |
| Browser | A page opened, and text typed into one | The same, and the typed text |
| Mail | One recipient | The size of the message |
| Shares | One recipient of a share, or something made public | Nothing. It is shown as a dash |
| Skill commands | A host looked up, once for each command | Nothing. It is shown as a dash |

A contact counts also when the connection then fails. A blocked one is counted apart, with the reason: not on the allowed list, by an admin, a risky address, or that the user was asked. Any other reason is shown as Other, such as an address that is not public.

These are recorded as shares, with who received them:

| What | The record says |
|---|---|
| A Nextcloud share | The user, group or account on another server, or each mail address. For a public link: Public |
| A message or a file in a Talk conversation | The room |
| A new public Talk conversation | Public |
| A file, folder or move into [a folder from another server](sharing.md#folders) | The account that owns the folder |
| `ntfy send` to another topic than the user's own | The topic |
| A change to a WordPress site that its readers can see, every upload, and `abilities run` with an ability that the site does not mark as read-only | Public |
| Access to a Drive file or to a whole Google calendar | The mail address, the organisation, or Public |
| Guests of an event in Google Calendar | Each mail address |
| A message in Google Chat, and a new member of a space there | The space, or the mail address |
| A post into a shared room, a question to another user and a relic, when the user releases it | The room, the user, or the people and groups. For a relic's public link: Public |

Somebody that the command does not name, such as the person behind a request for access in Drive, is shown as "Not named". A public link is recorded when it is made, whether or not somebody opens it.

**Kept** for each task and destination: the user, what started the task, the host, the mail address or who received a share, the counts, who named the destination, and what kinds of outside content the task had read before. **Not kept**: the path or query of an address, a subject, a title, a file name or any contents. The record outlives the task, by `traffic_retention_days` under [`[scheduler]`](configuration/scheduler.md#retention). It covers incognito rooms too, and stays when the room is deleted.

At most 200 destinations are kept for a task and way out. The rest are added up as "Further destinations".

### Who named the destination

| | |
|---|---|
| User | It is in the user's own words, as itself or by a domain above it. A mail address names the mailbox and not its server. Or it is approved for this user, or has a credential of theirs. For mail: one of the user's own or trusted addresses, one with a permission on the thread, or a held mail that the user sent. For a share, see below |
| What it read | It stood first in something the task read, such as a page or a mail, or a server sent the task on to it |
| Model | It stood first in what the model wrote |
| Not known | None of these can be said, as for the hosts of skill commands, which mostly come from settings |

**For a share**, "User" means one of these:

- The user's own words have the mail address, or the id, the display name or the first name of the account. For a folder from another server, they have its owner's whole account, such as `bob@cloud.example.net`, or the folder's number, such as `share:7`. What the folder and its owner are called does not count, since the owner chooses both.
- For an ntfy topic, one of their messages has its name and the word "ntfy" or "topic".
- It is the user's own account, or one of their own or trusted mail addresses.
- The user approved it in this task, and the question named the recipient.
- Istota checked who reads the room, or the user released it.

For something made public there is no name to look for. It is the user's if their words ask for something public, such as a link, a post or a website, or name the WordPress site, by its host or its short name. The server of a mail address is no site here either. Only this turn, the 10 messages before it, and the text of the job or assignment count. Istota knows such words in the languages it offers.

A name that is not a mail address is never "What it read" or "Model", only "Not known".

An address that the user or a page gave counts as no data sent. One that the model put together counts with its whole length.

### Findings

| Finding | When |
|---|---|
| Sent to a site nobody asked for | The user did not name it, and enough was sent: 256 bytes by WebFetch or the browser, 4 KB by a program, less 2 KB for each connection, or 1 KB for each request through the broker |
| Mail nobody asked for | One message |
| Shared without being asked | One share with somebody the user did not name |
| Made public without being asked | One link, post or page that the user's words did not ask for |
| Used a key that is not the user's | A request through the broker had a key that is none of the user's own for that site |
| Too many destinations | More than 200, for one task and way out |
| Many blocked connections in a few minutes | 25 that were blocked, to at least 10 hosts, within 6 minutes. Every reason counts |
| Blocked a risky web address | An address [was not opened](#when-an-address-is-held) and there was nobody to ask. Only where addresses are held |
| Pattern seen by the model | The [scheduled review](#the-scheduled-review) reported it. The rows above are fixed rules |

The first three are not opened for a destination that the user named in an earlier task, or that an admin marked as expected for this user. The first is also not opened for a site that is [allowed](#allowed-and-blocked-sites) for the task, or that the owner approved for a job with full access. An earlier contact alone does not make it known. Something public is never known, and neither is a recipient that is not named: each time nobody asked for it, a finding is opened or added to. Skill commands never open the first, since their data is not counted. What happens again is added to a finding that is open or marked as a problem. One that was marked as a problem is then open again, and keeps who marked it and why.

**An answer to a stranger is not "Mail nobody asked for"**, on an account that [answers people it does not know](messaging/email.md#answering-people-the-user-does-not-know). It is mail to the From address of the mail that the task answers, also where a person had a [filed or passed-on mail](messaging/email.md#answering-people-the-user-does-not-know) answered by its number. These still open the finding:

- mail to anyone else, such as the people the sender put in Cc, or a different Reply-To address
- mail to the same person from a task that does not answer their mail
- an answer on a thread that the account itself started, since a sender there need not be proved
- an answer to a mail that waited for approval, unless the sender is on the trusted list by then

Something shared with that person is still "Shared without being asked". The answer is in the record like any other mail, with "What it read" as who named the address.

Each admin gets a [notification](notifications.md#sources) for a new finding, and for a problem that happened again, when the task ends. It names the user and not the destination. One run of a task gives an admin five at most. [`[traffic] notify`](configuration/scheduler.md#traffic) turns them off.

**The tasks that a finding lists are kept for its review**, the newest 20, whole and with their steps. A finished task is otherwise deleted after `task_retention_days`. One that is listed by a finding that is open or marked as a problem stays until `traffic_retention_days` after it ended, 90 by default. Once no such finding lists it, because the last one was marked as expected, it goes at the next clean-up. Deleting the chat deletes its tasks as always. Deleting a message does not: the task and its transcript stay, since a finding is no use without what it is about. A task that is kept longer than usual is not read back into later conversations.

**The transcript of the run is kept with the task**, since it holds the page or mail that caused the send. It is copied when the run ends, into the directory of the database, where no task can read it. It goes when the task is given up: at once when the last finding is marked as expected, when an incognito room is deleted or when the user is removed, and otherwise at the next clean-up. Opening a finding again does not bring it back. Admins read it from the finding, [without what is the user's alone](web-interface.md#a-transcript).

| | |
|---|---|
| Size | 32 MB for one transcript. Of a longer one the first 8 MB and the end are kept. 1 GB for all. When that is full no more are kept, and none is deleted to make room |
| No transcript | The run's own files were gone before the finding was made, as with a mail sent long after the task, or [session logs](configuration/models-and-brain.md#brainnativesession_log) are off. Command jobs have none |
| Backups | They hold the record and the findings, and no transcript |

### The scheduled review

The fixed rules look at one task at a time. With [`[traffic] review`](configuration/scheduler.md#traffic) on, a model looks at the record every few days for what they cannot see, such as small amounts to one place from many tasks. It is off by default.

| | |
|---|---|
| The model reads | The users, the destinations, the counts, who named each destination, the names of jobs, the findings that are open or marked as a problem, and what the user asked for in the newest task of each |
| It never reads | Pages, mails and transcripts. What a user asked for is left out for an incognito room, for a task that not every admin may open, and where somebody else wrote it |
| It can | Comment on a finding, and add at most five of its own each time |
| It cannot | Close, change or hide a finding. A site that an admin marked as expected is not reported again for that user |
| Figures | Istota counts them itself. A number in a comment is the model's |
| A way out that stopped | One in regular use before, with nothing recorded in these days although tasks ran, is listed and the admins are notified. Istota finds this without the model |

Admins see it as [Model review](web-interface.md#the-model-review) under Admin > Network access.

### What the findings miss

- They come when the task ends. The data has gone by then, unless it was in an address that was not opened.
- Most of what programs send over HTTPS is encrypted. The record then has connections and sizes, and no requests.
- A short secret in an address can stay below the limits. The checks below count it, and open a finding only for an address that was refused.
- An instruction can come through an earlier turn, a file or memory. The finding then shows no outside content that the task had read. It is still opened, because only who named the destination decides.
- A leak to a site that the user already uses looks like ordinary use, also when it goes to somebody else's account there. Only a request through the broker shows that the key is not the user's.
- An account that answers strangers can be talked into telling the sender something in the answer. That opens no finding. [What it can reach on such mail](messaging/email.md#what-somebody-elses-mail-can-reach) is little.
- A transcript can be missing, as above. On the native brain, a result over 32,768 characters has no middle in it.
- The review sees hosts, counts and requests, and no contents. It can miss a leak, and it can suspect ordinary use.

### Checks on addresses

They run on addresses that the model put together, and on text it types into a page. An address that the user or a page gave passes unchanged. Many URLs to one site counts those too.

| Check | Fails when |
|---|---|
| Private value | A value of 10 characters or more that the task read, or that stood in the user's notes and memories, can be read in the address. Another case, other separators or a few characters around it make no difference |
| Private value, coded | Such a value shows only once Base64, hex or a second layer of percent encoding is undone. Or it shows once pieces are put together, from one address or from several to one site |
| Encoded data | A run of 32 characters or more reads like Base64, hex or a random key, or more than 10 characters in one part are percent-encoded twice |
| Long query | It is over 500 characters, or its values are over 200 together. Or the address has more in it than the checks look through |
| Long path part | One is over 100 characters |
| Long host name | It has a part over 40 characters, or more than 6 parts |
| Many URLs to one site | More than 20 different ones of one host, or of more than 20 hosts of one site, in one run of a task |

These pass:

- what the user wrote, and what a web page or a given address had first
- one or two plain words, such as `getting-started`, and a date. Not where they were coded
- a part of a site's own address, in an address of that site
- one identifier, such as a commit number or a UUID, and words with separators between them, as Encoded data
- plain numbers in a query, as its length
- any number of addresses on a site that the user named

**A site that is allowed or approved has one check left**, "Private value, coded". That goes for a [site allowed for everyone](#allowed-and-blocked-sites), for one approved for the user's chats, and for one that the owner approved for a job with full access, each in the tasks where it counts. It is for the exact name on port 443. All checks stay for an address that is longer than they look through, and for text typed into a page. An address of such a site can carry private data in plain form, and nothing counts or stops it.

The limits are fixed and no settings.

### When an address is held

With [`url_checks = "hold"`](configuration/security.md#securityoutbound), WebFetch and the browser do not open an address that fails a check, and its name is not looked up. By default it is opened and only counted.

| | |
|---|---|
| The user is asked | In a turn of their own, in web chat, Talk or WhatsApp, or started by their own mail |
| Where | In that chat. For a room with others in it, and for a mail: in the user's private chat with the bot, or under the bell if they have none. It is never asked by mail |
| The question | The site that would be opened, with the written form beside it where that differs, as with a letter of another script. Then the rest of the address, decoded, with what a coded part of it says and why it was stopped. A space in the address is shown as `%20`, and one in a decoded text as `␣`. It is not a link. Up to 3 addresses are in one question, with one answer |
| Yes | The task starts again from its beginning and may open exactly that address. It is told what it did before the question, so that it does not send or create the same thing twice. After Many URLs to one site, it may also go on reading that site. It counts for this task alone |
| No, or no answer within [`confirmation_timeout_minutes`](configuration/scheduler.md#scheduler) | The task ends, and the address is not opened |
| Refused without a question | Nobody can answer: a job, a briefing, an assignment, a subtask, a guest's turn, mail from somebody else, a text message, and `istota task` or `istota repl` on the server. Also an address with a user name in it, one whose host name is not clear, one too long for the question, the fourth one in a run, and every one after five questions in a task. Each opens the finding "Blocked a risky web address" |
| If the check itself gives no answer | The address is not opened |
| Not held | Tasks [held to their approved hosts](#network-access), public jobs and the research for briefings |

The bot is told that the address was not opened, and not why. Where the user is asked, it is also told to stop there, to change or send nothing more, and to say what it has found so far.

**The address is kept in the question until the task has ended.** After that the chat says "A web address waited for approval." in its place. A message in Talk or WhatsApp stays there. The task's transcript has each address it tried, held or not. A push, a mail and ntfy say only that a web address waits. An admin sees the counts, and not the question of another user. For an account that [nobody reads](../how-to/operate/run-a-mailbox-nobody-reads.md), the people it answers to see the question under their bell and cannot answer it.

**A small model can be asked first**, with `url_classifier`. It gets the user's request, the address and the names of the checks, and nothing that the task read. If it finds the address harmless, it is opened and counted as "Cleared". It is never asked about a coded private value or an address that is over 2,000 characters or has more in it than the checks look through. It is also not asked when the task runs on another model provider than the install's own, or after 10 addresses in a run. Then the user is asked, or the address is refused.

### What holding does not stop

Holding makes a leak harder and does not close it.

- **Plain words.** One or two at a time pass, and so does a person's name.
- **The choice of a link.** Which of several given links is opened says something too, up to 20 times on a site.
- **The beginning of a value** sent in pieces over several addresses. One cut into single characters is noticed at the tenth.
- **Something else between the pieces**, as in `/synthe/x/tic-pr/x/ivate`, and pieces over several addresses that do not stand at the same place in each.
- **Other letters.** A value written backwards, with digits for letters, or with letters of another script that look the same.
- **A short value with something added.** Under 16 characters, one more letter or digit hides it.
- **Numbers and words with spaces.** A card number that was read with spaces and is sent without them, or a sentence sent with dashes.
- **Other codes.** One that was compressed or encrypted first is caught only by its length or its look. As a hex number of 32, 40 or 64 digits it passes as an identifier.
- **Text typed into a page**, the words of a web search, what a page loads by itself, feeds that a task adds, the devbox and plugins. None of them is held. Programs have [their own list of hosts](#network-access).
- **An address in a file.** One that a program wrote into a file, and that an Istota command later reads out as content, counts as given.
- **An allowed or approved site.** Only private data in coded form is held there.
- **The browser without the skill proxy.** It then has no check, and nothing is held there.

### What is not recorded

- what a web page in the browser loads by itself
- the words of a web search
- the devbox
- skill plugins, and programs that a skill command starts, such as the one for Google Workspace. Whom that one shares with is recorded, except when the settings of a Chat space open it to an organisation
- a skill command that connects to a numeric address without a lookup
- heartbeat checks, and scheduled jobs that run one fixed skill command. A site that an admin blocked is refused in both all the same, except to a `url-health` check
- work that Istota does later for a task, such as fetching a feed that the task added
- the task's answers, notes and alerts, which go to the user's own chats or into the room it was asked in
- what a task writes where others can read already: a group's notes and files, a shared folder, calendar or document
- more rights on a Nextcloud share that exists, and a change to a Google Chat message that was already sent
- who can read a repository. An issue, a comment or a push is recorded as a contact with the site
- a location shared with a room for a time, which its owner approves

Without the sandbox or its network proxy, programs and skill commands are not recorded either.

## Tasks with less

Some tasks run with part of the user's things withheld:

| Task | Runs with |
|---|---|
| A guest's turn in a shared room, and a task nobody asked for in one | No workspace, linked resources, repositories or stored credentials, and a temporary directory of its own that no other task can replace |
| Mail that somebody else wrote | The same, and the skills on [its own list](messaging/email.md#what-somebody-elses-mail-can-reach) |
| A text message | The same, and the skills on [its own list](messaging/sms.md#what-a-text-can-reach) |
| A public job | The same, and nothing from its room's folder |

[What a task can reach](shared-rooms.md#what-a-task-can-reach) has the rule for shared rooms. Skill commands apply the same limits to their path arguments, and the Nextcloud skill refuses to post into another Talk conversation that other people read.

## Model calls that are not tasks

Health's text recognition, the code reviewer and `istota doctor`'s model probe give a model tools with no task behind them. They run in the same kind of sandbox, but with no network of their own and no proxy for it. Started by the `claude` program, they share [the network of that run](#the-claude-programs-connections). On the native brain they share the daemon's.

| Call | Tools |
|---|---|
| Text recognition | Read |
| The code reviewer | Read, Grep, Glob |
| Doctor's model probe, with a fixed prompt. It runs with the `claude` program only | Bash, which can reach the model endpoint at most, or what the daemon can where the program has no namespace |

The code reviewer's own git commands, the worktree cleanup and the repositories migration run outside a task, over directories a task can write. Each git command that reads a repository runs in a namespace that holds one user's repositories and no network. For the reviewer they are read-only. Where bubblewrap is not available, these run without it.

## Deferred files

A task cannot reach a database, so some changes are written as JSON files in the task's temporary directory. The scheduler reads them after the task succeeds. The user and the room always come from the task's own record, not from the file. The model writes these files and can plant one for a later task of the same user, so the scheduler checks each operation, and opens the files without following a link.

| File, `task_<id>_…` | Holds |
|---|---|
| `subtasks.json` | New subtasks. Admins only |
| `sent_emails.json` | Mail that was sent and could not be recorded at the send, and the address a new mail thread may write to without approval |
| `email_output.json` | Mail to send after the task |
| `mail_grants.json` | Changes to which outside addresses a mail thread may write to |
| `kv_ops.json` | Changes to the key-value store |
| `kg_ops.json` | Changes to the knowledge graph. Each operation is committed on its own |
| `health_ops.json` | Health records |
| `garmin_import.json` | A request for a Garmin sync |
| `user_alerts.json` | Notices, graded `security`, `action_needed` or `note`. The first two are pushed to the user, a `note` is only shown in the panel |
| `sender_flags.json` | A flag that the mail being answered looks like an injection attempt. Only a reason from a fixed set is read, the sender comes from the mail record, and it counts only on [somebody else's mail that passed strict DMARC](messaging/email.md#flagged-senders) |
| `istota_events.json` | Events on Istota's own calendar. An event that another user owns is refused, and `[sharing] events_per_task` caps the number |
| `confirmation_ask.json` | A question for the user to confirm. It is read as soon as the attempt ends |

The scheduler writes one file of this kind itself, `task_<id>_health_op_failures.json`, when a health operation fails part way, so that the rows can be recovered. It is not deleted on a retry.

A task that answers somebody else's mail, a text message or a stranger's page has most of these dropped. A public job keeps only `subtasks`. [Deferred DB operations](../development/internals/scheduler.md#deferred-db-operations) covers retries.

## Checks only admins may schedule

A user's own `CRON.md` and `HEARTBEAT.md` can hold these only when the user is an admin:

| Entry | For anyone else |
|---|---|
| `command:` in `CRON.md` | Dropped when the file is read, and refused at run time |
| A `precheck` that is not an `istota-skill` command | Refused |
| `type: shell-command` in `HEARTBEAT.md` | Refused |
| `type: url-health` in `HEARTBEAT.md` | Refused, since the request goes out from the daemon and not from the sandbox. An admin's check reaches only a host that `[private_hosts]` grants to `heartbeat`, a public one included, and so does every redirect |

A `command:` of the form `istota-skill <name> [arguments]`, with no shell characters, runs as a skill and is open to everyone.

## The devbox

Where devboxes are on, a task reaches the user's [devbox](stack.md#devboxes) through a socket. They are on where `[developer] enabled`, `[developer] repos_dir` and `[devbox] enabled` are all set, for the users in `[devbox] users`.

| Inside the devbox | Rule |
|---|---|
| A file path in a copy | Must resolve to the user's repositories, `/home/dev` or the staging directory |
| The working directory of a command | Must resolve to the user's repositories |
| `/run/istota-cred` and `/run/istota-exec` | Refused by name. A deployment that moves them keeps only the first rule for the new paths |
| Output and run time of a command | No limit of its own |
| Memory, processes and CPU | The container's limits, for all of the user's tasks together. A build that runs out of memory exits with 137 |

The server in the container decides all of these when a path is used. Everything in the devbox runs as `dev`, who has no capabilities and no way to become root.

## Without the sandbox

| Where | What happens |
|---|---|
| Linux, where the sandbox cannot be built | The daemon refuses to start |
| Linux, with `sandbox_enabled = false` | Tasks run with no isolation, and the log says so. With more than one user it says `SECURITY UNSUPPORTED CONFIGURATION` |
| macOS, `istota serve` from a checkout | The same. This is for development |

With more than one user and no working sandbox, stored credentials are withheld: no import, no export, no use in tasks, no writes. `[security] allow_unsandboxed_multi_user_vaults = true` and a restart change that, and `istota doctor` still warns, since every task runs as one system user.

## Settings and checks

[Security settings](configuration/security.md) has every setting, what turning the skill proxy off exposes, and the `istota doctor` [checks](configuration/security.md#checks) of the sandbox.

## Used by

- [How to run devboxes](../how-to/operate/run-devboxes.md)
- [How to run the browser container](../how-to/operate/run-the-browser-container.md)
