---
sidebar_label: Back up and restore a Mac install
---

# How to back up and restore a Mac install

This guide shows you how to make sure a Mac install can be rebuilt, and how to rebuild it after the VM is lost or broken. It applies to the Mac app and to the command-line install.

## Check that your backups are complete

Istota writes backups into the workspace folder on its own schedule, daily by default. A restore needs both of these:

1. **The backups.** Look in `~/Istota/Backups/`: `db/snapshots/` holds a recent dated folder, and `config/` holds dated copies of the settings.
2. **The master key.** Open Keychain Access and find the item `istota.local`, with the account `secret-key-istota`. The backups are encrypted, and nothing opens them without this key. If you made another VM later, there is an item for each key, such as `secret-key-istota:2`. Keep them all: [each opens the backups of its own VM](../../reference/backups.md#which-key-opens-a-backup-on-a-mac).

Then keep a copy of both somewhere other than this Mac:

- Include `~/Istota` in Time Machine or another backup.
- Store the master key in a password manager. The login Keychain is a file on this Mac, and iCloud does not sync it.

The backups do not hold the credentials the stack keeps as files: the model key and the mail and Nextcloud passwords. Keep those in a password manager, or let an admin make an encrypted configuration backup in the web UI, which includes them ([how to back up the configuration](back-up-and-restore-the-configuration.md)).

## Restore

A restore deletes the existing VM and makes a new one from the folder and the Keychain. Everything in the databases that is newer than the backup you restore is lost. Files in the folder are not touched.

If the old VM still works and you want its newest state, take a backup first:

```bash
istota-stack exec python -m istota.maintenance.db_backup
```

Read its last line, which looks like `done: 9 snapshotted, 0 suspect, 0 error, 0 vanished`. Go on only if `suspect` and `error` are both 0. A dated folder under `Backups/db/snapshots/` does not prove that the backup is good.

1. Restore the newest backup, or a given day's:

   ```bash
   istota-stack restore
   istota-stack restore --date 2026-10-01
   ```

   In the app, choose Restore… in Settings, under Maintenance.

   The command checks the backups, the key and the free disk space (25 GiB) before it deletes anything, and asks you to type the VM's name. It prints the date of the settings it takes and the admins in them, and then starts the stack. To read that first, restore with [`--no-start`](#look-at-a-restored-install-before-it-runs).

2. Write the stack's own credentials again. Put them in a file, one entry per credential, with the names from [Credential files](../../reference/stack.md#credential-files):

   ```json
   {"secrets": {"istota_provider_anthropic_api_key": "sk-..."}}
   ```

   ```bash
   istota-stack put-files < credentials.json
   rm credentials.json
   istota-stack down && istota-stack up
   ```

   In the app, enter them in the web UI's settings. Credentials that you stored through the web UI or `istota secret` came back with the database.

3. If the install had a [public address](reach-a-local-install-from-outside.md) through Cloudflare, give it the tunnel's token again. The address itself came back.

   ```bash
   istota-stack public-address set istota.example.com --tunnel
   ```

4. Read the lines under `not restored` in the output. They are settings of the old VM that a restore does not take from a backup. The usual one is `HOST_LOOPBACK_ALLOW`, the ports of this Mac that the containers could reach. For each port that you still want open:

   ```bash
   istota-stack allow-host-port 11434
   ```

   [The settings a restore takes](../../reference/backups.md#the-settings-a-restore-takes) says how to set the others.

5. If you want another port, change it now with `istota-stack set-port`. `restore` itself keeps the port of the backed-up install and refuses another.

## Look at a restored install before it runs

A restored bot answers messages and runs jobs as soon as it starts. If another copy may still be running, or you want to look first:

1. Run `istota-stack restore --no-start`. The stack stays stopped, and its containers are held off the network.
2. Start it, still held, with `istota-stack up`, and check it.
3. Let it out with `istota-stack hold off`, then run `istota-stack create` so that it starts with the VM again.

[Start it and check it](recover-a-lost-installation.md#start-it-and-check-it) says what to check.

## If the restore refuses

- **The Keychain has no key.** Create the item again from your copy: in Keychain Access, add a password item named `istota.local`, with the account that the message names and the key as the password.
- **The key is not the running VM's.** The key in the Keychain cannot open that VM's backups. The VM still has the right one, so do not delete it yet. Run `istota-stack create`, which copies the VM's key into an item of its own.
- **The settings and the database are from two VMs.** You made a new VM on the folder, and it has not written a complete backup yet. Name a day from before it, or one with both, with `--date`.
- **The snapshot looks empty.** Choose an earlier day with `--date`. Add `--force` only when you know the database was empty.
- **The backup is dated in the future.** Look at the folders in `Backups/config/` and `Backups/db/snapshots/`. If the Mac's clock was wrong when it was written, or you know it for another reason, add `--force`. Otherwise name the last good day with `--date`.
- **The backup is not encrypted.** Istota encrypts every backup it writes when it has a master key, so nothing shows who wrote a plain file beside encrypted ones. It can be from before the install encrypted its backups, or a copy that you opened by hand. Name a day that has an encrypted copy with `--date`. Add `--force` only when you know where the plain file comes from.
- **The marker is missing.** The folder is not the one Istota used, or its disk is not mounted. Find the folder that has `.istota-workspace` in it.

## Check that it worked

Run `istota doctor`, open the web UI, and look for your latest conversations. Then send the bot a message, which proves that the model credential is back.

## Related

- [How to recover a lost installation](recover-a-lost-installation.md)
- [Opening an encrypted backup by hand](../../reference/backups.md#encryption)
- [How to manage the Mac VM](manage-the-mac-vm.md)
