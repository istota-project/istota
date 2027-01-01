---
sidebar_label: Stack
---

# The stack

The stack is the set of containers Istota runs as, on a Debian 13 machine dedicated to it. It is defined in the deployed release's `docker/docker-compose.yml`, which [`istota-stack`](cli/istota-stack.md) runs from the checkout in `/srv/app/istota/src`. On a Mac the machine is a Lima VM ([On a Mac](#on-a-mac)).

`istota-stack compose <...>` is `docker compose` with the stack's own files, paths and settings. `istota <...>` runs the CLI in the daemon container as uid 10001. A bare `docker compose` in `src/docker/` has none of the stack's paths, log driver or state directory, and a `docker compose exec` starts as root with the container's capabilities.

## Services

| Service | Runs | Purpose |
|---|---|---|
| `daemon` | always | The scheduler and the tasks. Its container is `istota-daemon-1` |
| `web` | always | The web UI and the webhook receiver |
| `nginx` | always | The entry to the stack |
| `browser` | profile `browser` | Chrome for web browsing, with a VNC display per user |
| `whatsapp-baileys` | profile `whatsapp-baileys` | The sidecar for a paired WhatsApp session |
| `signaling` | profile `signaling` | Talk's signaling server |
| `cloudflared` | with a `[site] tunnel` | The Cloudflare tunnel of a local install's public address, in a compose file of its own ([The tunnel container](#the-tunnel-container)) |
| `devbox-<user>` | per user in `[devbox] users` | A user's development container, in a second compose file ([Devboxes](#devboxes)) |

The stack runs no Nextcloud. The image has every optional dependency installed.

`istota-stack.service` starts the stack at boot, and allows a start 15 minutes and a stop 11 minutes. `istota-stack down` removes the containers; volumes and `/srv/app/istota` stay.

## Optional services

`COMPOSE_PROFILES` in `/srv/app/istota/.env` is a comma-separated list. Empty means the core services only. `istota-stack setup` writes it.

| Profile | Starts | Also needs |
|---|---|---|
| `browser` | The browser container | `provision.sh` re-run, which enables or disables the watchdog timer to match |
| `whatsapp-baileys` | The WhatsApp sidecar | `[whatsapp] provider = "baileys"`. Meta's Cloud API needs no profile |
| `signaling` | The signaling server | `[talk.signaling] enabled = true`, and the server registered in Nextcloud |
| `location` | Nothing. Setup writes it when location tracking is on, and it is accepted so that an older `.env` stays valid | |

`istota-stack up` starts the containers of an added profile and removes those of one taken out. It never runs `provision.sh`. `provision.sh` runs `istota-stack up` only when it has just installed a different `istota-stack`.

The `web` service serves the webhook routes for location pings, SMS and Meta's WhatsApp callbacks under `/webhooks/`. Each route answers only when `[location]`, `[sms]` or `[whatsapp]` has `enabled = true`.

## Files

Everything the stack reads is under `/srv/app/istota`:

| Path | Holds |
|---|---|
| `config/config.toml` | Istota's configuration. `config/` is bound read-only at `/data/config` in every service |
| `config/admins` | The admin user ids |
| `secrets/` | One file per credential (0400, owned by uid 10001), mounted at `/run/secrets` ([Credential files](#credential-files)) |
| `.env` | Compose settings: profiles, the hostname, published ports, the deployed and previous tags |
| `host.env` | The machine's choices: storage and ingress modes, the domain and TLS source, the release key, the Claude Code pin |
| `compose.devbox.yml` | The per-user devbox services, rendered from `config.toml` |
| `data/` | The state, bound at `/data` ([State and volumes](#state-and-volumes)) |
| `requests/` | The web config editor's trigger file |
| `certs/`, `letsencrypt/` | nginx's certificate: self-signed or from files, or from certbot |
| `rclone.conf` | The Nextcloud mount's remote and its app password, obscured |
| `rclone-rc/`, `rclone-rc.env` | The mount's control socket and its password |
| `plugins/` | Skill plugin wheels in `src/`, and the tree they are installed into |
| `backups/setup-<time>/` | `.env`, `host.env` and `rclone.conf` from before a setup re-run, root only, the newest ten |
| `backups/restore-<time>/` | The backup's own `stack.env` and `host.env`, as [a restore](backups.md#the-settings-a-restore-takes) read them, root only |
| `reclaimed.log` | A line for each build cache prune |
| `allowed_signers`, `release-key-history` | The release key, and the keys it replaced |
| `.stack.lock` | Held by every `istota-stack` command that writes. It names the command holding it |
| `src/` | The repository, checked out at the deployed tag |

After setup has written `config.toml`, nothing regenerates it. A release that adds or renames a key changes nothing on an existing install until the file is edited. [`host.env` and `.env`](environment-variables.md#hostenv-and-env) lists the keys of both files.

The image has `gh`, `glab` and `tea` under `/usr/local/lib/istota_forge`, off `PATH`, so that a task that calls one by name gets the policy wrapper. `[developer] gh_bin_path`, `glab_bin_path` and `tea_bin_path` name them. A config that names an older path, or none, still works, since the install location is tried too. Being off `PATH` is not a boundary: an absolute path reaches the real binary, and the token is kept out of tasks by the skill proxy.

## Storage

Two settings decide where files are: whether Istota uses a Nextcloud (`[nextcloud] url`), and where the workspace is (`workspace_mount_path`, when it is a mount). `STORAGE` in `host.env` says which mount, if any, the machine provides.

| Mode | `config.toml` | Workspace | `host.env` |
|---|---|---|---|
| Local (the default) | no `[nextcloud] url` | `/data/workspace` in the state directory | `STORAGE=local` |
| Nextcloud, local workspace | `url` names your Nextcloud, no `workspace_mount_path` | `/data/workspace` in the state directory | `STORAGE=local` |
| Full Nextcloud integration | `url` names your Nextcloud, `workspace_mount_path = "/mnt/shared"` | the VM's rclone mount of the bot's files, bound at `/mnt/shared` | `STORAGE=nextcloud` |
| Host folder, [on a Mac](#on-a-mac) | no `[nextcloud] url`; `workspace_mount_path = "/mnt/shared"` | a Mac folder Lima shares into the VM at `/srv/mount/host-folder`, bound at `/mnt/shared` | `STORAGE=host-folder` |

`nextcloud_mount_path` is an old name for `workspace_mount_path` and is still read.

With either Nextcloud mode the bot is a regular user on that Nextcloud: Talk, avatars, and the `nextcloud` skill's user, group, Talk and share-listing verbs work.

### With a local workspace

There is no rclone and no mount unit. `auto_share_bot_dir` is off. Users reach their files in the web UI. A file posted in Talk is fetched into `Channels/<room>/media/`, and `nextcloud talk share-file` uploads a copy before posting it. The skill's `files` verbs, `share create` and `share link` refuse, because the file they name is not in Nextcloud.

### With full Nextcloud integration

`mount-nextcloud.service` mounts the bot's files with rclone at `/srv/mount/nextcloud/content`. Compose binds the mount into `daemon` and `web` at `/mnt/shared` with `rslave` propagation, so that a remount shows without a restart. Setup writes `rclone.conf` with one WebDAV remote named `nextcloud`, and `RCLONE_REMOTE=nextcloud` in `host.env`. With a folder set as `dav_prefix`, `nextcloud` is an alias for that folder on a second remote, `nextcloud-root`.

The mount keeps directory listings for ten minutes. Every 30 seconds (`[scheduler] tree_watch_interval`) the daemon asks Nextcloud whether anything under the bot's root changed, reads the folders that did, and tells the mount which listings to drop. An edit made in Nextcloud reaches the `TASKS.md` poll, the `CRON.md` sync and the shared-file organizer within about a minute, and each of them also runs once an hour. With `tree_watch_interval = 0` they read the mount on their own intervals. Without the control socket, a change shows once the ten-minute cache expires.

The mount's control socket (rclone's rc) is in `/srv/app/istota/rclone-rc/`, which only uid 10001 can enter, and takes the password in `/srv/app/istota/rclone-rc.env`, which `provision.sh` generates once. It can write and delete anywhere on the remote. Only the daemon container binds it, read-only, no task sandbox sees it, and the daemon sends it three calls. `istota doctor`'s `nextcloud.rclone_rc` checks that it answers with the password and refuses without one.

### When the daemon refuses to start

| Condition | Result |
|---|---|
| Full integration, and `/mnt/shared` is not a mount of type `fuse.rclone` | Refused. The restart policy tries again until the mount is up |
| A host folder that is not a `virtiofs` mount, or has no `.istota-workspace` at its root | Refused |
| `workspace_mount_path` with no Nextcloud URL and no mount type that `STORAGE` declares | Refused |
| `config.toml` names `http://nextcloud`, the Nextcloud that older releases ran in the stack | Refused. [How to move the bundled Nextcloud](../how-to/install/move-the-bundled-nextcloud.md) has the two ways forward |
| `[site] hostname` and `DOMAIN` differ in `direct` or `proxied` ingress | Refused, since every login would fail its origin check |
| `[site] public_hostname` is set in `direct` or `proxied` ingress | Refused, by nginx too. It belongs to `local` ingress alone |
| The sandbox cannot be built | Refused, and the log names what is missing |

On a running stack, `istota doctor`'s `runtime.mount_liveness` checks the mount.

## State and volumes

`/data` in the containers is `/srv/app/istota/data`, a directory owned by uid 10001 with mode 0711. `istota-stack` resets the mode on every start. It holds the databases (`/data/db`), the master key (`/data/.secret_key`, unless a secrets file supplies it) and, with a local workspace, the workspace (`/data/workspace`). A plain `docker compose` run outside `istota-stack` keeps the state in a named volume instead.

`/data/config` is a separate bind of `/srv/app/istota/config`. In full Nextcloud integration and on a Mac, the workspace is the mount at `/mnt/shared`, not in `/data`.

| Volume | Holds |
|---|---|
| `whatsapp` | The paired WhatsApp session, the sidecar's socket and incoming media, at `/data/db/whatsapp` |
| `browser_profile` | The Chrome profile of each user, with its logins |
| `browser-console` | The browser displays' VNC sockets, mounted in `browser` and `web` only |
| `devbox-home-<user>`, `devbox-exec-<user>`, `devbox-cred-<user>` | One set per devbox |

These volumes are in no backup.

## Ingress and TLS

`nginx` is the entry to the stack, and by default the only service that other machines can reach. The browser's API and console and the Talk signaling server are published too, on the machine's loopback unless `.env` says otherwise. `INGRESS` in `host.env` is the mode:

| `INGRESS` | nginx listens on | TLS |
|---|---|---|
| `local` (the default) | loopback | none. A [public address](#the-public-address-of-a-local-install) adds a name that a tunnel or proxy serves over TLS |
| `proxied` | one private address (`LISTEN_ADDR:LISTEN_PORT`), allowing only `UPSTREAM_PROXY` | on the hop from the proxy: a self-signed certificate the proxy pins (`TLS_CERT_SOURCE=self-signed`), a certificate from files, or none |
| `direct` | ports 80 and 443 on every address | a certificate from certbot on the VM (`TLS_CERT_SOURCE=acme`) or from files |

The published ports are `NGINX_PUBLISH` and `NGINX_PUBLISH_TLS` in `.env`, which setup writes per mode. nginx refuses to start in a mode it cannot render, such as `proxied` with no upstream address. In `proxied` mode the machine's firewall also admits only `UPSTREAM_PROXY`, and `istota-stack up` does not start nginx while `istota-devbox-egress.service`, which writes that rule, is not active.

In `direct` mode, before the first certificate exists, nginx serves only the ACME challenge and the redirect on port 80, and `istota doctor`'s `web.tls` reports a failure.

`/` redirects to `/istota/`, unless `SITE_DIR` in `host.env` names a directory of static files. Every other path outside the app answers 404. nginx mounts `SITE_DIR` read-only, and no other container does. The app keeps `/istota/`, `/webhooks/`, `/r/`, `/standalone-signaling/`, `/.well-known/ocm`, `/ocm-provider` and `/ocm/`. A path with a part that starts with a dot is a 404. `istota-stack` ignores, with a warning, a `SITE_DIR` that is missing, or that is inside or contains the workspace mount, `data/`, `config/`, `secrets/`, `requests/`, `src/`, the setup directories, Docker's data directory or rclone's cache.

### The public address of a local install

With `[site] public_hostname`, an install with `local` ingress answers at that name too. [How to reach a local install from outside](../how-to/operate/reach-a-local-install-from-outside.md) sets it up.

| | |
|---|---|
| Through the stack's tunnel | nginx listens on port 8080 in its container for the tunnel. The port is published nowhere |
| Through a front of your own | It sends to the local address, `http://127.0.0.1:<port>`, with `Host` unchanged |
| Another `Host` | 421 from the listener for the tunnel. At the local address, the web app answers 403 when `[web] auth` has `local_code` |
| A visitor who came over plain HTTP | Through the stack's tunnel, sent on to `https`. A front of your own has to do that itself |
| The local sign-in codes | Refused at the public name |
| Not in nginx's access log | `/webhooks/location`, `/webhooks/whatsapp`, `/istota/calendar/`, `/istota/relics/`, `/r/`, `/istota/secret`, `/istota/auth/set-password` and `/istota/public/api/`, at any name |

### The tunnel container

With `[site] tunnel = "cloudflare"`, `istota-stack up` adds the container `cloudflared`, from a version of Cloudflare's image that the release pins by its digest.

| | |
|---|---|
| Runs when | Ingress is `local`, `public_hostname` is valid, the token's credential file is not empty and the image can be had. Otherwise it is left out with a warning, and everything else starts |
| Connects to | Cloudflare, outwards. No port is opened |
| Service URL at Cloudflare | `http://istota:8080` |
| Runs as | uid 10001, with a read-only root, no capabilities and at most 256 MB of memory |
| Gets | The token, and no other credential, volume or setting of the stack |
| Network | One of its own, with nginx and nothing else on it |
| The machine's firewall | It reaches nginx, name lookups and the internet. Private addresses and every service on the machine are dropped. IPv4 only, as Docker's networks have no IPv6 by default |
| A token that Cloudflare refuses | The container stays up and tries again, with waits of up to about half a minute. `istota-stack public-address` shows the reason, such as `Invalid tunnel secret` |

A machine can run the tunnel of one stack only, since the network's name is fixed for the firewall. On a kernel that does not pass bridged traffic to the firewall, the container also reaches nginx's port 80, which serves the same pages.

## Upload limits

| Limit | Default | Set by |
|---|---|---|
| A chat attachment | 25 MB | `[web.chat] max_attachment_mb` |
| A file in Files | 100 MB | `[web.workspace] max_upload_mb` |
| Any request body at nginx | `101M` | `NGINX_CLIENT_MAX_BODY_SIZE` in `.env` |
| `/istota/api/`, except the uploads and the routes that carry a file's or document's text | 1 MB | fixed |
| `/istota/auth/` | 8k | fixed |
| `/istota/public/api/`, the signed-out pages' calls | 32k, and 128k for `/istota/public/api/credential-link` | fixed |
| `/webhooks/location` | 2m | fixed |
| `/webhooks/whatsapp` | 512k | fixed |
| Every other path under `/webhooks/` | 128k | fixed |

nginx refuses a larger body with a 413, whatever the app allows. To raise an app limit above 100 MB, raise `NGINX_CLIENT_MAX_BODY_SIZE` to at least one megabyte more.

nginx passes a large upload on to the web service while it arrives and keeps no copy. A large upload without a valid session or token is refused before its body is read. An upload that sends nothing for 60 seconds is closed, or for 30 seconds with `INGRESS=direct`. nginx and the web service set no limit on how long an upload may take while it keeps sending. The browser gives up on a file in Files after two minutes. A chat attachment or a file in Files is held in the web container's memory until it is complete.

## Connection limits

These hold for `INGRESS=direct`. Behind a proxy or a tunnel all visitors come from one address, so set such limits there.

| Limit | Value |
|---|---|
| Requests in progress from one address | 256, and a 429 for each one above that |
| Time to send the request headers | 15 seconds |
| Pause within a request body | 30 seconds |

Each HTTP/2 request counts as one, and so does each open chat stream. An IPv6 client counts by its full address. A connection that has not sent its headers yet is not counted.

The web container has a memory limit, and its `/tmp` is memory that counts towards it. An upload in Files is held in `/tmp` while it arrives.

| `.env` | Default | Purpose |
|---|---|---|
| `WEB_MEMORY_LIMIT` | `2G` | The container's memory limit, half of the smallest supported machine |
| `WEB_TMP_SIZE` | `512M`, or `NGINX_CLIENT_MAX_BODY_SIZE` where you set it | The size of the container's `/tmp`, shared by the uploads in progress. An upload that finds it full is answered with a 503 |

To take larger uploads, raise `NGINX_CLIENT_MAX_BODY_SIZE` and `WEB_MEMORY_LIMIT` together. Opening a KeePass file can take 1 GB of the container's memory, so keep the memory limit at least 1.25 GB above `WEB_TMP_SIZE`.

A restart waits out the stop timeout when a browser tab holds the chat stream open.

## On a Mac

The stack runs in a Lima VM that the Mac's own `istota-stack` creates and controls. Every other `istota-stack` verb on the Mac runs the VM's verb as root, and paths such as `/srv/app/istota/config/config.toml` are in the VM. `create` writes these into the VM's `host.env`:

| `host.env` | Value | Effect |
|---|---|---|
| `STORAGE` | `host-folder` | The workspace is the Mac folder at `/srv/mount/host-folder`. `istota-stack.service` requires that mount, and `provision.sh` never creates, chmods or chowns the folder |
| `INGRESS` | `local` | nginx listens on the VM's loopback, which Lima forwards to the Mac's `127.0.0.1:<port>`. A [public address](#the-public-address-of-a-local-install) can be added |
| `HOST_LOOPBACK_BLOCK`, `HOST_GATEWAY_ADDR`, `HOST_LOOPBACK_ALLOW` | `1`, `192.168.5.2`, empty | The VM's firewall keeps containers from the Mac's loopback except DNS and the ports listed, and a devbox or the browser not even those ([The local VM](../explanation/security.md#the-local-vm)) |
| `LOCAL_FORWARD_PORT` | the Mac's `--port`, `8080` by default | The port Lima forwards. Setup refuses a `local` hostname on another port and publishes nginx and its own page on this one |

Setup writes `[scheduler] cron_max_staleness_minutes = 720` for `local` ingress, so a job missed while the Mac slept runs once when it wakes, up to 12 hours late.

## Devboxes

A devbox is a persistent Linux container for one user, built from the release's `docker/devbox/Dockerfile` at uid 10001. [`istota devbox compose-file`](cli/istota.md#devboxes) renders the services from `[devbox] users` into `compose.devbox.yml`. `istota-stack` runs it on `setup`, `update` and an `apply` that changed the config, and again on every start once the file exists. All devboxes run one image. `update` builds it, and so does a start of the stack that finds none. In the Mac app's VM a start leaves the devboxes out while there is no image. It is built with the stack running, after a config change or an update, or by [`local-layers`](cli/istota-stack.md#local-layers).

What each devbox gets, and nothing else:

| Mount | At | Holds |
|---|---|---|
| `devbox-home-<user>` | `/home/dev` | Its persistent home |
| `devbox-exec-<user>` | `/run/istota-exec` | The exec transport's socket, which the server inside the box creates and the daemon reaches at `[developer.container] exec_socket_dir`/`<user>` |
| `devbox-cred-<user>` | `/run/istota-cred` | The credential proxy's socket, which Istota creates at `[developer] devbox_proxy_socket_dir`/`<user>`. The proxy answers on it as that user, whoever connects. No other container mounts it, and no task sandbox binds a credential socket directory |
| The user's folder in `devbox-state-…`, a volume over `/srv/app/istota/data` | `/data/repos/<user>` | The user's repositories, at the same path on both sides |

The credential proxy has no forge token to give unless `[devbox] forge_users` names the user. Then it gives the tokens of that user's own Git accounts, and any code in that devbox can read them. It reads the accounts on every connection, so a change to one needs no restart.

A commit that a command from the bot makes in a devbox carries the name and email the user set for their commits, as in a task. This needs the permission to have the bot write code, and not `forge_users`. They win over `user.name` and `user.email` in the repository, and `git -c` wins over them. Without them, or when the credential proxy is off or does not answer within two seconds, the repository's Git configuration decides, or else `Istota Agent` from the image. That is also so in a shell that an operator opens in the container.

`/data/repos/<user>` has to be a folder inside `/data`. If it is a link to a place outside, Docker refuses to start that devbox. Removing the `devbox-state-…` volume does not remove the repositories.

Setup writes both socket directories under `/data/devbox/` when the developer skill is on. A socket directory or `repos_dir` outside `/data` is refused, because only mounts there are handed to uid 10001 at start.

A devbox reset is a request on the exec transport and needs no Docker access: the server empties `/home/dev` if it is a mount point, answers and exits, and `restart: unless-stopped` starts the box again.

The devbox network has a fixed subnet (`[devbox] network_subnet`, `172.30.0.0/24` by default). `istota-devbox-egress.service` on the machine drops its traffic to link-local and cloud metadata, RFC 1918 and CGNAT addresses. A stack run without that unit leaves a devbox able to reach the local network, and `istota doctor`'s `runtime.egress_rules` fails.

## The daemon's container

The `daemon` service has what bubblewrap needs to build a task's sandbox, and nothing wider:

```yaml
    security_opt:
      - seccomp=./istota/seccomp-istota.json
      - apparmor=istota
      - systempaths=unconfined
      - no-new-privileges:true
    cap_drop: [ALL]
    cap_add: [CHOWN, FOWNER, SETUID, SETGID, SETPCAP, SYS_ADMIN]
    read_only: true
    cgroup: private
```

| Setting | Effect |
|---|---|
| `seccomp-istota.json` | Docker's default profile plus the six calls bubblewrap needs to build a namespace (`clone`, `clone3`, `mount`, `pivot_root`, `umount2`, `unshare`), without the default's `CAP_SYS_ADMIN` rule. `bpf`, `keyctl`, `userfaultfd`, `perf_event_open` and the rest of the default denylist stay refused |
| `apparmor-istota` | Docker's `docker-default` plus `pivot_root` and `mount`, with no bind or move out of `/proc` or `/sys` and no `sysfs` mount. Writes to `/proc/sys` and `/proc/sysrq-trigger` stay refused. `provision.sh` installs it and `istota-stack up` loads it; if it does not load, the stack is not started |
| `systempaths=unconfined` | Lets a sandbox mount its own `/proc`. Without the AppArmor profile, a uid 0 process in the container could reach host sysctls through it |

The container starts in a short root phase. It delegates the container's cgroup to the daemon, so that each task gets its own `memory.max`, `pids.max` and `cpu.max`. It gives up `CAP_SYS_ADMIN` after the remount that needs it, and then drops to uid 10001 with every capability set empty. A `docker compose exec` does not inherit that drop; `istota` and `istota-stack exec` run through `istota-drop`, which makes it.

`[security.network] enabled` is on by default: each task gets `--unshare-net` and reaches the network only through a proxy with a `host:port` allowlist. A config written by a release that rendered it from environment variables may still say `enabled = false`.

The proxy limits tasks, not the daemon. The daemon's own connections, and those of every other service but the browser and the VPN, can go to any address in the server's local network unless [`HOST_PRIVATE_BLOCK`](environment-variables.md#hostenv-and-env) in `host.env` is on.

[About where Istota runs](../explanation/deployment.md#why-the-machine-is-dedicated) says why these settings call for a dedicated machine.

## The browser container

Chrome runs one process per active user, each with its own profile under `/data/browser-profile/users/`. Logins and site storage survive task completion, session closure and container restarts, and are never shared between users. Later tasks of the same user have that user's signed-in access. Profiles are not deleted automatically. `istota user remove` moves the removed user's profile to `removed/<user>-<date>/profile` on the browser's volume and prints that path. If the browser does not answer, it says so and exits 2, and asks again on the next run.

The image is built for the machine's own architecture, x86-64 or arm64, with the Chrome version that `docker/browser/Dockerfile` pins. The pin moves only after that version has cleared a live Cloudflare challenge, so it can trail Google's stable release. An update to a release with a new pin installs it. `BROWSER_PLATFORM=linux/amd64` in `.env` forces an x86-64 image. `istota doctor`'s `browser.chrome_version` warns when the running Chrome trails a stable release that has been out for more than a week. `browser.challenge_presses` warns when the browser stops getting through Cloudflare's checkbox while the pin stays where it is.

Some things are the same for every user and site:

- Websites see the time zone `Europe/Berlin`, whatever the user's own is, so a page may show its times in that zone.
- The fonts are those of a Debian desktop. Korean, Thai and Hindi show as empty boxes in a screenshot. The text that a page returns is complete.
- When a Cloudflare check ends on another website than the one asked for, the read fails with `navigation_mismatch`, which names both addresses.

These settings go in `.env`:

| Variable | Default | Purpose |
|---|---|---|
| `BROWSER_MAX_INSTANCES` | `2` | Maximum live Chrome processes |
| `BROWSER_INSTANCE_IDLE_S` | `900` | Idle seconds before a process with no live sessions is reaped |
| `MAX_BROWSER_SESSIONS` | `2` | Session limit per user |
| `BROWSER_MAX_TOTAL_SESSIONS` | `4` | Session limit across all users |
| `BROWSER_DISK_CACHE_BYTES` | `104857600` | Chrome disk-cache limit per profile, not a limit on total profile size |
| `BROWSE_WATCHDOG_DEADLINE_S` | `90` | Seconds a request may run before Chrome is killed and relaunched; `0` disables the watchdog. Keep it between about 65 and 120: lower cuts off long `type` actions and Cloudflare challenge solving, and above 120 the skill's own client gives up first |
| `BROWSE_WATCHDOG_POLL_S` | `5` | Seconds between the watchdog's checks of the in-flight request; at least `1` |
| `BROWSER_CDP_FAILURE_THRESHOLD` | `3` | Consecutive CDP failures that mark the container unhealthy; `0` disables this check |
| `BROWSER_CDP_FAILURE_WINDOW_S` | `900` | How long that verdict stays red after the last failure; values below `210` are raised to `210` |
| `BROWSER_WEDGE_RECOVERY_THRESHOLD` | `3` | Watchdog recoveries within the window that mark the container unhealthy; `0` disables this check |
| `BROWSER_WEDGE_RECOVERY_WINDOW_S` | `900` | Window for counting those recoveries; values below `210` are raised to `210` |
| `BROWSER_MEMORY_LIMIT` | `3G` | The container's memory limit |
| `BROWSER_SHM_SIZE` | `2gb` | The size of the container's `/dev/shm` |

Setting `BROWSER_MAX_INSTANCES=1` reduces process memory, keeps separate profiles, and can make switching users a cold start. A full process pool evicts only an instance with no live sessions; otherwise it returns a capacity error with a retry delay. Opening a session evicts the requesting user's oldest first, and can evict another user's oldest at the global cap when the requester has none. Requests run one at a time.

### What the browser reaches

Public addresses only. Every connection goes through a proxy in the container that refuses a private, loopback or link-local address, and the install's own names from [`[site]`](configuration/core.md#site), for redirects, subresources and WebSockets too. A second check on the machine, a firewall, drops the browser's traffic to every private range.

When a page cannot be loaded, the answer is `navigation_failed` with a `reason`:

| `reason` | Meaning |
|---|---|
| `dns_failure` | The name did not resolve |
| `connect_timeout`, `connection_refused`, `unreachable` | No connection to the host. A site that drops this server's traffic looks the same as one that is down |
| `vpn_unavailable` | The host is read through the [VPN](configuration/core.md#vpn), and no connection could be made through it: it is down, or the site did not accept. It is not tried directly. While the VPN is suspended this comes with `when_down = "block"` only |
| `vpn_exit_unavailable` | The host, or this one page, is read through a [named exit](configuration/core.md#vpn), whose name is in `vpn_exit`. None of its relays answered, or it has none. It is not tried directly or through another exit |
| `vpn_no_ipv4` | The host is read through the VPN and has no IPv4 address. The VPN carries IPv4 only |
| `private_address_refused` | An https address on a private network that no grant opens. Over plain http the error itself is `private_address_refused` |
| `own_address_refused` | Istota's own address over https, which no grant opens. Over plain http the error itself is `own_address_refused` |
| `http_error` | The site answered `http_status` with no page. A 407 comes from the site: the proxy never sends one |
| `ERR_...` | Chrome's own code for anything else |
| `unknown` | Chrome gave no code, or the page loaded and then moved itself to an address that did not |

The container's log has a line for each connection the proxy could not make: `egress_proxy failed CONNECT host:port: cause`.

`[private_hosts]` with `"browser"` in a host's list opens that host in both. The machine resolves each granted name when the stack starts and every five minutes after, and opens the addresses it gets. A name that does not resolve opens nothing and logs a warning in the journal of `istota-browser-grants.service`. A [wildcard](configuration/core.md#wildcards) opens the proxy alone, so the addresses of its servers are listed beside it. A granted name still cannot reach:

- Istota's own address, `hostname` and `public_hostname` in `[site]`. The proxy takes these names from the config when `istota-stack` starts the stack, so a change needs `istota-stack up`
- the browser container's own loopback, where its API and debugging ports are
- a service on the stack's own machine. The connection is dropped and times out, which also cuts the browser and a devbox off from a DNS resolver on one of the machine's non-loopback addresses
- on a Mac, the Mac's loopback: a name that resolves to `HOST_GATEWAY_ADDR` (`192.168.5.2`), or that address itself, opens nothing and logs a warning

The browser has the fixed address `172.29.0.2`. `ISTOTA_BROWSER_SUBNET` in `host.env` moves its network to another `x.y.z.0/24`. The rules for that address come from `istota-devbox-egress.service`, and `istota-stack up` does not start the browser while that unit is not active.

### Reads through a named exit

With [`[vpn] exits`](configuration/core.md#vpn) set and `browser` in `uses`, `/browse`, `/render`, `/screenshot` and `/extract` take an `exit`, the name of one. `--exit NAME` of `istota-skill browse get`, `render`, `screenshot`, `extract` and `links` sends it. `default` is the VPN's own exit. `/health` lists the names in `vpn_exits`, and `istota-skill browse exits` prints them. The list is empty when there are none.

The page opens in a context of its own, with no cookies or sign-ins, which closes after the read. While it is open it counts against `MAX_BROWSER_SESSIONS` and `BROWSER_MAX_TOTAL_SESSIONS`, and it closes no other session: with none free the answer is a capacity error. A challenge is solved as on any page. Every public address is read by the exit, `direct_hosts` included, and while the VPN is suspended the read fails whatever `when_down` says. A private address is refused, also one that `[private_hosts]` grants.

The answer has `exit`, with the `name` and the `relay` that was used. `relay` is null when it is not known, and for `default`. A screenshot has the same in its `X-Browse-Exit` header. A request that cannot be served is a 400 with one of these in `error`:

| `error` | Meaning |
|---|---|
| `exits_not_configured` | There are no exits, or the browser is not in `uses` |
| `unknown_exit` | No exit has this name. `exits` lists the names there are |
| `exit_with_session` | `exit` goes with neither `session_id` nor `keep_session` |
| `exit_needs_url` | The request names no page |

The skill has two more, and reads nothing after either: `exit_not_supported` when the browser image is too old for exits, and `exit_check_failed` when the browser did not list its exits.

In the container, each exit of each Chrome process has a listener of the egress proxy on loopback, at port `9400 + 32 * process + exit`, with `default` first. There are none without exits. The browser API asks a listener's `/relay-used` for the relay. Pages cannot reach these ports.

### The VPN container

With [`[vpn]`](configuration/core.md#vpn) on, one more container, `vpn`, holds the WireGuard connection. The browser and the daemon reach the listed sites through it, for what `uses` names. For a [named exit](configuration/core.md#vpn), they ask it for a connection to the relay's own proxy, on port 1080, and that proxy for the site. It has the address `172.29.0.3`, or the `.3` of `ISTOTA_BROWSER_SUBNET`. Turned off, it is removed.

`istota-stack vpn status` shows its state and the current exit, and `istota-stack vpn rotate` [moves to another server](cli/istota-stack.md#the-vpn-for-web-reads). `istota doctor --only runtime.vpn` checks the connection, as the daemon does every hour.

`istota-vpn-watch.timer` on the machine looks at the container every minute, restarts it when nothing gets through, and stops it when that does not help. The VPN is then [suspended](cli/istota-stack.md#the-vpn-for-web-reads), and `[vpn] when_down` decides what reads of its sites do. An outage is recorded in `/srv/app/istota/vpn/state.json`, which only the machine writes and the daemon, the web service and the browser can read. When that file is damaged, those reads go through the VPN or fail.

Beside it is `relays.json`, Mullvad's WireGuard relays with their country, city and owner. The same three services choose the relays of a [named exit](configuration/core.md#named-exits) from it at each connection, so they follow a new list without a restart. `istota-stack` writes it from the server list below.

The [provider's servers](configuration/core.md#vpn) are listed in `/srv/app/istota/vpn-servers/servers.json`. The VPN container can read it and not change it. Without that file it uses the list in its image. The list is fetched when the stack starts and before a suspended VPN is tried again, if it is more than a day old, and once a day while there are named exits.

### Console and API access

| | Reached at | Authentication |
|---|---|---|
| The console in the web UI, Admin > Browsers | A Unix socket per display in the `browser-console` volume | An admin's password or a mailed code. The web service signs in to VNC itself, from a read-only copy of the password |
| The noVNC page | Port 6080 on the machine's loopback, `https://127.0.0.1:6080/instances.html` | The VNC password. Its index lists live user ids to anyone who reaches the port |
| The API | Port 9223 on the machine's loopback, which on a Mac is the VM's | `Authorization: Bearer <token>` on every path except `/health`. A container with no token answers 503. Scoped requests need `X-Istota-User`: one path component, ASCII, with no control characters and no surrounding whitespace |

`istota-stack` generates the VNC password (eight letters and digits, `secrets/istota_browser_vnc_password`) and the token (`secrets/istota_browser_api_token`), on an update too when one is missing. A `VNC_PASSWORD` in `.env` replaces the first. VNC reads only a password's first eight characters. A password that begins with `#`, holds a line break, or contains `__SKIP__`, `__COMM__`, `__EMPTY__` or `__BEGIN_VIEWONLY__` stops the browser from starting.

A console closes after an hour, and within 30 seconds of the admin's credentials changing or their admin rights being removed. Each open, refusal and close is logged by the web process with the admin, the user and the duration. An open console does not keep a browser alive: a browser with no browse activity closes when its idle time runs out.

You and the bot share one mouse and keyboard. When a console closes, every button and key it held is released. Before the bot clicks or types it releases them again, so a drag of yours can end early, and closes any dialog Chrome has open. Before it opens a page it closes an open menu too. Printing is turned off.

The noVNC certificate is self-signed and made again each time the container starts.

### The health verdict and the watchdog

The container's healthcheck asks whether Chrome is alive, whether its DevTools endpoint answers, and whether the API can still drive it. Compose alone does nothing with the verdict. `istota-browser-watchdog.timer` reads it every minute. After two unhealthy reads in a row it restarts the container. After more than five restarts in 30 minutes it stops restarting and alerts, until `/var/lib/istota/browser-watchdog/crashloop_tripped` is removed. It also restarts the container once a day, after 05:00. It does nothing while the daemon is not running or there is no browser container. Its log is `/var/log/istota/browser-health.log`. `/health` on port 9223 has the CDP heartbeat in `cdp_healthy` and `cdp_consecutive_failures`.

## Credential files

Each credential is a file under `/srv/app/istota/secrets/`, named for the variable the daemon reads it from, in lower case. An empty file is a credential the install does not use.

| File | Credential |
|---|---|
| `claude_code_oauth_token` | The Claude subscription token |
| `istota_provider_anthropic_api_key`, `istota_provider_anthropic_extra_headers` | Anthropic's API key, also the Claude Code CLI's under `[brain.claude_code] auth = "api_key"`, and extra headers as one JSON object. `anthropic_api_key` is still read for one release |
| `istota_provider_openrouter_api_key`, `istota_provider_openrouter_extra_headers` | The same for OpenRouter |
| `istota_brain_native_api_key`, `istota_brain_native_extra_headers` | Old names, still read for one release for the native brain's provider |
| `istota_anthropic_listing_key` | [A key used only to list Anthropic's models](models.md#the-model-listing-key), read as a file by the daemon alone |
| `istota_nextcloud_app_password` | The bot's Nextcloud app password |
| `istota_web_oauth2_client_secret` | The Nextcloud OAuth client's secret |
| `istota_web_session_secret_key` | The key web sessions are signed with. `web` does not start without it |
| `istota_email_imap_password`, `istota_email_smtp_password` | The bot's mailbox. An empty SMTP password falls back to the IMAP one |
| `istota_caldav_password` | The calendar account |
| `istota_developer_gitlab_token`, `istota_developer_github_token` | [Retired](configuration/integrations.md#retired-account-settings). Copied once to the users' own Git accounts |
| `istota_google_workspace_client_secret` | The Google OAuth client's secret |
| `istota_servarr_sonarr_api_key`, `istota_servarr_radarr_api_key`, `istota_servarr_lidarr_api_key`, `istota_servarr_prowlarr_api_key` | One per app of the servarr skill |
| `istota_sms_telnyx_api_key`, `istota_sms_telnyx_public_key`, `istota_sms_telnyx_messaging_profile_id` | Telnyx |
| `istota_sms_twilio_auth_token`, `istota_sms_twilio_api_key_sid`, `istota_sms_twilio_api_key_secret` | Twilio |
| `istota_whatsapp_access_token`, `istota_whatsapp_app_secret`, `istota_whatsapp_verify_token` | WhatsApp's Cloud API |
| `istota_browser_api_token`, `istota_browser_vnc_password` | The browser container's, generated |
| `istota_vpn_wireguard_private_key`, `istota_vpn_wireguard_preshared_key` | The WireGuard keys of [`[vpn]`](configuration/core.md#vpn), which only the VPN container gets. Most providers give no preshared key |
| `istota_cloudflare_tunnel_token` | The token of [the tunnel](#the-tunnel-container), which only that container gets |

`istota-stack put-files` writes these files and `config/admins` from JSON on stdin, `{"secrets": {"<file>": "<value>"}, "admins": "<text>"}`. It exits 0 when nothing changed and 2 when something did, and prints no value. A running stack reads a changed file when it restarts.

## Logs

Every service logs to the systemd journal under its container's name, and `docker logs` and `istota-stack compose logs` read the same lines. `provision.sh` caps the journal at 500 MB. Devbox containers are the exception: they keep their own rotated `json-file` logs. The compose file's own default, outside `istota-stack`, is `json-file` too. [What `logs` prints and redacts](cli/istota-stack.md#what-logs-prints-and-redacts) covers `istota-stack logs`.

nginx writes a line for each request, with the URL's path and query. Paths that carry a token have no line, such as those of the one-use links, calendar feeds and location pings. A request that nginx refuses before it has read the headers, such as a malformed one, is logged with the client's IP address, the method and the status, and without the URL.

The daemon's first log line, `STARTUP Running istota <version> (image <tag> <commit>)`, names the release and the commit the image was built from. The version in the admin dashboard is `<version>+<short commit>` for anything but a release tag.

## Used by

- [How to manage the stack](../how-to/operate/manage-the-stack.md)
- [How to set up ingress and TLS](../how-to/operate/set-up-ingress-and-tls.md)
- [How to run the browser container](../how-to/operate/run-the-browser-container.md)
- [How to run devboxes](../how-to/operate/run-devboxes.md)
- [How to back up the stack](../how-to/operate/back-up-the-stack.md)
- [How to recover a lost installation](../how-to/operate/recover-a-lost-installation.md)
