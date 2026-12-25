---
sidebar_label: Back up and restore the configuration
---

# How to back up and restore the configuration

This guide shows you how to save the settings and credentials of an install from the web app, and how to put them back. It does not cover users, rooms, history or files: for those, [back up the stack](back-up-the-stack.md). If the machine is gone, follow [how to recover a lost installation](recover-a-lost-installation.md).

You need to be an admin with an email sign-in.

## Make a backup with the credentials

1. Open Admin > Configuration, and choose Back up configuration.
2. Turn on Include installation secrets. If the password alone should not open the file, turn on Also require a key file.
3. Confirm with your password, or with a code sent to your address. If you sign in without a password and mail has stopped working, run `sudo istota auth step-up-code <you>` on the server while the dialog is open. It prints the code.
4. Save the `.kdbx` file, and the key file if you asked for one.
5. Copy the password into a password manager outside Istota. It is shown once and is not kept on the server. Without it, nothing opens the file.

Every admin gets a notice that a backup was made. The number of these backups in a day is limited, together with credential exports.

The file does not hold everything. It leaves out the master key first of all, and [some other things](../../reference/backups.md#the-configuration-backup). The last screen lists them.

## Make a backup without credentials

Choose Back up configuration and leave Include installation secrets off. This downloads a `.toml` file at once. Credentials that Istota recognizes read `"<unchanged>"` in it, and names, addresses and hosts are still there, so do not publish it.

Either backup holds the saved settings, not changes that you have not submitted yet.

## Restore it

A restore replaces the whole configuration. A setting that the backup lacks goes back to its default, and a credential that is written in `config.toml` now and is not in the backup is dropped. The review names those. So make a backup of the present state first.

1. Submit or discard your changes on the page. Restore is not offered while there are any, or while another change is open.
2. Choose Restore configuration, and give it the file, with its password and key file for a `.kdbx`.
3. To take back credentials only, turn off Restore the configuration.
4. Select the credentials to put back. None is selected for you. One marked "changed" replaces the value the install uses now.
5. Review, and submit it like [any other change](change-configuration-from-the-web.md#make-a-change). Istota restarts.

What the page marks "host only" is not restored, such as the Nextcloud app password. [Replace it on the machine](manage-the-stack.md#replace-a-credential), or run setup again.

If you restore a push signing key that differs from the present one, the review says so. Phones that were enrolled under the replaced key have to be enrolled again.

A `.toml` file with a real credential in it is refused. Use the `.kdbx`, or type the credential into the page.

## If the file does not open

- **"Another backup is being opened; try again shortly"**: one file is opened at a time in the whole install.
- **"Opening the backup took too long"**: opening is limited to 30 seconds.
- **The format version "is not one this version of Istota can restore"**: restore on the release that made the backup, or a later one.
- **No more tries**: an admin has ten restore previews and submissions in ten minutes, wrong passwords included. Wait, and try again.

## Check that it worked

To check a backup, open the `.kdbx` in KeePassXC on a computer you trust, with the password you stored. The group "Istota installation backup" has your credentials and a "Backup manifest" entry.

After a restore, the page says "Applied. Istota restarted with the new configuration." Then run `sudo istota doctor`, and send a message to be sure that the credentials of the model and of your channels work.

## Related

- [Backups](../../reference/backups.md)
- [How to change the configuration from the web](change-configuration-from-the-web.md)
- [How to recover a lost installation](recover-a-lost-installation.md)
