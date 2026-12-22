---
sidebar_label: Move a command-line install into the Mac app
---

# How to move a command-line install into the Mac app

This guide shows you how to move an Istota you installed with `install.sh --local` into the Mac app. The app makes a VM of its own from your workspace folder's backups and the master key in your Keychain, and uses the same folder.

## Before you start

- Update the Mac app. It refuses to move an install that runs a newer Istota release than the one it carries, or whose backups that release cannot open.
- Start the command-line install with `istota-stack start`. The app then backs up its databases at the moment of the move, and carries its credentials over.

If you leave the old install stopped, the move restores its newest backup instead. Conversations, tasks and other database changes made after that backup are lost, and you have to enter the model key and the mail and Nextcloud passwords again. The form says when the backup was written; backups are daily by default. Files in the folder are always carried over.

## Move it

1. Open the Mac app and choose Move Your Command-Line Istota into the App on the Welcome screen.
2. Check the backup time on the form, and start the move. If the fresh backup fails, or a database in it is empty, the app refuses and leaves the old install running.
3. When the app opens the web UI, check that your conversations are there and send the bot a message.

## Remove the old install

The old VM is stopped, not deleted. Do this after you have checked the new one:

1. Run `istota-stack autostart off` with the old command. Otherwise the old VM starts at your next login and holds the port.
2. Delete the old VM:

   ```bash
   ~/.local/bin/istota-stack destroy
   ```

   The folder and the Keychain key stay, and the app needs both. `--purge` keeps them too while the app uses them.
3. Remove `~/.local/bin/istota-stack` and `~/.local/bin/istota`. The app's own command-line tools never replace a file the app did not write.

## Check that it worked

Restart Istota from the menu-bar menu. If the web UI opens on its port and shows your conversations, nothing depends on the old VM.

## Related

- [How to install the Mac app](install-the-mac-app.md)
- [How to back up and restore a Mac install](../operate/back-up-and-restore-a-mac-install.md)
