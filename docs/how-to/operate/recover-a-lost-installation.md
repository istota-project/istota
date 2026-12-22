---
sidebar_label: Recover a lost installation
---

# How to recover a lost installation

This guide shows you how to rebuild Istota after the machine it ran on is gone. If the machine is still there and only a database is damaged, [put back one snapshot](back-up-the-stack.md#if-a-snapshot-is-suspect) instead.

## Before you start

Find out what you still have, and follow one section:

| What you have | Go to |
|---|---|
| A Mac install's workspace folder with its `Backups/`, and the master key in the Keychain or a copy of it | [On a Mac](#on-a-mac) |
| A server install whose workspace is in Nextcloud, with `Backups/` in the bot's files, and the master key | [On a server, from the Nextcloud workspace](#on-a-server-from-the-nextcloud-workspace) |
| Your own archive of a server's `/srv/app/istota` | [On a server, from your own archive](#on-a-server-from-your-own-archive) |
| Database snapshots and the master key, but no archive and no copies of the settings | [On a server, by hand](#on-a-server-by-hand) |
| Only a configuration backup from the web UI (`.kdbx` or `.toml`), or no master key | [With the configuration backup alone](#with-the-configuration-backup-alone) |

A `.kdbx` configuration backup helps in every case, because it has the credentials. [What each backup gets back](../../reference/backups.md#what-each-backup-gets-back) says what to expect.

Three rules:

- **The old install must not run at the same time.** If its machine might start again, keep it off the network. Both would answer the same messages.
- **Work on copies.** Keep the backups unchanged, so that you can start again on another clean machine if an attempt fails.
- **Use the release the old install ran**, or a newer one. An older release refuses a newer database. If you do not know the release, use the newest.

A Mac restore and the configuration-only restore were rehearsed end to end on a disposable VM in November 2026, before `--no-start` existed. The Mac restore with `--no-start`, and every way back on a server, have not been rehearsed yet. Read each command's output before you go on.

## On a Mac

1. If this is a new Mac, put the workspace folder back first, at `~/Istota`, from Time Machine or your own backup. Check that it has a file named `.istota-workspace` and that `Backups/config/` and `Backups/db/snapshots/` hold dated folders.
2. Open Keychain Access and look for the item `istota.local` with the account `secret-key-istota`. If it is not there, add a password item with that name and account, and your copy of the master key as the password.
3. If `istota-stack` is not on this Mac, install Lima and the commands, with a VM that is not set up, and stop that VM:

   ```bash
   brew install lima
   curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh \
       | bash -s -- --local --no-setup --tag vX.Y.Z
   istota-stack stop
   ```

4. Restore. This deletes the VM on this Mac and makes a new one from the folder and the key. The stack stays stopped and off the network:

   ```bash
   istota-stack restore --no-start
   ```

   Add `--date 2026-10-01` for the backup of one day, and `--workspace DIR` for a folder in another place. If it refuses, it has changed nothing; [the Mac guide](back-up-and-restore-a-mac-install.md#if-the-restore-refuses) says what to do about each reason.

5. Continue with [Put the credentials back](#put-the-credentials-back).

The shared sections below show `sudo` before each command, for a server. Leave it out on the Mac. A command that names a path under `/srv/app/istota` runs in the VM, inside `istota-stack shell`, and does need it.

## On a server, from the Nextcloud workspace

Start with a clean Debian 13 machine. Do not go through setup on it: setup makes a new master key, and the restore then refuses.

1. Install the release, and leave setup:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh -o install.sh
   sudo bash install.sh --server --tag vX.Y.Z
   ```

   When it prints a setup address, do not open it. Stop the setup:

   ```bash
   sudo istota-stack setup-cancel
   ```

   For a fork, add `--signing-key` with its release key. If the old install followed `main`, install the newest release, then run `sudo istota-stack update --unsigned latest`.

2. Install the Nextcloud mount's program:

   ```bash
   sudo istota-stack host-env STORAGE=nextcloud RCLONE_REMOTE=nextcloud
   sudo /srv/app/istota/src/host/provision.sh
   ```

3. Take the bot's Nextcloud app password from the `.kdbx`, or make a new one in the bot's Nextcloud account. Encode it for the mount:

   ```bash
   read -rsp 'App password: ' p && printf '%s' "$p" | rclone obscure -
   ```

4. Write `/srv/app/istota/rclone.conf` with `sudo -e`, with your address, the bot's user name and the encoded password:

   ```ini
   [nextcloud]
   type = webdav
   url = https://cloud.example.com/remote.php/dav/files/istota/
   vendor = nextcloud
   user = istota
   pass = <the encoded password>
   ```

   If the workspace was in a folder of the bot's files, name that section `[nextcloud-root]` instead, and add this one:

   ```ini
   [nextcloud]
   type = alias
   remote = nextcloud-root:<the folder>
   ```

5. Mount it, and check that the old backups are there:

   ```bash
   sudo /srv/app/istota/src/host/provision.sh
   sudo ls /srv/mount/nextcloud/content/Backups/config /srv/mount/nextcloud/content/Backups/db/snapshots
   ```

   If the folders are missing, stop. The mount is not the old workspace.

6. Put the master key in a file only root can read, and restore:

   ```bash
   sudo -i
   umask 077
   cat > key-file            # paste the key, press Enter, then Ctrl-D
   istota-stack restore --hold < key-file
   ```

   Add `--date 2026-10-01` for the backup of one day. `--hold` keeps the restored stack off the network until you lift it.

7. Read the result before you go on:

   - **`framework: restored` and no other failure.** Everything is back.
   - **It says that nothing was restored.** Correct the reason it gives and run it again.
   - **There is no config copy.** Continue with [On a server, by hand](#on-a-server-by-hand), from its step 2.
   - **`framework` has any other result.** The settings are in place, but no database is. Do not start the stack, which would begin an empty install. Correct the reason and run the restore again.
   - **`framework: restored`, but a module failed**, such as `money:alice: error`. Running `istota-stack restore` again is refused, because the main database is back. Restore that one module while the stack is still stopped:

     ```bash
     istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
         python -m istota.maintenance.db_restore --user alice --module money
     ```

     Add `--date` for an older snapshot if the newest one is damaged.

8. Delete `key-file`, and continue with [Put the credentials back](#put-the-credentials-back).

## On a server, from your own archive

This is the way back for an install that kept its files on the server. `istota-stack restore` does not work there, since it reads backups only from a workspace that is a mount.

1. Do step 1 of [On a server, from the Nextcloud workspace](#on-a-server-from-the-nextcloud-workspace), with the release the archive was made on. Do not use another release here.
2. Keep the containers off the network, and unpack the archive over the empty install:

   ```bash
   sudo istota-stack hold on
   sudo tar -xzpf istota.tar.gz --numeric-owner -C /srv/app/istota
   ```

   If your archive holds only the contents of `data/`, unpack it into `/srv/app/istota/data`. Then follow [On a server, by hand](#on-a-server-by-hand) from step 3, and skip the master key and the databases, which are in the archive.

3. Set the machine up from the restored files:

   ```bash
   sudo /srv/app/istota/src/host/provision.sh
   ```

4. If the install ran skill plugins, install them again before the first start. The archive has their wheels but not the installed plugins, and a daemon that starts without a plugin deletes that plugin's scheduled jobs and their network approvals:

   ```bash
   sudo istota-stack plugins sync
   ```

   It prints `changed` and exits 2 when it installed them.

The archive has the credentials, so go to [Start it and check it](#start-it-and-check-it). What was recorded after the archive was made is lost.

## On a server, by hand

Use this when `istota-stack restore` has no copy of the settings to work from.

1. Do step 1 of [On a server, from the Nextcloud workspace](#on-a-server-from-the-nextcloud-workspace), and steps 2 to 5 if the workspace was in Nextcloud.
2. Keep the containers off the network, and make sure that nothing runs:

   ```bash
   sudo istota-stack hold on
   sudo istota-stack compose ps
   ```

3. Find a `config.toml`: your own copy, a copy from `Backups/config/<date>/` that you [open by hand](../../reference/backups.md#encryption), or the one in the configuration backup. In a configuration backup, each credential written in the file itself is `"<unchanged>"`. Replace each with its value from the `.kdbx`'s `Inline credentials` group.
4. Put it, the master key and the admin list in place:

   ```bash
   sudo install -m 0600 -o 10001 -g 10001 config.toml /srv/app/istota/config/config.toml
   sudo install -m 0600 -o 10001 -g 10001 key-file /srv/app/istota/data/.secret_key
   echo '{"admins": "alice\n"}' | sudo istota-stack put-files
   ```

5. Set the machine's own settings as they were. For a server at its own address with a Let's Encrypt certificate:

   ```bash
   sudo istota-stack host-env INGRESS=direct DOMAIN=istota.example.com TLS_CERT_SOURCE=acme
   ```

   and these lines in `/srv/app/istota/.env`, with the optional services you used:

   ```bash
   COMPOSE_PROFILES=browser
   DOMAIN=istota.example.com
   NGINX_PUBLISH=80:80
   NGINX_PUBLISH_TLS=443:443
   ISTOTA_WEB_INSECURE_COOKIES=0
   ```

   Keep the lines that begin with `ISTOTA_TAG`. [`host.env` and `.env`](../../reference/environment-variables.md#hostenv-and-env) has the keys for a proxy or a certificate of your own. If you have the old `stack.env` and `host.env` from `Backups/config/`, copy the values from them.

6. If the snapshots are not in the workspace's `Backups/db/snapshots/`, copy them there. On local storage that is `/srv/app/istota/data/workspace/Backups/db/snapshots/`, owned by uid 10001.
7. Check that the restore finds the snapshots. This lists their dates:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       python -m istota.maintenance.db_restore --list
   ```

   If it says `no snapshots found`, they are not where the settings say. Correct that first.

   Then restore the databases. Run this twice: the first run brings back the list of users, and the second the module databases of every user on it:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       python -m istota.maintenance.db_restore --all
   ```

   Read the output, not the exit status. Both runs must print `framework: restored` with a date. `framework: no_snapshot` means that nothing was restored, although the command exits 0. `refused_empty` beside a module is a module that user never used; the command then exits 1, and that is not a problem. For any other failure, stop and read the message.

8. Set the machine up:

   ```bash
   sudo /srv/app/istota/src/host/provision.sh
   ```

9. Make a new key for the web sessions, without which the web UI does not start. Add this line to the credentials in the next section, with the output of `openssl rand -hex 32`:

   ```json
   "istota_web_session_secret_key": "<the output>"
   ```

Files that were only on the lost server's disk do not come back.

## Put the credentials back

No database backup has the installation's own credentials: the model key, and the mail and Nextcloud passwords. Do this while the stack is stopped.

1. Open the `.kdbx` in KeePassXC on a machine you trust. Under `Deployment credentials`, each entry is titled with its file name. Without a `.kdbx`, get each credential again from where it came.
2. Build a private file, store it and delete it:

   ```json
   {"secrets": {
     "istota_provider_anthropic_api_key": "sk-...",
     "istota_nextcloud_app_password": "..."
   }}
   ```

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   ```

   It exits 2 when it stored something. The Nextcloud app password has to be the one the mount uses.

3. If the install sent private push alerts, put the signing key back, from the entry under `Push signing key`:

   ```bash
   sudo istota-stack push-key import < signing.pem
   rm signing.pem
   ```

   Without it, every phone has to enroll again.

4. If the install ran skill plugins, put their wheels back before the first start. A daemon that starts without a plugin deletes that plugin's scheduled jobs and their network approvals:

   ```bash
   sudo install -m 0644 -o root -g root *.whl /srv/app/istota/plugins/src/
   sudo istota-stack plugins sync
   ```

## Start it and check it

A restored bot polls mail, runs jobs and sends messages as soon as it can reach the network. Leaving credentials out does not prevent that, since the restored database holds working ones. The hold does. Check the install before you lift it.

1. On a server, point the hostname's DNS at the new machine if its address changed. With a Let's Encrypt certificate, the web UI answers only when the name points here and the certificate has been issued. A new hostname also needs new OAuth callback and webhook addresses at the services that use them.

   No backup holds `/srv/app/istota/certs/`, so a certificate from outside goes back by hand. If you use one of your own, put `fullchain.pem` and `privkey.pem` there again.

   Behind a reverse proxy, the restored settings name the old machine's private address. If this machine has another one, set it with `sudo istota-stack host-env LISTEN_ADDR=10.0.0.5`, and change the same address in the `NGINX_PUBLISH` or `NGINX_PUBLISH_TLS` line of `/srv/app/istota/.env`. Then run `sudo /srv/app/istota/src/host/provision.sh`, forward the proxy to the new address, and copy the new `certs/fullchain.pem` to it if it checks a self-signed certificate ([Behind a reverse proxy](set-up-ingress-and-tls.md#behind-a-reverse-proxy)).

2. Start the stack. It is still held:

   - On a Mac, or on a server after `istota-stack restore`: `istota-stack up`.
   - On a server restored from an archive or by hand, build the release again, so that it has what the restored settings need. This starts the stack too:

     ```bash
     sudo istota-stack update vX.Y.Z
     ```

     Use the release in `ISTOTA_TAG`. Add `--unsigned` if it is a `main-…` name.

3. Prove that the hold works. The first command says `held`, and the second must time out:

   ```bash
   sudo istota-stack hold
   sudo istota-stack exec python -c 'import socket; socket.create_connection(("1.1.1.1", 443), timeout=5)'
   ```

   If it connects instead, stop the stack with `istota-stack down`, and do not go on.

   On a server, programs outside the containers, such as the Nextcloud mount, are not held. If that matters, block the machine's outgoing traffic at its provider too.

4. Sign in as an admin with a password, and open a few rooms and modules. If you have no password, `sudo istota auth reset <user> --print-link` prints a link to set one where email sign-in is on.

   Signing in with Nextcloud or with a mailed code cannot work while the hold is on, since both need the network. If the install has only Nextcloud sign-in, do steps 5 to 8 from the command line, and sign in after you lift the hold. Do not lift it just to sign in.
5. Check that the master key belongs to the databases. A key and a database can both look right and not match. From a terminal, export the stored credentials of a user who has some, then delete the file:

   ```bash
   sudo istota secret export --user alice --out /data/check.kdbx
   sudo rm /srv/app/istota/data/check.kdbx
   ```

   An error about decryption means that the key is wrong. On a Mac, run both inside `istota-stack shell`.

6. Run `sudo istota doctor`. It warns `runtime.egress_hold`, and every check that reaches the network fails. Look at the others: storage paths, the mount, the hostname.
7. Look at the scheduled jobs, the pending tasks (`sudo istota list -s pending`) and the mail waiting to go out. The backup may be from before something the bot has already done, and it will do that again. Turn off what must not run.
8. Write down which dates you restored. The settings, the databases and the credentials are separate copies, and may not be from the same day.

Then let it out:

```bash
sudo istota-stack hold off
sudo systemctl enable --now istota-stack   # on a server
```

On a Mac, run `istota-stack hold off`, then `istota-stack create`, which makes Istota start with the VM again and builds what is missing.

## With the configuration backup alone

This makes a new installation with the old settings. No users, rooms, history or stored credentials come back.

1. Install Istota as usual, [on a server](../install/install-on-a-server.md) or [on a Mac](../install/install-the-mac-app.md), and sign in as its admin. Where setup asks for a credential, copy it from the `.kdbx`, opened in KeePassXC on a machine you trust.
2. In Admin > Configuration, choose Restore configuration and give it the backup file.
3. Review the settings, and select the credentials to restore. None is selected for you.
4. Change by hand what the page lists but does not apply, such as the Nextcloud app password and the hostname: with `istota-stack setup --force`, or a credential with `istota-stack put-files`.
5. If private push was on, select the push signing key too, before anyone enrolls a phone. If the page shows it as host only, store it as in [Put the credentials back](#put-the-credentials-back).

## Check that it worked

After the hold is off, `istota doctor` ends with no `FAIL` line. Send the bot a message, and look for your old conversations. Then open Admin > Users, and check that everyone is there.

Users may have to do some things again: pair WhatsApp, sign in to sites in the bot's browser, and reconnect Nextcloud in the web UI. Then [set up the backups](back-up-the-stack.md) of the new machine.

## Related

- [Backups](../../reference/backups.md)
- [What `hold` blocks](../../reference/cli.md#what-hold-blocks)
- [Backing up and restoring the configuration](../../configuration/web-editor.md#backing-up-and-restoring-the-configuration)
