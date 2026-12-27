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

Four rules:

- **The old install must not run at the same time.** If its machine might start again, keep it off the network. Both would answer the same messages.
- **Work on copies.** Keep the backups unchanged, so that you can start again on another clean machine if an attempt fails.
- **A restore brings back what the backup holds.** If the old install was broken into, its backups may hold what the intruder changed: admins, scheduled jobs, stored credentials. Take a day from before that, and change the credentials.
- **Use the release the old install ran**, or a newer one. An older release refuses a newer database. If you do not know the release, use the newest.

Read each command's output before you go on.

## On a Mac

1. If this is a new Mac, put the workspace folder back first, at `~/Istota`, from Time Machine or your own backup. Check that it has a file named `.istota-workspace` and that `Backups/config/` and `Backups/db/snapshots/` hold dated folders.
2. Open Keychain Access and look for the item `istota.local` with the account `secret-key-istota`. If the file `.istota-workspace` has lines in it, each line gives a time and the account whose key opens the backups written from then on, and you need the item of the backup you restore. If the item is not there, add it in Terminal, with that account. The command asks for the password twice; paste your copy of the master key both times:

   ```bash
   security add-generic-password -s istota.local -a secret-key-istota -w
   ```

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

   The encoded password can be decoded, so let only root read the file: `sudo chmod 600 /srv/app/istota/rclone.conf`.

5. Mount it, and check that the old backups are there:

   ```bash
   sudo /srv/app/istota/src/host/provision.sh
   sudo ls /srv/mount/nextcloud/content/Backups/config /srv/mount/nextcloud/content/Backups/db/snapshots
   ```

   If both folders are missing, stop. The mount is not the old workspace. If only `config` is missing, continue with [On a server, by hand](#on-a-server-by-hand), from its step 2.

   The mount can take ten minutes to show a change made in Nextcloud. If you correct something there, run `sudo systemctl restart mount-nextcloud` before you look again.

6. If the server was behind a reverse proxy, set this machine's private address and the proxy's own. A restore does not take them from a backup:

   ```bash
   sudo istota-stack host-env INGRESS=proxied LISTEN_ADDR=10.0.0.5 UPSTREAM_PROXY=10.0.0.9
   ```

7. Put the master key in a file only root can read, and restore:

   ```bash
   sudo -i
   umask 077
   cat > key-file            # paste the key, press Enter, then Ctrl-D
   istota-stack restore --hold < key-file
   ```

   Add `--date 2026-10-01` for the backup of one day. `--hold` keeps the restored stack off the network until you lift it.

8. Read the result before you go on:

   - **`framework: restored` and no other failure.** The settings and every database are back. Check the next points too.
   - **`admins:` and a list.** These accounts are admins of the restored install. If one should not be, do not start the stack. Restore an earlier day on a clean machine.
   - **`not restored` and a list.** These settings of the old machine differ from this one's, and [a restore does not take them](../../reference/backups.md#the-settings-a-restore-takes). Check each value and set the ones you want: `istota-stack host-env 'KEY=VALUE'` for one of `host.env`, and a line in `/srv/app/istota/.env` for one of `.env`. Then run `/srv/app/istota/src/host/provision.sh`. If `INGRESS=proxied` is in the list, set the way in as in step 5 of [On a server, by hand](#on-a-server-by-hand).
   - **`no stack.env or host.env copy in the backups`.** This can happen with backups from an older release. The databases are back, but the hostname, the way in and the certificate settings are not. Set them as in step 5 of [On a server, by hand](#on-a-server-by-hand), and run `sudo /srv/app/istota/src/host/provision.sh`, before you start the stack.
   - **`framework: skipped` with a date.** That day's snapshot of the main database is damaged, and the restore used an older one. The `framework: restored` line has its date. The modules may be from a newer day. To bring one to the same day, use the command for one module below, with `--date`.
   - **`REFUSE` and a reason.** Nothing was restored. Correct the reason and run it again. `does not decrypt` means a wrong key or a damaged file. If it names a snapshot for the `--date` you gave, try another day. `dated in the future` and `not encrypted` mean a copy that this install may not have written: find out where it came from, and name another day with `--date`, or accept it with `--force`.
   - **`REFUSE: no config copy`.** Continue with [On a server, by hand](#on-a-server-by-hand), from its step 2.
   - **`framework` has any other result.** The settings are in place, but no database is. Do not start the stack, which would begin an empty install. Correct the reason and run the restore again.
   - **`framework: restored`, but a module failed**, such as `money:alice: error`. Running `istota-stack restore` again is refused, because the main database is back. Restore that one module while the stack is still stopped:

     ```bash
     istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
         python -m istota.maintenance.db_restore --user alice --module money
     ```

     It takes the newest snapshot that opens. Add `--date` for the one of a given day.

9. Delete `key-file`, and continue with [Put the credentials back](#put-the-credentials-back).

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

   For a server behind a reverse proxy, with this machine's private address, the port the proxy forwards to and the proxy's own address:

   ```bash
   sudo istota-stack host-env INGRESS=proxied DOMAIN=istota.example.com TLS_CERT_SOURCE=self-signed \
       LISTEN_ADDR=10.0.0.5 LISTEN_PORT=8443 UPSTREAM_PROXY=10.0.0.9
   ```

   and in `.env` the same lines as above, with these two in place of the `NGINX_` ones:

   ```bash
   NGINX_PUBLISH=127.0.0.1::80
   NGINX_PUBLISH_TLS=10.0.0.5:8443:443
   ```

   Keep the lines that begin with `ISTOTA_TAG`. [`host.env` and `.env`](../../reference/environment-variables.md#hostenv-and-env) explains the keys, and has the ones for a certificate of your own. If you have the old `stack.env` and `host.env` from `Backups/config/`, copy the values from them.

6. If the snapshots are not in the workspace's `Backups/db/snapshots/`, copy them there. On local storage that is `/srv/app/istota/data/workspace/Backups/db/snapshots/`, owned by uid 10001.
7. Check that the restore finds the snapshots. This lists their dates:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       python -m istota.maintenance.db_restore --list
   ```

   If it says `no snapshots found`, they are not where the settings say. Correct that first.

   Then restore the databases. This restores the main database first, and then the module databases of every user in it:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       python -m istota.maintenance.db_restore --all
   ```

   It must print `framework: restored` with a date, and exit 0. If it exits 1, stop and read the message. `no_snapshot` beside a module does not fail it, and means that there is no snapshot in the folders: the user never used that module, or the file was not copied. If the user had data there, find `<user>/<module>.db.gz.age` (or `.db.gz`, or `.db`) in your backup's dated folders, copy it and run the restore again, before you start the stack.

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

1. Open the `.kdbx` in KeePassXC on a machine you trust. Under `Deployment credentials`, each entry's title ends with the credential's file name in brackets, and its password is the credential. Without a `.kdbx`, get each credential again from where it came.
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

3. If the install sent private push alerts, put the signing key back. In the `.kdbx` it is the password of the entry under `Push signing key`. Save all of its lines as `signing.pem`:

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

   On a Mac, copy the wheels into the VM first, and install them in its shell:

   ```bash
   limactl copy *.whl istota:/tmp/
   istota-stack shell
   sudo install -m 0644 -o root -g root /tmp/*.whl /srv/app/istota/plugins/src/
   sudo istota-stack plugins sync
   exit
   ```

## Start it and check it

A restored bot polls mail, runs jobs and sends messages as soon as it can reach the network. Leaving credentials out does not prevent that, since the restored database holds working ones. The hold does. Check the install before you lift it.

1. On a server, point the hostname's DNS at the new machine if its address changed. With a Let's Encrypt certificate, the web UI answers only when the name points here and the certificate has been issued. A new hostname also needs new OAuth callback and webhook addresses at the services that use them.

   No backup holds `/srv/app/istota/certs/`, so a certificate from outside goes back by hand. If you use one of your own, put `fullchain.pem` and `privkey.pem` there again.

   A local install that had a [public address](reach-a-local-install-from-outside.md) through Cloudflare needs the tunnel's token again: run `istota-stack public-address set <name> --tunnel` once the stack is up.

   Behind a reverse proxy, the settings need this machine's private address. If `sudo istota-stack host-env LISTEN_ADDR` prints another one, set it with `sudo istota-stack host-env LISTEN_ADDR=10.0.0.5`, and change the same address in the `NGINX_PUBLISH` or `NGINX_PUBLISH_TLS` line of `/srv/app/istota/.env`. Then run `sudo /srv/app/istota/src/host/provision.sh`, forward the proxy to the new address, and copy the new `certs/fullchain.pem` to it if it checks a self-signed certificate ([Behind a reverse proxy](set-up-ingress-and-tls.md#behind-a-reverse-proxy)).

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

4. Sign in as an admin with a password, and open a few rooms and modules. If you have no password, `sudo istota auth reset <user> --print-link` prints a link to set one where email sign-in is on. If it says that the user has no email identity, use `sudo istota auth add <user> --email <address> --print-link`.

   Signing in with Nextcloud or with a mailed code cannot work while the hold is on, since both need the network. If the install has only Nextcloud sign-in, do steps 5 to 8 from the command line, and sign in after you lift the hold. Do not lift it just to sign in.
5. Check that the master key belongs to the databases. A key and a database can both look right and not match. From a terminal, export the credentials of a user who has some under Settings > Credentials, then delete the file:

   ```bash
   sudo istota secret export --user alice --out /data/check.kdbx
   sudo rm /srv/app/istota/data/check.kdbx
   ```

   `Exported` and a number means that the key is right. `a stored credential cannot be decrypted` means that it is wrong. If it says that the user has no credentials to export, try another user. On a Mac, run both inside `istota-stack shell`.

6. Run `sudo istota doctor`. It warns `runtime.egress_hold`, and the checks that reach the network warn or fail. Look at the others: storage paths, the mount, the hostname.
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

1. Install Istota as usual, [on a server](../install/install-on-a-server.md) or [on a Mac](../install/install-the-mac-app.md), and sign in as its admin. In setup, give the hostname, the storage and the Nextcloud account that the old install had. They are in the backup's `config.toml`, which is the attachment of the `Configuration` entry in a `.kdbx`. Where setup asks for a credential, copy it from the `.kdbx`, opened in KeePassXC on a machine you trust.
2. In Admin > Configuration, choose Restore configuration and give it the backup file.
3. Review the settings, and select the credentials to restore. None is selected for you.

   If the page says that a setting `is not edited here`, such as `site.hostname`, `workspace_path` or `nextcloud.url`, this install differs from the old one there, and nothing can be restored yet. Run `sudo istota-stack setup --force` with the old values, then `sudo /srv/app/istota/src/host/provision.sh` and `sudo systemctl restart istota-stack`, and choose the backup file again. On a Mac, what can differ is the port in `site.hostname`: `istota-stack set-port N` moves the new install to the old port.
4. Store by hand each credential that the page shows as host only, with `istota-stack put-files`. The Nextcloud app password is one, but `setup` has already stored it if you gave it there.
5. If private push was on, select the push signing key too, before anyone enrolls a phone. If the page shows it as host only, store it as in [Put the credentials back](#put-the-credentials-back).

## Check that it worked

After the hold is off, `istota doctor` ends with no `FAIL` line. Send the bot a message, and look for your old conversations. Then open Admin > Users, and check that everyone is there.

Users may have to do some things again: pair WhatsApp, sign in to sites in the bot's browser, and reconnect Nextcloud in the web UI. Then [set up the backups](back-up-the-stack.md) of the new machine.

## Related

- [Backups](../../reference/backups.md)
- [What `hold` blocks](../../reference/cli/istota-stack.md#what-hold-blocks)
- [How to back up and restore the configuration](back-up-and-restore-the-configuration.md)
