---
sidebar_label: Change the configuration from the web
---

# How to change the configuration from the web

This guide shows you how to change the settings of an install, its credentials and its list of admins in the web app, and what to do when a change does not arrive or locks you out. Settings of one user are changed [on the Users page](manage-users.md).

You need to be an admin, with an email sign-in of your own. The page asks for its password, or for a code sent to that address.

Before you change how people sign in, make sure that you can get a shell on the machine. On a Mac, `istota-stack shell` opens one in the VM, and the commands below run there.

## Make a change

1. Open Admin > Configuration. If a banner says "Read-only: changes are made on the host", go to [If the page is read-only](#if-the-page-is-read-only).
2. Change the fields, and choose Review changes.
3. Read the review. It shows what changes in `config.toml`, and the credentials by name. Fix what it lists as a problem: Apply stays closed until then. A problem can be in a setting that you did not touch.
4. Look at the number of running tasks. Every applied change restarts Istota, which interrupts them.
5. Choose Apply. If you changed a setting that could lock people out or weaken a limit, the page asks you to type `apply`. [The risky settings](../../reference/config-editor.md#settings-that-need-a-typed-confirmation) are listed.
6. Confirm with your password or the code.

Keep the page open. It follows the change through the restart, and reports "Applied. Istota restarted with the new configuration."

You can cancel a change only while the page says "Waiting for the host…".

A comment that you wrote in `config.toml` by hand is lost with the first change made here. The page warns when there are any. The text before the change, comments included, is in the newest `config/config.toml.bak.<time>` on the machine.

## Edit a table, or the whole file

A table such as `[models.aliases]` is edited as TOML that holds that one key. To go back to what Istota ships, choose Reset. An empty list is something else: `shared_blocks = []` means no shared blocks.

To edit all of `config.toml`, choose Edit as text at the bottom of the page. First submit or discard your changes to the fields, since the two cannot be combined. The text replaces the whole file, so a setting that you delete goes back to its default. Credentials read `"<unchanged>"`. Leave that to keep the stored value.

## Change the list of admins

Use the Admins card on the same page. Give a new admin an email sign-in [on the Users page](manage-users.md#add-a-user) first, or the change is refused. The page also refuses an empty list, and one without you: another admin has to remove you.

## Go back to an earlier change

Under History, choose Restore on an applied change. The page opens it as a new change, which you review and submit like any other. Only the configuration comes back. Credentials and the list of admins stay as they are now. The history goes back 180 days.

## If the page is read-only

The banner gives the reason:

- **"This install has no config applier"**, or its directory is missing. A program on the machine makes the changes, and it was not set up. On a server, set it up and restart when no task is running:

  ```bash
  sudo /srv/app/istota/src/host/provision.sh
  sudo istota-stack down && sudo istota-stack up
  ```

  Without it, make the change with [a settings plan](apply-and-snapshot-settings.md) or [in the file](manage-the-stack.md#change-a-setting).
- **A plan manages the settings.** Change them in that plan. To hand them to the web instead, set `managed = false` under `[meta]` and apply the plan once. For credentials or admins that the Ansible role sets, take `istota_secrets` or `istota_admins` out of its variables and run the play. [Who manages what](../../reference/config-editor.md#managed-resources) has the details.

A single setting can be read-only too. The page says why next to it, and where to change it.

## If the change keeps waiting

After two minutes the page says that the host has not picked the change up. Nothing has been written yet, and you can cancel. On the machine, see whether the program is waiting for work:

```bash
systemctl status istota-config-apply.path istota-config-apply.timer
```

Both should be active. To take the change now, and see what it says:

```bash
sudo istota-stack config-apply
```

If another `istota-stack` command is running, the change waits for it. The timer tries again every five minutes.

## If the change is refused or fails

- **"The host refused the change. Nothing was written."** The reason is under it. The usual one is that somebody changed `config.toml` on the machine after you opened the page. Reload, and make your change again.
- **"The change failed part way."** Some of it was written, and Istota was restarted with that. The output lists what was "written before the failure". Correct the cause and submit again, or put the previous file back as below.
- **The page says that `config.toml` cannot be read.** Nothing can be changed here until it can. Correct the file on the machine, or put the previous one back.

## If Istota does not come back, or you cannot sign in

After three minutes without Istota, the page tells you to repair it on the machine.

1. Look at what is wrong: `sudo istota-stack status`, then `sudo istota-stack compose logs --tail 50 daemon web`.
2. List the kept files, newest first. The newest is the text before your change:

   ```bash
   sudo sh -c 'ls -t /srv/app/istota/config/config.toml.bak.*'
   ```

3. Put it back and restart:

   ```bash
   sudo install -m 0600 -o 10001 -g 10001 \
       /srv/app/istota/config/config.toml.bak.<time> /srv/app/istota/config/config.toml
   sudo istota-stack down && sudo istota-stack up
   ```

This brings back `config.toml` only, not the credentials or the admins that the same change wrote. Set those again:

- **A wrong credential**: [replace it](manage-the-stack.md#replace-a-credential).
- **Not an admin any more**: write [the admins file](manage-users.md#from-the-machine).
- **A lost password**, on an install with email sign-in: `sudo istota auth reset <user> --print-link` prints a link to set a new one.

## Check that it worked

The page shows the change under History as applied, and the field has its new value after a reload. Then run the checks:

```bash
sudo istota doctor
```

A `FAIL` line that was not there before is about your change. `sudo istota doctor --only web.config_applier` warns when a change has been stuck for a while.

## Related

- [The Configuration page](../../reference/config-editor.md)
- [How to back up and restore the configuration](back-up-and-restore-the-configuration.md)
- [About configuration](../../explanation/configuration.md#changes-from-the-web)
