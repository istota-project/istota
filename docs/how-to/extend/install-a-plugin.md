---
sidebar_label: Install a plugin
---

# How to install a plugin

This guide shows you how to add a skill plugin to your server, give it its credentials, and update or remove it. It is for the operator, and needs root on the machine.

**A plugin runs with Istota's own rights.** It can read every user's files, the databases and the master key, and Istota does not check its code. Install a wheel only if you would run its code as Istota. [What installing one means](../../explanation/plugins.md#what-installing-one-means) says more.

You need the plugin as a wheel, a file that ends in `.whl`. If the machine is managed with Ansible, [list it in the play](../operate/manage-a-vm-with-ansible.md#install-skill-plugins) instead of the first section.

## Install it

1. Copy the wheel to the machine, and from there to the plugins folder, as root:

   ```bash
   sudo install -m 0644 -o root -g root example_plugin-0.1.0-py3-none-any.whl /srv/app/istota/plugins/src/
   ```

2. Install what is in the folder:

   ```bash
   sudo istota-stack plugins sync
   ```

It prints `changed`, and restarts Istota and its web UI. **Tasks that are running are interrupted.** Its exit status is then 2, which is no error here. `unchanged` with 0 means that the plugin was there already.

If it refuses, nothing is changed and nothing restarts. [How to fix a plugin that does not load](fix-a-plugin-that-does-not-load.md#the-sync-refuses-it) has the messages.

On a machine where the folder is missing, update Istota first, or run `sudo /srv/app/istota/src/host/provision.sh`.

## Give it its credentials

Do this after the install, since Istota knows the plugin's names only while it is loaded. Each user has their own values.

**Users enter theirs** in the web app, in Settings > Plugins. The page has a card for each service of a plugin, named as the plugin names it, such as `plugin_example`. Enter the value and save. A secret is not shown again afterwards. Any other value stays visible to you, such as a server address. A plugin for admins only is not shown to others.

**You can enter one for a user** on the machine. Type the value, then Return and Ctrl-D:

```bash
sudo istota secret ensure -u alice --service plugin_example --key token --value-stdin
```

A [settings plan](../../reference/settings-plan.md#the-credentials-file) can hold it too.

## Let a job use it

In a chat the plugin is there at once. A scheduled job with limited network access needs its owner's approval first, for every plugin. The owner opens the job in Settings > Scheduled jobs, goes to Network access, and picks the plugin under "Add a skill". See [how to give a job network access](../automate/give-a-job-network-access.md#approve-single-hosts-or-a-skill).

## Update it

1. Remove the old wheel from `/srv/app/istota/plugins/src/` and copy the new one there. Keep one wheel for each plugin: with two versions the sync fails.
2. Run `sudo istota-stack plugins sync`.

Updating Istota itself, or [rolling it back](../operate/manage-the-stack.md), leaves the plugins in place. Run the check below after it all the same: a new release can bring a package with the same name, and then the plugin no longer loads.

## Move it to another machine

**No backup has the plugins.** Keep the wheels yourself. On a new or restored machine, copy them to `plugins/src/` and run the sync before you start Istota.

At each start, Istota deletes the scheduled jobs that run a skill it does not have, together with their approvals. When the plugin is back, the jobs return from `CRON.md`, but their owners have to approve them again.

## Remove it

1. Clear its credentials first: in Settings > Plugins, by each user, or on the machine:

   ```bash
   sudo istota secret remove -u alice --service plugin_example --key token
   ```

   After the plugin is gone, neither way knows its names any more, and the values would stay in the database.
2. Delete the wheel from `/srv/app/istota/plugins/src/`.
3. Run `sudo istota-stack plugins sync`.

Its jobs and their approvals are deleted at the restart. Users' [additions to the skill](../../reference/files/skill-overlays.md) stay as files. What the plugin did or wrote elsewhere stays too, and so does whatever it read. If you remove it because you no longer trust it, change the credentials that the server holds.

## Check that it worked

```bash
sudo istota doctor --only skills.plugins
sudo istota doctor --deep --only skills.plugin_imports
```

The first names each plugin that loaded, and fails for one that did not. The second imports each one, and finds a library that is missing at the top of the package. One that is used only inside a function shows when a command runs, so ask the bot to use the plugin once. For any failure, see [how to fix a plugin that does not load](fix-a-plugin-that-does-not-load.md).

Then send `!skills example` in a chat, with the plugin's name. It shows `Plugin:` with the package and version, and `Status: available`.

## Related

- [How to fix a plugin that does not load](fix-a-plugin-that-does-not-load.md)
- [Plugin packages](../../reference/plugin-packages.md)
- [About skill plugins](../../explanation/plugins.md)
