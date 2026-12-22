---
sidebar_label: Back up the stack
---

# How to back up the stack

This guide shows you how to make sure that you can rebuild a server install after losing the machine. For a Mac, follow [how to back up and restore a Mac install](back-up-and-restore-a-mac-install.md).

Istota backs up its own databases every day, and its settings too when the workspace is in Nextcloud. It does not copy the master key or the credentials anywhere, and on local storage the backups are on the same disk as everything else. Those parts are yours.

Keep each copy somewhere that survives losing the machine. A password kept only in Istota's own credentials is not there when you need it.

## Copy the master key

The encrypted backups and the stored credentials open with this key only. Print it, and store it in a password manager:

```bash
sudo cat /srv/app/istota/data/.secret_key
```

Keep it apart from the database backups. Whoever has both can read every credential.

## If the workspace is in Nextcloud

1. Check that the daily backups arrive. In the bot's Nextcloud files, or on the server in `/srv/mount/nextcloud/content/Backups/`, look for a recent date under `db/snapshots/` and under `config/`.
2. Check that a date under `config/` also has `stack.env` and `host.env`, with the hostname and the way in. A first setup does not write them. If there are none, deploy the release you run again, which does:

   ```bash
   sudo grep ISTOTA_TAG= /srv/app/istota/.env
   sudo istota-stack update vX.Y.Z
   ```

   Add `--unsigned` if it is a `main-…` name.

3. Make sure that your backup of the Nextcloud covers the bot's files. The snapshots and everyone's files are there.

## If the files are on the server

1. Stop the stack, archive the state, the settings and the credentials, and start it again:

   ```bash
   sudo istota-stack down
   sudo tar -czf /root/istota.tar.gz --numeric-owner -C /srv/app/istota \
       data config secrets .env host.env plugins/src
   sudo istota-stack up
   ```

2. Move the archive to another machine, and delete it from this one.

The archive holds the master key beside the databases and every credential, so keep it at least as private as the server. Do this on a schedule that matches how much you can afford to lose. Backing up the whole disk of the machine works too.

To have the daily snapshots on another disk, set `[scheduler] db_backup_dir` to a directory on a disk that is mounted into the stack.

## Save the credentials and settings

In the web UI, an admin [makes a configuration backup](back-up-and-restore-the-configuration.md) with Include installation secrets turned on. This makes one encrypted `.kdbx` file with the settings, the installation's credentials and the push signing key. The file's password is shown once.

Store the file, its password and its key file, if you asked for one. Make a new backup after you change a credential.

It leaves out [some things you also need](../../reference/backups.md#the-configuration-backup), the master key first of all.

## Write down the rest

- The release you run: `sudo grep ISTOTA_TAG= /srv/app/istota/.env`.
- The hostname and who runs its DNS, and how to get into each outside account: the model provider, mail and Nextcloud.
- The release key, if you do not use the project's: `sudo istota-stack release-key`.
- The wheels in `/srv/app/istota/plugins/src/`, if you run skill plugins.
- Any setting you gave the machine yourself, such as a static site's files or a certificate.
- A way back into an admin account without mail. `sudo istota auth reset <user> --print-link` prints a password link on a machine where email sign-in is on and the admin has an email identity. `sudo istota auth add <user> --email <address> --print-link` makes one.

## Take a backup now

Before an update or a risky change:

```bash
sudo istota-stack exec python -m istota.maintenance.db_backup
```

Go on only if the last line, such as `done: 9 snapshotted, 0 suspect, 0 error, 0 vanished`, says 0 for `suspect` and `error`.

## If a snapshot is suspect

An alert about a suspect snapshot means that a database lost its data, or was replaced by a new one. The last good snapshot is kept. Decide which database to keep:

- **The old one.** Stop the stack and put the last good snapshot back. What was recorded since that snapshot is lost:

  ```bash
  sudo istota-stack down
  sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
      python -m istota.maintenance.db_restore --framework
  sudo istota-stack up
  ```

  For one user's module, replace `--framework` with `--user <user> --module <module>`.

- **The new one.** Accept it, which also takes a backup:

  ```bash
  sudo istota-stack exec python -m istota.maintenance.db_backup --accept-new-framework
  ```

## Check that it worked

`sudo istota doctor --only backups` shows no failure. Its `backups.off_volume` check warns while the snapshots are on the same disk as the databases.

To prove that the key and the backups belong together, [open one backup by hand](../../reference/backups.md#encryption) on another machine, with your copy of the key. Delete what you opened afterwards.

## Related

- [How to recover a lost installation](recover-a-lost-installation.md)
- [Backups](../../reference/backups.md)
