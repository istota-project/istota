---
sidebar_label: Move from the standalone install
---

# How to move from the standalone install

This guide shows you how to move an old standalone install, the single-user process that kept its files in `~/.istota` and ran as `istota serve`, into a local VM on an Apple silicon Mac. Its history, settings, credentials and files come along. `~/.istota` is copied, never changed.

In the [Mac app](install-the-mac-app.md), choose Import Your Standalone Istota on the Welcome screen instead.

## Before you start

You need:

- The Mac-side `istota-stack`. If you do not have it, install [Lima](https://lima-vm.io/) with `brew install lima`, then run the [installer](install-on-a-mac-from-the-command-line.md#install) with `--no-setup` added. That makes a VM without a setup of its own. Give it the `--workspace` and `--port` you want now, because the import refuses to change them on a VM that exists.
- `sqlite3` on the Mac.
- `istota.env` beside the standalone config, normally `~/.config/istota/istota.env`. It holds the master key and the credentials.

Do not set the VM up before the import. A set-up stack has a master key of its own, and the import refuses to replace it.

## Move it

1. Stop `istota serve`. The import refuses while it runs.
2. Try it first. The dry run changes nothing, and needs a running VM made with `--no-setup`:

   ```bash
   istota-stack import-standalone --dry-run
   ```

   Read the report. A setting that pointed at a place on the Mac the VM cannot see is dropped and listed. A service on the Mac's loopback is listed with the `istota-stack allow-host-port` command it needs.

3. Import:

   ```bash
   istota-stack import-standalone
   ```

   If the standalone install is not in the default places, name them with `--from DIR` and `--config FILE`, in the dry run too. With no VM yet, the import makes one, and takes [`create`'s options](../../reference/cli/istota-stack-on-the-mac.md#create-options) such as `--workspace` and `--port`.

The import starts the stack, copies the master key into your login Keychain, prints a sign-in link and runs `istota doctor`.

## If it stops

- **The last line says that `doctor` reported a failure.** The import itself is done, and Istota runs in the VM. Do not start `istota serve` again, or two copies answer and run the same jobs. Fix what `doctor` names, then run `istota doctor`.
- **Exit 78, or exit 1 with any other message,** is a refusal or a step that failed. Correct what it names and run it again.
- **Exit 2** is a partial import. Run the same command again and it continues.
- **It names credentials with no master key.** The database holds credentials encrypted under a key that `istota.env` does not have. Put that `ISTOTA_SECRET_KEY` line back and run the import again.
- **It names two user ids that differ only in case**, such as `alice` and `Alice`. A folder on a Mac cannot hold both. Rename one in the standalone install before you import. Do not delete either, since each has its own history and files.
- **It names a file that differs** from one already in the workspace folder. The import never replaces a file. Compare the two and copy the one you want by hand.

## Check that it worked

1. Open the sign-in link and look for your old conversations and files.
2. Check that `istota doctor` reported no `FAIL`.
3. If your own files, such as `CRON.md` or a script, name `~/.istota` paths, run the `istota migrate workspace-paths --map` command that the import printed. The import does not change those files itself, and a job that names an old path fails.

Keep `~/.istota` until you have used the new install for a while. After a clean `doctor`, the import prints how to move it to the Trash.

## Related

- [How to manage the Mac VM](../operate/manage-the-mac-vm.md)
- [Migrations into the stack](../../reference/cli/istota.md#migrations-into-the-stack)
