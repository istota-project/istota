---
sidebar_label: Update Istota
---

# How to update Istota

This guide shows you how to move an install to a newer release, and how to go back if the new one misbehaves.

An update keeps the config, the credentials, the databases and everyone's files. It restarts the stack, so do it when no important task is running. The commands build the new images on the machine first, which takes a few minutes, and need disk space for two releases at once.

## On a server

1. Update to the newest signed release:

   ```bash
   sudo istota-stack update
   ```

   If the stack already runs it, the command says so and changes nothing. For a specific release, run `sudo istota-stack update vX.Y.Z`.

2. Check the result:

   ```bash
   sudo istota doctor
   ```

If the update stops during the build, the running stack stays as it was. If the message says a tag's signature does not match, do not work around it with `--unsigned`: the release is not signed by the key this machine trusts. See [how to verify and rotate the release key](verify-and-rotate-the-release-key.md).

Some releases need a step of yours. Before you update, look through the headings of [how to upgrade from an old release](upgrade-from-an-old-release.md), which covers the newest releases too.

## On a Mac from the command line

Run the same commands on the Mac, as yourself and without `sudo`:

```bash
istota-stack update
istota doctor
```

The VM has to be running. The Mac's own `istota-stack` and `istota` are replaced with the new release's copies, once the Mac has checked that they are signed. If the output says `the Mac scripts were not changed`, it also says why, and Istota itself is updated. For a release without signed copies, or one you installed with `--unsigned`, run the `--scripts-only` command that the output shows.

## In the Mac app

1. In the menu-bar menu, choose "Update to …". The app checks for a new version when it starts and once a day, and Check for Updates looks right away.
2. Wait for the download, about 1.7 GB. The app replaces itself and installs the Istota release it carries into the VM.

Do not run `istota-stack update` for the app's VM. The app brings its own release.

## Go back

To return to the release you had before:

```bash
sudo istota-stack rollback     # on a server; without sudo on a Mac
```

In the Mac app, choose Roll Back to … in Settings.

On a Mac from the command line, `rollback` changes the release in the VM and not the `istota-stack` command itself. If the page that `istota-stack open` shows does not let you sign in after it, open `http://localhost:<port>/istota` instead.

An older release may not know [blocked sites](../../reference/sandbox.md#what-a-block-does-not-cover), and then reaches them.

It goes back one release, and refuses when the older release cannot read the database the newer one has changed. Then the way back is to restore a backup made before the update onto the old release. Everything the databases recorded since that backup is lost.

- **On a Mac from the command line**, name both the day and the release. Without them, the restore uses the newest backup and the release you are trying to leave. Read [how to restore a Mac install](back-up-and-restore-a-mac-install.md#restore) first, since this deletes the VM:

  ```bash
  istota-stack restore --date 2026-10-01 --tag vX.Y.Z
  ```

- **On a server**, follow [how to recover a lost installation](recover-a-lost-installation.md) on a new machine. Install the old release there, and give the restore the `--date` of a backup from before the update.
- **In the Mac app**, this is not possible: it restores only onto the release it carries.

## Follow `main` instead of releases

If you want changes before they are released, and trust the repository's `main` branch as much as a release:

```bash
sudo istota-stack update --unsigned latest
```

This installs the current tip of `main` with no signature check. Run it again whenever you want the newer tip. `rollback` works as it does after a release. A plain `update` later moves you to a release only once there is one newer than the commit you run.

## Check that it worked

`istota-stack status` on a Mac shows the deployed tag. On a server, `grep ISTOTA_TAG= /srv/app/istota/.env` prints it. Then send the bot a message.

## Related

- [`istota-stack` on the VM](../../reference/cli/istota-stack.md)
- [How to verify and rotate the release key](verify-and-rotate-the-release-key.md)
