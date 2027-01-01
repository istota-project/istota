---
sidebar_label: istota-stack on the VM
---

# istota-stack on the VM

`istota-stack` controls the containers of an install: updates, setup, credentials, moves and disk space. `host/provision.sh` installs it on the machine. It works on `/srv/app/istota`, with the compose file of the deployed release in `/srv/app/istota/src`.

Run it as root on the machine. On a Mac, [the Mac's own `istota-stack`](istota-stack-on-the-mac.md) passes on every verb that it does not handle itself, without `sudo`. What is inside the containers has another command, [`istota`](istota.md).

## Verbs

| Verb | What it does |
|---|---|
| `update` | Verifies a release, builds it and switches to it. See [Update and rollback](#update-and-rollback) |
| `rollback` | Goes back to the previous release, when that one can run the database |
| `local-layers` | Builds Claude Code and Chrome on images that were loaded and not built, and a missing devbox image in the Mac app's VM |
| `latest-tag` | Prints what `update --unsigned latest` would install |
| `check-image` | Exits 2 when the image lacks what `config.toml` needs |
| `release-key` | Prints the key that releases are verified against, and the retired ones |
| `trust-signer` | Changes that key by hand |
| `setup` | Asks the setup questions. See [Setup](#setup) |
| `setup-code` | Prints the address and the code of a browser setup that is running |
| `setup-cancel` | Ends one |
| `apply` | Applies a settings plan. See [Settings and credentials](#settings-and-credentials) |
| `config-apply` | Applies what an admin asked for in the web editor. A service runs it |
| `put-files` | Writes credential files and the list of admins |
| `push-key` | Makes or imports the key for private push previews |
| `plugins` | Installs [skill plugins](../../how-to/extend/install-a-plugin.md), or lists them |
| `up` | Starts the stack. See [Running the stack](#running-the-stack) |
| `down` | Stops it |
| `hold` | Keeps the containers off the network, or lets them back on |
| `logs` | Prints the logs with secrets taken out |
| `vpn` | Shows the VPN for web reads, moves it to another server, checks it, or ends its suspension. See [The VPN for web reads](#the-vpn-for-web-reads) |
| `public-address` | Gives a local install a public name, or shows whether it can be reached there. See [The public address](#the-public-address) |
| `exec` | Runs a command in the daemon's container |
| `compose` | Runs `docker compose` with the stack's files and settings |
| `host-env` | Prints or sets a value of `host.env` |
| `browser-grant-addresses` | Prints which private addresses the browser may reach. The firewall uses it |
| `reclaim` | Lists what the stack left on the disk, or deletes it |
| `compact` | Prints how much of the database is empty space, or gives that space back with the stack stopped |
| `import-bare-metal` | Brings in a bare-metal install. See [Moving an install in](#moving-an-install-in) |
| `retire-bare-metal` | Deletes what the old Ansible role installed |
| `restore` | Puts back a backup on a stack that was never set up |
| `import-standalone` | Brings in a standalone install from a Mac |
| `localize-workspace` | Moves a workspace out of Nextcloud onto the machine's disk |
| `stage` | Takes a file that the Mac sent. The Mac's command uses it |
| `unstage` | Deletes it again |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done, or nothing to do |
| 1 | Refused or failed. The reason is on stderr |
| 2 | `apply`, `put-files` and `plugins sync`: something changed. `compact --apply`: refused, and nothing was written. `check-image`: build again. `localize-workspace`: copied, with some files skipped. `import-standalone`: done in part, and safe to run again. `restore`: done in part, and a second run is refused once the main database is back. See [the recovery steps](../../how-to/operate/recover-a-lost-installation.md) |
| 3 | `rollback`: the previous release cannot run the database. Nothing changed. `setup --web`: the code was not entered within an hour, or an hour without a request. `localize-workspace`: a disk error partway |
| 4 | `setup --web`: too many wrong setup codes |
| 64 | A usage error |
| 65 | A release, a tag or a signature was refused |
| 78 | `logs`: a file with a secret could not be read. Nothing was printed. `public-address`: refused, and nothing was changed |

`exec` and `compose` return the status of the command they ran.

## One at a time

A verb that changes something takes a lock. A second one waits up to ten minutes, and then fails and names the verb that holds it. `setup --web` does not wait. `config-apply` ends quietly and tries again later. Both do wait for `vpn watch`, which a timer starts. `vpn watch` itself takes the lock only during an outage of the VPN and to fetch a new server list, and does nothing that minute if another verb holds it.

These take no lock: `latest-tag`, `check-image`, `release-key`, `setup-code`, `setup-cancel`, `logs`, `exec`, `compose`, `stage`, `unstage`, `browser-grant-addresses`, `local-layers --status`, `plugins status`, `vpn status`, `public-address status`, and `hold`, `host-env KEY`, `reclaim` and `compact` when they only print.

## Update and rollback

```bash
istota-stack update                          # the newest signed release
istota-stack update TAG                      # this one
istota-stack update --unsigned TAG           # without checking the signature
istota-stack update --unsigned latest        # the tip of main
istota-stack update TAG --bundle FILE        # the tag from a git bundle, not from the network
istota-stack update TAG --images DIR [--bundle FILE]   # with signed images, loaded and not built
istota-stack rollback
istota-stack latest-tag
istota-stack check-image
```

**`--unsigned` runs code as root that nobody vouched for.** It drops the check for this one run. `--bundle` and `--images` cannot be combined with it.

The running tasks are interrupted when the stack switches. Take [a backup](../../how-to/operate/back-up-the-stack.md) first: a new release can change the database so that the older one no longer runs it.

### What update does

With no tag, `update` picks the newest `vX.Y.Z` by version number, so `v0.10.0` is newer than `v0.9.9`.

| Case | Result |
|---|---|
| The install already runs the newest release | Its signature is checked against the present key, and nothing is installed. Exit 65 when it fails, as after `trust-signer` |
| The install runs a later commit than the newest release | Nothing is done |
| The repository has another tag under a name the checkout knows | The fetch fails with git's own message, and the tags are named. Nothing is changed |
| The newest tag fails its check | Exit 65. An older release is never installed instead |
| A tag is named | It is built again, even when it is the one running |
| A branch, a commit, or a tag that is not signed with the release key | Refused with 65. `--unsigned` drops the checks of the signature, not the need for a tag |
| A tag signed by a [retired key](../release-signing.md#retired-keys) | Refused with 65. A key the machine's history retired is refused even when `allowed_signers` holds it. `trust-signer` sets the current one |
| `--unsigned latest` | The tip of `main`, recorded as `main-<first 12 hex of the commit>`. A rollback to it is not verified |
| `--bundle FILE` | Takes the tag from the file, and never replaces a tag that is there |
| `--images DIR` | Loads `images-TAG.tar` after checking the signed `images-TAG.json`: the tag, the archive's SHA-256 and the id of each image. A refused archive changes nothing. Then builds the [local layers](#local-layers) |

The release's own `istota-stack` does the rest. It builds the images, writes `ISTOTA_TAG` and `ISTOTA_PREVIOUS_TAG` to `.env`, and starts the stack. When the release changed what `provision.sh` installs, that runs last. `update` also says when an automatic update of the operating system waits for a reboot, even when there is no new release.

| If this fails | Then |
|---|---|
| The build | The old release goes on running, with the old files |
| The stack does not come up | The new release stays in place. The machine is still provisioned, and the command fails |

An update follows a change of the release key only when the tag carries it, signed by both keys. See [Release signing](../release-signing.md).

`rollback` asks the previous release whether it can run the database, and exits 3 when it cannot. It needs that release's images. When they are gone, `istota-stack update <previous tag>` builds them. A tag that no longer names what the update recorded is refused with 65.

Release 0.59.0 and older know only one reader for a turn in the [memory search](../memory.md#searching). While one of them runs on the database of a newer release, the other people in a room do not find the turns that were stored once for their author and the room. Removing a user, or a shorter `memory_retention_days` for users than for rooms, then deletes such turns for the room too. The next update brings back what is still there.

A release that old also misses a check on such turns. In a room that was private before others joined, the bot can then recall words from an old message that the room's transcript does not show, when the message's author asks there. This concerns messages older than `task_retention_days` only.

### What update removes

The images of the running and the previous release stay. Those of older releases are removed, and so are nameless images that the stack's builds left. Containers, volumes and other images stay.

Docker's build cache is cut to about 2 GB before a build and after a failed one. After a build that worked, all cache it did not use is removed. **The cache is shared with other builds on the machine.** What was freed is in `/srv/app/istota/reclaimed.log`. A cleanup that fails is only a warning.

### Local layers

```bash
istota-stack local-layers                    # build what is missing
istota-stack local-layers --status           # one JSON line each: absent, building, ready or failed
```

A release's images do not hold Claude Code or Google Chrome, which may not be passed on. This builds them on the machine: Claude Code as `istota:TAG-cc` and Chrome as `istota-browser:TAG`. `ISTOTA_LOCAL_LAYERS` in `host.env` says which; both when it is not set. `update --images` runs it. **A new layer restarts a running stack on the new image, which interrupts running tasks.** A Chrome layer built for another version than the one the release pins, older or newer, is built again. A Claude Code layer that `ISTOTA_LOCAL_LAYERS` no longer names goes out of use. Node.js, for tasks that build JavaScript projects, goes into the Claude Code layer when [`INSTALL_NODE`](../environment-variables.md) says so. If it cannot be installed, Claude Code goes in without it and the exit code is 1. A layer that fails leaves the stack on the release's own image, is tried again next time, and gives exit code 1.

In the Mac app's VM it also builds the [devbox](../stack.md#devboxes) image when one is wanted and missing, and starts the devboxes. It does this only while the stack is running. `--status` does not list that image, and a failed build gives exit code 1.

### The release key

```bash
istota-stack release-key [--json]            # the key, its fingerprint, the last rotation, retired keys
istota-stack trust-signer [--force] KEY      # KEY is one line of an SSH public key
```

**Whoever holds this key can put any code on the machine.** `trust-signer` prints the fingerprint of the key and uses it from then on. Compare it with one you got another way. A key that was retired is refused without `--force`. See [How to verify and rotate the release key](../../how-to/operate/verify-and-rotate-the-release-key.md).

## Setup

```bash
istota-stack setup [--force] [OPTIONS]       # in the terminal
istota-stack setup --web [--local]           # in a browser: prints an address and a one-use code
istota-stack setup --web --force [--local]   # change a running install in a browser
istota-stack setup --desktop-app             # hand a local install to the Mac app
istota-stack setup-code
istota-stack setup-cancel
```

It needs a release that is installed. Without `--force`, it refuses when the install has a `config.toml`. `--local` serves the page at `localhost` only.

**With `--force`, every setting in `config.toml` that no question covers goes back to its default.** Before it changes anything, `.env`, `host.env` and `rclone.conf` are copied to `/srv/app/istota/backups/setup-<time>/`, and `config.toml` to `config.toml.bak.<time>`. The newest ten of each stay.

`setup --web --force` stops the stack while the page is open. If the run does not finish, because of Ctrl-C, `setup-cancel` or an idle hour, the old files are put back and the stack starts on them.

The terminal setup only writes the files. It then prints the commands to run. [Setup questions](../setup-questions.md) has the questions, the options and what is written.

## Settings and credentials

```bash
istota-stack apply PLAN [--secrets-file FILE] [--no-restart] [OPTIONS]
istota-stack config-apply
istota-stack put-files [--dry-run] < FILE.json
istota-stack push-key create [--force]
istota-stack push-key import [--force] < FILE
istota-stack plugins sync [--force] [--no-restart]
istota-stack plugins status
istota-stack host-env KEY
istota-stack host-env KEY=VALUE …
```

| For | Good to know |
|---|---|
| Applying a plan | Takes the [options of `istota apply`](../settings-plan.md#commands). **`--prune` deletes what the plan leaves out.** It prints one JSON result. When a change needs it, the stack restarts once. `--no-restart` leaves that to the next `apply` without the option. `--check` does not look at the install. The credentials file must be a plain file with mode 0600 |
| Writing credential files | Reads `{"secrets": {"NAME": "VALUE"}, "admins": "TEXT"}` from stdin. `null` keeps the file that is there, or makes an empty one, and names that are left out stay. An empty string empties a credential. `admins` replaces the whole list. It restarts nothing, so restart the stack for a new credential to be used |
| The push key | Neither form replaces a key without `--force`. After that, every device has to enroll again. `import` reads the key from stdin, and not from a terminal |
| Plugins | Installs the wheels in `plugins/src/` and restarts the daemon and the web UI onto them. `status` lists the wheels and says whether they are the ones installed. See [what `plugins sync` does](../plugin-packages.md#plugins-sync) |
| A value of `host.env` | Keeps every other line. Nothing is restarted or provisioned: run `/srv/app/istota/src/host/provision.sh` for a value it reads, or `systemctl restart istota-devbox-egress` for one that only the firewall reads. Setting `RELEASE_SIGNING_KEY` has the checks of `trust-signer` |

## Running the stack

```bash
istota-stack up
istota-stack down
istota-stack exec COMMAND …
istota-stack compose ARGUMENTS …
istota-stack logs [--since 30m|24h|7d]
istota-stack hold [on|off]
istota-stack vpn status
istota-stack vpn rotate
istota-stack vpn watch
istota-stack vpn resume
istota-stack browser-grant-addresses
```

`down` interrupts running tasks. The stack starts again at the next boot unless `systemctl disable istota-stack` says otherwise. `up` refuses when there is no `config.toml`. When `istota-devbox-egress.service` is not active and cannot be started, `up` leaves out the browser, and nginx in `proxied` mode, with a warning, and starts the rest. It starts them too when the unit failed only on `HOST_PRIVATE_BLOCK` or `HOST_PRIVATE_ALLOW`, and warns. `exec` runs as the daemon's user (uid 10001), and the stack must be up. **`compose` can delete containers and volumes**, as `docker compose` can.

### What hold blocks

`hold on` keeps the containers off every network but their own until `hold off`, also after a reboot. `hold` alone says whether it is on. Either change restarts a running stack.

| | While the hold is on |
|---|---|
| Containers to anything outside, name lookups included | Blocked, also for connections that were open |
| Containers to each other, and answers to someone who uses the web UI | Work |
| Image builds | Work |
| Programs on the machine outside containers: the Nextcloud mount, certificates, name lookups | Not blocked |
| Container name lookups when the machine's own resolver is on `127.0.0.1` | Still answered, because Docker asks from the machine |

`istota doctor` warns with `runtime.egress_hold`, and the checks that need the network fail.

`up` refuses when the hold is on and its firewall table is gone, which a restart of `nftables.service` causes. `hold on` puts it back. To keep the machine itself off the network, use a firewall outside it. On a Mac there is none that could tell the VM's traffic from the Mac's.

### The VPN for web reads

When [this machine cannot read `config.toml`](../configuration/index.md#how-it-is-read), `vpn status`, `rotate` and `resume` name the line, change nothing and exit 1.

`vpn status` prints whether [`[vpn]`](../configuration/core.md#vpn) is on, the provider, where the exit should be, what uses it, the sites it is for, what their reads do if it fails, the state of its container, and the current exit with its address, city, country and hosting company. When the container is not healthy, it adds the container's last errors. During an outage a `state:` line says since when the VPN is down, or since when it is suspended, why, what reads of its sites do now and when it is tried again. A container that restarts again and again usually has a country, city or relay that the provider does not list. The command changes nothing, and exits 0 whatever it finds about the VPN.

For the [named exits](../configuration/core.md#named-exits), and for `owned_only`, it adds:

| Line | What it says |
|---|---|
| `exits:` | For each exit, its place if it has one, the relays it has now, in the order they are tried, and the sites that use it |
| `server list:` | When the list was fetched that relays are chosen from, and how old it is. Shown when an exit is a place or `owned_only` is on |
| `warning:` | An exit with no relay, and why. For a place that Mullvad does not have, up to three names close to it. Also relays that `owned_only` leaves out of a written list, relays that the provider does not have, sites whose exit does not exist, named exits with another provider than `mullvad`, and settings that no server of the provider matches |

It does not read through the named exits, as [`runtime.vpn`](../doctor-checks.md) does.

`vpn rotate` restarts the container, waits up to 60 seconds for the connection, and prints the old and the new exit. Reads of the VPN's sites fail until it is up again. Named exits keep their relays. The new server is a random one that matches the settings, so it stays in the configured country and can be the same one, which the command then says. When the settings name one relay or a `custom` server, or the server list has only one server that matches them, it restarts nothing. It exits 1 when the VPN is off, suspended, cannot start, has no container or is held, and when the connection does not come up in time. Another address can end sign-ins and Cloudflare clearances of open browser sessions.

`vpn watch` is one check of the VPN. `istota-vpn-watch.timer` runs it every minute. It does nothing while the VPN is off, nothing uses it, it has no sites and no named exits, the daemon is not running, or [the hold](#what-hold-blocks) is on.

| What it finds | What it does |
|---|---|
| The container is healthy | Nothing. If there was an outage, it ends it |
| Nothing gets through the VPN, and the machine's own connection works | Counts a failed check |
| Nothing gets through either way | Counts nothing |
| A second failed check in a row | Restarts the container, once in each run, and waits up to 60 seconds for it |
| Still down after three restarts | Suspends the VPN: stops the container and writes a warning to the journal |
| Settings that cannot work, such as a missing key or a country the provider does not list | Suspends the VPN without the three restarts |
| A suspended VPN whose next try is due | Starts the container. If it connects, the suspension ends |

While the VPN is suspended, reads of its sites do what [`when_down`](../configuration/core.md#vpn) says. It is tried again after 5, 10, 20 and 40 minutes, and then every hour. With a missing setting or key it is tried again once that is corrected. When the container itself reports an error and exits, as it does for a country the provider does not list, it is tried again every hour, and at once when a setting of the VPN changes. A change of `when_down` takes effect during a suspension, and `up` ends one when other settings of the VPN changed. `vpn watch` exits 0 whatever it finds, and 1 only when the check itself could not run.

With a named exit in the settings, `vpn watch` also keeps the list of Mullvad's servers up to date. When the list is more than a day old and there is no outage, it fetches a new one. The request goes to Mullvad from the machine's own address, and no container restarts for it. After a fetch that failed it waits an hour, and the exits go on with the list they have.

`vpn resume` tries a suspended VPN at once and waits up to 60 seconds for the connection. If it does not connect, the VPN stays suspended, the container's last errors are printed, and the waits between tries begin again at 5 minutes. It exits 1 then, and when the VPN is held, cannot start or has no container. When the VPN is not suspended, it says so and exits 0.

All four ask `am.i.mullvad.net`, whichever provider is used: for the exit, and `vpn watch` for whether anything gets through. `vpn watch` asks it nothing while the container is healthy.

### The public address

```bash
istota-stack public-address [status] [--json] [--no-check]             # the names, the front and a check
istota-stack public-address set NAME --tunnel [--token-file FILE]      # through a Cloudflare tunnel the stack runs
istota-stack public-address set NAME --proxy                           # behind a tunnel or proxy you run
istota-stack public-address off [--forget-token]                       # at the local address alone
```

[How to reach a local install from outside](../../how-to/operate/reach-a-local-install-from-outside.md) has the steps around it. `set` and `off` write [`[site] public_hostname` and `tunnel`](../configuration/core.md#site). A changed name restarts the daemon, the web app and nginx, which interrupts running tasks. A new token for the same name replaces only the tunnel's container. The same values change nothing.

| Option | Effect |
|---|---|
| `--tunnel` | Runs [the tunnel container](../stack.md#the-tunnel-container). It asks for the token without showing it, or reads it from stdin. Empty input keeps the stored one. The token alone or Cloudflare's whole install command is accepted, and only its form is checked |
| `--token-file FILE` | Takes the token from a file on the machine: a regular file, not a link, that only its owner can read |
| `--proxy` | Runs no tunnel, stops one that ran, and prints what the front has to do. A stored token is kept |
| `--forget-token` | With `off`: empties the token's credential file too |
| `--json` | With `status`: one JSON object |
| `--no-check` | With `status`: leaves the check from outside out, which can take half a minute |

`set` and `off` wait up to two minutes for Istota to answer again after a restart. `set` with `--tunnel` then waits up to 60 seconds for the tunnel to connect. It does not check the token with Cloudflare, or whether the name leads here; `status` does.

`set` refuses with 78 when:

- the stack is not set up, or its ingress is `direct` or `proxied`,
- [this machine cannot read `config.toml`](../configuration/index.md#how-it-is-read), and then it names the line,
- the name is not a DNS name of two labels or more,
- Open Cloud Mesh is on and the name is that of your Nextcloud,
- nobody could sign in from outside: there is no Nextcloud sign-in, and no user with an email sign-in who has a password or could be mailed a code,
- there is no token, or the text is not one.

| Code | Meaning |
|---|---|
| 0 | Done, or nothing to do. For `status`: the state could be read, whatever it is |
| 1 | It failed, or the tunnel did not start or connect in time. The setting stays, and the tunnel goes on trying |
| 64 | A usage error |
| 78 | Refused |

`status --json` has these keys:

| Key | Value |
|---|---|
| `hostname` | The public name, or empty |
| `local_address` | The address on this machine |
| `tunnel` | `cloudflare`, `proxy` or `off` |
| `tunnel_state` | `connected`, `connecting`, `stopped`, `left_out`, or empty without a tunnel |
| `tunnel_problem` | Why it is not connected, or empty |
| `reachable` | `true`, `false`, or `null` when that is not known |
| `problem` | A code, or empty |
| `message` | The same in words, with what to do |

The codes of `problem` that come from the machine: `not_set_up`, `config`, `stack_stopped`, `held`, `no_token`, `tunnel_left_out`, `tunnel_stopped`, `off_unfinished`, `not_checked` and `check_failed`. Those that come from asking the public name, as [`web.public_address`](../doctor-checks.md#web) does: `dns_failed`, `no_dns`, `refused`, `timed_out`, `tls_failed`, `unreachable`, `private_address`, `starting`, `tunnel_down`, `service_unreachable`, `access`, `blocked`, `host_rewritten`, `visitor_hidden`, `redirected` and `not_istota`.

| What happens to the install | The public address |
|---|---|
| `setup --force` with ingress `local` | Stays |
| `setup --force` with `direct` or `proxied` | Is taken out, and setup says so. The token stays until `off --forget-token` |
| `restore`, `import-standalone` | Comes along without the token. Run `set` with `--tunnel` again |
| `rollback` to a release without this | Is ignored with a warning, and the tunnel's container is removed |

### What logs prints and redacts

`logs` prints the containers' logs and the journal of the machine's Istota services, of the last 24 hours or since `--since`. In every line it replaces:

- each value in the stack's secret files: `secrets/`, the master key and the web key in `data/`, a setup code, and the credentials in `.env` and `rclone-rc.env`. They read `[redacted]`
- in every web address, the user name and password, and all that follows `?` or `#`

When a secret file cannot be read, it prints nothing and exits 78. **A credential written directly in `config.toml` is not replaced.** `istota doctor --only security.inline_credentials` finds those. Messages and names of people are not secrets to it, so read the output before you pass it on.

## Disk space

```bash
istota-stack reclaim                         # list, with sizes
istota-stack reclaim --apply NAME …          # delete these; cannot be undone
istota-stack compact                         # how much of the database is empty space
istota-stack compact --apply                 # stop the stack, give it back, start the stack
```

### What reclaim lists

| Name | What it is | When it is kept |
|---|---|---|
| `old-state-volume` | The state from before it moved to `/srv/app/istota/data`, **with its database** | A container uses it, a compose file names it, or the state folder does not have the same master key. The volume may then be the only copy |
| `test-cache-volume` | A cache from a test run | A container uses it, or a compose file names it |
| `legacy-browser-profile` | The old shared browser profile, with its sign-ins | It is not a plain folder |
| `containerd-images` | Images from before Docker moved to overlay2 | |
| `root-caches` | Root's `uv` and `npm` caches | |

An item that is kept, or that cannot be deleted, stays, and the command exits 1. A name it does not know exits 64.

It also reports space in Docker's store that no image or container accounts for, and leaves it. An update warns when that is over 5 GB; some difference is normal. `docker system prune -a` may not free it, and removes the images that `rollback` needs.

### compact

Without `--apply` it prints [the report of `istota memory compact`](istota.md#memory-compact) and stops nothing.

With `--apply` it stops the daemon, the web process and the WhatsApp sidecar, compacts the database, and starts the stack again, also when the compacting failed or was interrupted. A task that is running is cut off. It takes up to a few minutes. A stack that was stopped before stays stopped.

It needs free space on the machine's disk: twice the size of the database's pages in use, plus 64 MiB. That is checked after the stop, so a refusal costs a short stop too. The report says beforehand whether there is enough.

| Exit code | Meaning |
|---|---|
| 0 | Done, or reported |
| 1 | Failed, or done and the stack did not start again. Then run `istota-stack up` |
| 2 | Refused by `istota memory compact`. Nothing was written |

A second `compact --apply` at the same time waits for [the lock](#one-at-a-time), like every verb that changes something.

## Moving an install in

```bash
istota-stack import-bare-metal DIR [OPTIONS]
istota-stack retire-bare-metal --namespace NAME [--dry-run]
istota-stack restore [--date YYYY-MM-DD] [--force] [--hold] < KEYFILE
istota-stack import-standalone DIR --hostname HOST [--dry-run] < ENVFILE
```

`import-bare-metal`, `restore` and `import-standalone` refuse while a container of the stack runs. The last two are for a stack that was never set up. `restore` takes [some of the backup's `.env` and `host.env`](../backups.md#the-settings-a-restore-takes) and lists the rest.

| For | Good to know |
|---|---|
| From a bare-metal install | Takes an export of the old machine. See [How to move from bare metal](../../how-to/install/move-from-bare-metal.md) and [the options](../bare-metal-import.md) |
| Afterwards: `retire-bare-metal` | **Cannot be undone.** Deletes the old services, `/etc/NAME`, `/var/lib/NAME`, the old Docker project and firewall rules, and the old user with everything in `/srv/app/NAME`. Look at `--dry-run`, and keep a copy, before you run it. It refuses unless the new stack's service runs |
| From a backup | Reads the master key from stdin, and the settings and databases from the backups in the workspace. It keeps this machine's release. `--force` accepts a backup whose database is empty. `--hold` turns [the hold](#what-hold-blocks) on first, so that the copy cannot read mail or send messages until you allow it. See [How to recover a lost installation](../../how-to/operate/recover-a-lost-installation.md) |
| From a standalone install | Run it [from the Mac](istota-stack-on-the-mac.md#import-a-standalone-install), which prepares `DIR` |

## Moving the workspace

```bash
istota-stack localize-workspace [--copy-only] [--resume] [--dry-run] [--no-note] [--accept-skipped]
```

[How to move to a local workspace](../../how-to/install/move-to-a-local-workspace.md) has the steps and the way back.

| Option | Effect |
|---|---|
| `--dry-run` | Walks the files and reports. Changes nothing |
| `--copy-only` | Stops the stack's writers and copies, and changes neither the settings nor the mount. **The writers stay stopped** |
| `--resume` | Goes on with an earlier copy |
| `--no-note` | Writes no `MOVED.md` |
| `--accept-skipped` | Goes on although some files could not be copied. Without it, a terminal asks, and a script stops there |

When it stops after the copy began, the stack is down. `istota-stack up` starts it on the old workspace, and `--resume` goes on.

### What localize-workspace does

1. Checks that `config.toml` uses the workspace in Nextcloud and was not written by `istota apply`, and that `/data/workspace` is empty or `--resume` was given. A refusal here stops nothing.
2. Stops `daemon`, `web` and `whatsapp-baileys`. `nginx` and `signaling` go on.
3. Copies `Users/`, `Channels/`, `Groups/` and `PERSONA.md` from `/mnt/shared` to `/data/workspace`. The bot's other Nextcloud files stay where they are: `Talk/`, folders that people shared with it, and `Backups/`.
4. Rewrites `config.toml`: `workspace_path = "/data/workspace"`, no `workspace_mount_path`, and `auto_share_bot_dir = false`. The old file stays as `config/config.toml.pre-localize`.
5. Writes `MOVED.md` into each user's bot folder in Nextcloud, which tells them that the folder is now an old copy. A user who has a file of that name keeps it and is named. This is the only change to the files in Nextcloud, and a failure here is only a warning.
6. Sets `STORAGE=local` in `host.env` and runs `provision.sh`, which turns the mount off. It first waits up to two minutes for files that are still being uploaded. **A file that is not uploaded by then is named, and is uploaded only when the mount is started again.**
7. Starts the stack and builds the memory index again.

## Used by the Mac's command

```bash
istota-stack stage [--daemon] PATH
istota-stack unstage PATH
```

`stage` moves a file or folder into a new folder under `/srv/app/istota/staging/` that only root can read, or with `--daemon` only the daemon's user, and prints where. `unstage` deletes it.

## Used by

- [How to manage the stack](../../how-to/operate/manage-the-stack.md)
- [How to update Istota](../../how-to/operate/update.md)
- [How to send web reads through a VPN](../../how-to/operate/send-web-reads-through-a-vpn.md)
- [How to install Istota on a server](../../how-to/install/install-on-a-server.md)
