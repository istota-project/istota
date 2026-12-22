---
sidebar_label: Move from bare metal
---

# How to move a bare-metal install to the stack

This guide shows you how to move an install that the old Ansible role put on a Debian host onto a machine that runs the stack. Such an install has systemd units named after its namespace (`<ns>-scheduler`, `<ns>-web`, …), state under `/srv/app/<ns>`, secrets in `/etc/<ns>/secrets.env` and an update cron that runs every two minutes.

The move is a copy with the service stopped. `host/export-bare-metal.sh` stops the old install and writes one tarball of its state. `istota-stack import-bare-metal` reads that tarball on the new machine. A workspace on an external Nextcloud does not move: the new machine mounts the same Nextcloud at the same path. [What the bare-metal import moves](../../reference/bare-metal-import.md) lists what goes where, what is rewritten and what is left behind. Read it before you plan the move.

Two rules hold throughout:

- **The old and the new daemon must never run at once.** They would read the same Talk rooms, mailbox and webhooks, and both would answer.
- **The export holds every credential and every database.** Keep it where only root and uid 10001 can read it, and delete it at the end.

## Before you start

Two choices shape the steps. The stack runs either on a new VM or on the old host itself (see [In place, on the old host](#in-place-on-the-old-host)). Traffic reaches it in one of two ways, which should match how it reached the old host: `direct`, where the stack's nginx serves TLS on a public address, as a role install with its own certificate did, or `proxied`, where a reverse proxy you run in front forwards to it. Steps that apply to one case only say so.

1. **Provision the new VM** with `host/provision.sh`, then `istota-stack update <tag>` and `istota-stack setup` with the answers this install needs: full Nextcloud integration if the old host mounted Nextcloud, the ingress mode above, the same public hostname. Do not start the stack. Its first start comes after the import. For the same reason, do these steps by hand rather than through `install.sh --server`, which starts the stack as soon as setup has written a config.
2. **Keep the public hostname.** Talk's bot callback, the Nextcloud OAuth redirect URIs, the Meta and Twilio or Telnyx webhook URLs and the signaling server's backend URL are all keyed to it. Only where the name points changes.
3. **Work out how the name will move.**
   - *Behind a reverse proxy:* read its configuration for this hostname and write down the address and port it forwards to, the scheme it uses, and how it sets `X-Forwarded-For`. In `proxied` mode the stack listens on plain HTTP, so the cutover changes the scheme as well as the address, unless the stack runs with `TLS_CERT_SOURCE=files`. With `trusted_proxy_hops = 2`, the chain the app reads is `<client>, <proxy>`, which is right for one proxy in front of the stack's nginx.
   - *Serving directly:* the name resolves to the old host's address. A new VM needs that address moved to it, or a DNS change (lower the record's TTL a day ahead). In place, the address stays, but the old host's nginx holds 80 and 443, and has to stop before the stack's nginx can bind them. Bring the certificate across too, or let the stack issue its own (`TLS_CERT_SOURCE=acme`).
4. **Find a way to hold the name**, if you can: a maintenance page on the reverse proxy that answers every request for this hostname with a 503. It keeps webhook deliveries and logins from landing on either side mid-copy. Without one, stopping the old units is the hold, and anything that arrives in the window fails and is retried by its sender, or is lost.
5. **Copy the rclone configuration.** Copy `~/.config/rclone/rclone.conf` from the old service user's home to `/srv/app/istota/rclone.conf` on the new machine by hand. It is not in the tarball.
6. **Check the export fits.** The export streams to stdout, so it needs no space on the old host beyond the database snapshot, which sits in a scratch directory beside the databases and is deleted when the script exits.
7. **Rehearse** ([below](#rehearsal)), and time the rehearsal's stop-copy-start: that is the downtime to announce.

## Rehearsal

The rehearsal runs in a local Lima VM provisioned from `host/lima/istota.yaml`. It holds the production credentials, so it must not become a second live bot: it would poll the production Talk rooms and mailbox, answer users, and write into the production Nextcloud.

1. On the old host, take an online export. Nothing is stopped and the update cron is not checked:

   ```sh
   ssh root@<old-host> /path/to/export-bare-metal.sh --namespace <ns> --no-stop > rehearsal.tar
   ```

   The export's `MANIFEST` records `mode=online`, and the import refuses such an export without `--rehearsal`: it is a copy of a bot that is still running.

2. Point the rehearsal VM's rclone remote at a copy of the workspace, never at the production mount: `rclone sync` the users' folders into a scratch remote, and name that remote in the VM's `rclone.conf`.
3. Set the VM up in local ingress first (`istota-stack setup` with `--ingress local`), with `STORAGE=nextcloud` and that scratch remote. The import rewrites `config.toml` but not the stack's `.env` or `host.env`, so the VM's own ingress and storage have to match what the import is told: a VM left in another mode refuses to start on the imported config, and says why. Then unpack and import with `--rehearsal` and `--ingress local` (the import command is in step 6 of the cutover). If the config runs Claude Code and the image was built before the import, `istota-stack check-image` says so and names the `update` that rebuilds it. The import switches off every loop and delivery path that can reach a person or another service, each through a switch the daemon already reads, and prints each change. [What a rehearsal switches off](../../reference/bare-metal-import.md#what-a-rehearsal-switches-off) is the full list.

   Two paths stay open and are yours to watch. A newer release can add a module job that the old database did not hold, and it arrives switched on. A job added to a user's `CRON.md` between the export and the workspace copy is switched on as well: compare `!cron` with the export if you copied the workspace later. A task you run by hand still uses that user's stored credentials.
4. Check the import: the printed config changes and rebase counts, `istota doctor` clean apart from what the withheld credentials explain and the `runtime.bare_metal_import` warning that names the copy as a rehearsal, the web UI logging in, and one task run by hand with `istota task`, which also confirms a `claude_code` brain runs on the token alone.
5. Delete the rehearsal VM afterwards. It holds the master key and every user's data.

## Cutover

Every step on the old host, on a reverse proxy and in DNS is a change to production. Read each one before running it.

1. **Hold the public name**, if you have a maintenance page for it. Otherwise go on: step 3 stops the old units.
2. **Disable the update cron** on the old host: comment out the line in `/etc/cron.d/<ns>-update`, or move the file out of `/etc/cron.d`. The export refuses while it is enabled, because the cron resets the checkout and restarts the units on any new commit, which would bring the old daemon back beside the new one.
3. **Export.** As root on the old host:

   ```sh
   ssh root@<old-host> /path/to/export-bare-metal.sh --namespace <ns> > export.tar
   ```

   In this mode the script stops and disables `<ns>-scheduler`, `<ns>-web`, `<ns>-webhooks` and `<ns>-whatsapp-baileys`, and stops the devbox credential proxies. It then waits until no rclone VFS cache entry is marked `"Dirty"` (`--dirty-timeout`, ten minutes by default), stops and disables `mount-nextcloud`, and checks the cache again. A file still marked dirty after the unmount never reached Nextcloud and exists only in the old host's cache: the script refuses, and that file has to be copied up by hand before going on. Then it snapshots the databases as the service user and writes the tarball. Add `--with-browser-profile` to carry the logged-in browser sessions.

   Both daemons must never run at once: they would read the same Talk rooms, mailbox and webhooks, and both would answer. The units are disabled as well as stopped so a reboot does not bring them back.

4. **Copy the tarball** to the new VM and unpack it where only root and uid 10001 can read it:

   ```sh
   install -d -m 0700 -o 10001 -g 10001 /srv/app/istota/import
   tar -xf export.tar -C /srv/app/istota/import
   chown -R 10001:10001 /srv/app/istota/import
   ```

5. **Copy `rclone.conf`** to `/srv/app/istota/rclone.conf` if you have not, and re-run `provision.sh` so the mount unit is in place. The new mount runs as uid 10001, the daemon's uid in the container, so the workspace is writable from inside it.
6. **Import**, with the stack stopped. `istota-stack import-bare-metal` refuses while any of the stack's containers is running, then runs the import in a one-shot container with the export read-only at `/import`, the secrets directory writable at `/secrets` and the config directory writable. Look at the plan first:

   ```sh
   istota-stack import-bare-metal /srv/app/istota/import --ingress <direct|proxied> --dry-run
   ```

   Then run the same command without `--dry-run`. If you manage the VM with the optional Ansible role, add `--emit-plan /data/config/import-plan.json` to get the rewritten config as an `istota apply` plan, in `/srv/app/istota/config`, for the role's variables to start from. The plan carries no credentials.

   Exit codes: 0 done, or already imported; 1 refused, nothing written; 2 partial. A partial leaves `/data/.bare-metal-import.in-progress` naming the export, and re-running the same command with the same export finishes it. The import refuses a target whose database already holds tasks, since it replaces the database and the master key.

7. **Fix each `CRON.md`** the report names, in the users' workspaces. `--rewrite-workspace` on the import does it for every user's bot directory (CRON.md, scripts, prompt files, playbooks), keeping a `.pre-migration` copy of each file it changes; `istota migrate workspace-paths` does the same afterwards. Lines naming an old path it has no mapping for are listed for you to fix by hand.
8. **Start the stack**: `systemctl enable --now istota-stack`, then `istota doctor` through the VM's `istota` wrapper.
9. **Point the name at the stack.**
   - *Behind a reverse proxy:* change the address and port it forwards to for this hostname to the stack's `LISTEN_ADDR:LISTEN_PORT`, and the scheme from `https` to `http` (unless the stack serves TLS from files), then reload it.
   - *Serving directly:* move the address to the new VM, or change the DNS record. In place, nothing moves, since the stack already answers on the old address.
10. **Lift the maintenance page** if you set one, log in, and send the bot a message.
11. **Delete `/srv/app/istota/import`.** It holds every credential and a copy of every database.

### In place, on the old host

The new shape can also be provisioned onto the bare-metal host itself, when it runs Debian 13. The state moves the same way. What changes is that both installs share one machine until the export, so rollback is a snapshot or full backup of the machine, taken before the window, rather than a stopped second host.

Before the day, with the old install still running:

1. **Check the disk.** The images take about 9 GB and their build cache several more, the unpacked export and the restored state directory take about twice the export's size, and the old install's directory stays until you are past rollback. Grow the disk first if that does not fit.
2. **Write `host.env` and `.env` by hand** in `/srv/app/istota`, and copy the old service user's `rclone.conf` to `/srv/app/istota/rclone.conf`. The old host's nginx keeps 80 and 443 until the window. In `proxied` mode, pick a `LISTEN_PORT` it does not hold. In `direct` mode the stack needs 80 and 443 themselves, so stop and disable the old nginx in the window, after the export and before the stack starts. Do not run `istota-stack setup` here: it writes a `config.toml`, and with a config on disk an update or a reboot starts a second daemon beside the live one. `.env` takes the keys setup would write: `COMPOSE_PROJECT_NAME=istota`, `DOMAIN`, `ISTOTA_SECRETS_DIR=./secrets`, `NGINX_PUBLISH=<LISTEN_ADDR>:<LISTEN_PORT>:80`, `NGINX_PUBLISH_TLS=127.0.0.1::443`, `ISTOTA_WEB_INSECURE_COOKIES=0`, and `COMPOSE_PROFILES` naming what the install runs (`browser`, `location`, `whatsapp-baileys`, `signaling`).
3. **Move any cron running `docker system prune -a` out of `/etc/cron.d`.** It removes every image no running container uses: all of the stack's until its first start, and afterwards the previous tag's, which `istota-stack rollback` needs. `istota-stack update` already keeps the current and previous tags' images and removes the rest.
4. **Run `provision.sh` and `istota-stack update <tag>`** (`update --unsigned <tag>` for a tag that is not a signed release, or `update --unsigned latest` for the tip of main). `provision.sh` finds the old install's `mount-nextcloud.service`, which has the same name and path as the stack's, and leaves it alone while it is enabled or running: no unit replaced, no mountpoint chowned, nothing stopped. Everything else is provisioned. The update builds the images and does not start the stack, since there is no `config.toml` yet. The build reads no config, so the image has no Claude Code yet; step 9 below rebuilds it.

In the window, after the cutover's steps 1 and 2:

5. **Stop what the export does not.** The role's browser container and each devbox container restart on their own (`unless-stopped`) and the new stack publishes the browser's ports, so run `docker update --restart=no <ns>-browser devbox-<user>` and `docker stop` them. Then `docker rm` the devbox containers and `docker network rm <ns>-devbox-net`: the stack's devbox network has the same fixed subnet (`[devbox] network_subnet`, `172.30.0.0/24` by default), and Docker refuses an overlapping one. The home volumes stay. Move `/etc/cron.d/<ns>-browser-watchdog` and `/etc/cron.d/<ns>-backup` out of `/etc/cron.d` with the update cron.
6. **Export straight into the import directory**, so the tarball never sits on the disk:

   ```sh
   install -d -m 0700 -o 10001 -g 10001 /srv/app/istota/import
   set -o pipefail
   /srv/app/istota/src/host/export-bare-metal.sh --namespace <ns> | tar -xf - -C /srv/app/istota/import
   chown -R 10001:10001 /srv/app/istota/import
   ```

7. **Run `provision.sh` again.** The export disabled the old mount unit, so this run replaces it with the stack's, chowns the mountpoint to uid 10001, makes its parent reachable, and mounts it.
8. **Import**, as step 6 of the cutover.
9. **Rebuild and start**: `istota-stack update <tag>` with the same tag. Now that `config.toml` names a Claude Code brain, the build includes it, and with a config in place the update starts the stack. `istota-stack check-image` exits 0 when the image has what the config needs. Then continue from the cutover's step 9: behind a reverse proxy only its target port and scheme change, and serving directly nothing moves.

Rollback is the snapshot. The old units, crons and directories stay on disk, disabled, until you are past the first real work on the new side.

### Optional state

- **Browser profile.** With `--with-browser-profile` the tarball holds `browser-profile/`. The import does not place it, because the daemon container does not mount the browser's volume. Copy it in with the stack stopped: `docker run --rm -v istota_browser_profile:/v -v /srv/app/istota/import/browser-profile:/src:ro debian:trixie-slim sh -c 'cp -a /src/. /v/'`, and give it the browser image's user. Without it, users sign in to their sites again.
- **Devbox homes.** The repositories live in `repos_dir`, not in the devbox home, so this is optional. Copy a home with `docker run --rm -v <volume>:/v … tar` on each side.
- **Baileys session.** The import copies it. Never run both WhatsApp sidecars at once, which is a replaced-connection loop; the old one is stopped by the export. Re-pairing on the new side is the alternative.

## Rollback

Until the new side has done real work, rolling back is: hold the name again if you can, stop the new stack, re-enable and start the old units and `mount-nextcloud`, re-enable the update cron, point the name back at the old host (the reverse proxy's target, the address or the DNS record), and lift the hold. The old host's state is as the export left it. In place, restoring the snapshot taken before the window does all of that at once.

After the new side has done real work, going back loses it: answered messages, written rows, files written into the workspace from the new side's state. Take the first successful scheduled run on the new side as the point after which rollback means losing data. Keep the old host stopped, not deleted, until you are past it.

## Remove the old install

Do this only when you are past the point of rolling back. It deletes the old install's state, so nothing of it is left to go back to.

1. On the host that ran the old install, if the stack now runs there, list what would go:

   ```bash
   istota-stack retire-bare-metal --namespace <ns> --dry-run
   ```

2. Run it without `--dry-run`. It removes the old units, crons, scripts and system settings, `/etc/<ns>`, `/var/lib/<ns>`, the service user and its home under `/srv/app/<ns>`, the containers, volumes and networks of its compose projects `<ns>` and `<ns>-devbox`, its browser image, its nginx site and its firewall rule.

It refuses while the stack is not running or an old unit is still enabled. When Docker objects named like the install carry no project label, it names them for you to remove by hand. What the stack took over under the same names, such as `mount-nextcloud.service`, stays.

If the old install was on another host, retire that host as a whole.

## Check that it worked

- `istota doctor` ends with no `FAIL`.
- You can sign in, and the bot answers a message in web chat and in Talk.
- The next scheduled run of a job you know completes. `!cron` lists the jobs.
- The import's report has no `CRON.md` line left to fix.

## Related

- [What the bare-metal import moves](../../reference/bare-metal-import.md)
- [How to manage the stack](../operate/manage-the-stack.md)
- [How to manage a VM with Ansible](../operate/manage-a-vm-with-ansible.md)
