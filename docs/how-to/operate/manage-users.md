---
sidebar_label: Manage users
---

# How to manage users

This guide shows you how to add a user, change their settings, make them an admin, and take their access away, up to removing the account.

The commands are for a server. On a Mac, leave out `sudo` from those that start with `istota` or `istota-stack`, and run `istota-stack shell` first for those that open a file under `/srv/app/istota`.

## Add a user

If email sign-in is on and Istota can send mail:

1. Open Admin > Users and choose Add user.
2. Give a user ID, their email address and a name. The ID also names their folder. It has 1 to 32 lower-case letters, digits, dots, underscores or hyphens, starts with a letter or digit, and cannot be changed later.
3. Choose Add and invite. They get a mail with a link to set a password. For an ID that is in the admins file already, the page asks for your own password or a mailed code first.

If the page says that the invitation could not be sent, the user exists all the same. Send it again from the menu in their row, or make a link and give it to them yourself:

```bash
sudo istota auth invite alice --print-link
```

Without mail, do the whole of it in the terminal. The link sets a password, so send it only to them:

```bash
sudo istota auth add alice --email alice@example.com --create-user --print-link
```

If people sign in with Nextcloud and email sign-in is off, make the user with their Nextcloud user ID, and they sign in as usual:

```bash
sudo istota user ensure --name alice --display-name Alice --tz Europe/Warsaw
```

They can sign in at once. No restart is needed.

The first time you add a second user, name an admin in [the admins file](#choose-who-is-an-admin) before you do. As long as that file is empty, the sole user counts as an admin, and with two users nobody does.

## Change a user's settings

Open Admin > Users, and choose the user. Users change most of this themselves in Settings.

To set or change a login email there, confirm with your own password or a mailed code. If you sign in with Nextcloud only, you have neither: give yourself a login email in the terminal once, with `sudo istota auth add <you> --email <address> --print-link`, or use that command for the user.

For an address that no person reads, such as a front desk, [make an account that answers to somebody else](run-a-mailbox-nobody-reads.md).

A few settings are not on that page, or you may want to set them before the user first signs in. Use `istota user ensure`:

```bash
sudo istota user ensure --name alice --default-destination email --route alert=ntfy
```

It changes what you name and leaves the rest. But an option that makes a list replaces the whole list: `--email` and `--trusted-sender` need every entry each time, and one `--route` drops the user's other routes. [Look at the present values](../../reference/cli/istota.md#user-management) first:

```bash
sudo istota user show --name alice
```

It prints `STATE: created`, `updated` or `noop`. An error exits 1. If you see `created` and expected to change someone, you made a new user by a spelling mistake: [remove it](#remove-a-user).

Changing `[users.<id>]` in `config.toml` has no effect on a user who exists already.

To have a user's setting stay as you set it, add `--managed`. The user then cannot change those fields. A later call with `--managed` locks the fields it names and releases the others.

## Give a user a folder outside the workspace

A user's tasks see their own folder in the workspace. To add another:

```bash
sudo istota resource ensure --user alice --type folder --path /shared/Projects --name Projects
```

Tasks can read it. For writing too, add `--permissions readwrite`. The folder can hold other people's files, and then this user's tasks can read or change them. Restart the stack to apply it. There is no command to take the folder away again. A [settings plan](apply-and-snapshot-settings.md#remove-what-is-not-in-the-plan) does it. The plan names the folders that stay, and `--prune` deletes the others:

1. See which folders the user has:

   ```bash
   sudo istota resource list --user alice
   ```

2. Write `alice.toml` with one line for each folder that stays. They keep their name and permissions:

   ```toml
   [meta]
   version = 1

   [users.alice]
   resources = [
     { type = "folder", path = "/shared/Other" },
   ]
   ```

   If none stays, write `resources = []`. Do not leave the line out: a plan that says nothing about folders deletes none, and reports no changes.

3. Look at the dry run. It must show a `delete` for the folder, and nothing else:

   ```bash
   sudo istota-stack apply alice.toml --dry-run --prune
   ```

4. Apply it. The stack restarts, which interrupts running tasks:

   ```bash
   sudo istota-stack apply alice.toml --prune
   ```

`sudo istota resource list --user alice` no longer shows the folder.

## Let the bot write code for a user

The bot can work on Git repositories for an admin, and for each user you give the permission `develop`. The server needs [`[developer]`](../../reference/configuration/integrations.md#developer) first.

1. Open Admin > Users and pick Edit settings from the user's menu.
2. Under Access and limits, turn on "Let the bot write code for this user", and save.

From the machine:

```bash
sudo istota user ensure --name bob --grant develop
```

The user's tasks then get a folder of repositories on the server's disk, the package registries for npm and Rust, and the `developer`, `gitea` and `code_review` skills. They get nothing else that an admin has.

Tell the user to [connect a Git account](../connect/connect-a-git-account.md). Until then the bot reads only public repositories for them, and pushes nothing.

To take it away, turn it off again, or use `--revoke develop`. That stops the tasks the user has running. The repositories stay on the disk.

## Choose who is an admin

An admin sees and changes the install in the web app, and their tasks reach more. [What an admin can do](../../reference/configuration/index.md#what-an-admin-can-do) has the list. Name as few as you need, and more than one, so that somebody can still get in.

### In the web app

1. Make sure that the new admin has an email sign-in, and that it works.
2. In Admin > Configuration, change the list under Admins.
3. [Review and apply it](change-configuration-from-the-web.md#make-a-change). This restarts Istota.

You cannot take yourself off the list. Another admin does that.

### From the machine

This works when no admin can sign in. It writes the whole list, and nothing checks the names, so give every admin and spell each ID as in `sudo istota user list`:

```bash
sudo cat /srv/app/istota/config/admins
printf '%s' '{"admins": "alice\nbob\n"}' | sudo istota-stack put-files
sudo istota-stack down && sudo istota-stack up
```

`put-files` exits 2 when it changed the list, which is a success. Without the restart nothing changes. The old list is not kept, so note what the first command prints.

**Do not leave the list empty.** On an install with one user that makes the user an admin in chat but closes the admin pages. With two or more, there is no admin at all.

Check it: `sudo istota doctor --only security.admins` says how many admins are named. It cannot tell whether the names are right, so have one of them open Admin.

## Keep someone out of the web app

In Admin > Users, open the menu in the user's row:

- **Sign out everywhere** ends their web sessions, in browsers and in the iPhone app. They can sign in again. Users have the same button for themselves in Settings, on the Account section.
- **Disable web access** stops email and Nextcloud sign-in, and ends their sessions. It can be undone with Enable web access.
- **Remove email login** takes away the email sign-in only. Where Nextcloud sign-in is on, they can still use that. Their settings and data stay.

A user who signs in with Nextcloud only has just the first entry. To get the others, give them a login email under Edit settings. That ends the sessions they have. If the page answers that email sign-in is not enabled, do it in the terminal, which works all the same:

```bash
sudo istota auth add alice --email alice@example.com
sudo istota auth disable alice
```

None of these stops their scheduled jobs, or messages on Talk, email, SMS or WhatsApp. To stop everything, remove the user.

The page does not let you disable the last admin who can sign in, or remove their email login.

In the terminal, `sudo istota auth disable alice` does the same as the second one, for a user with an email sign-in, and `sudo istota auth enable alice` undoes it. For the last admin who can sign in, the terminal refuses too, unless you add `--force`.

## Remove a user

Removing a user cannot be undone with a command. Part of what was theirs goes into an archive, and part of it is deleted for good.

- **Archived**: settings, files, module data such as health and money, memory, their private phone and email rooms, the web rooms nobody else was ever in, assignments, tasks and the profile of their browser.
- **Deleted**: every credential they stored, their sign-ins and connected accounts, wallet cards, calendar events in Istota's own calendar, scheduled jobs, notifications, and phones and devices.

Rooms that somebody else is or was in stay with their messages, and so do groups. If `istota user remove` cannot tell whether anybody else was in a web room, it keeps the room and names it on a line that starts with "Kept". An account made later under the same ID gets none of them. [What removing a user keeps](../../reference/user-removal.md) has the full lists.

1. If they need their passwords, let them [export them](../connect/import-and-export-credentials.md) first. Afterwards nobody can.
2. If they are an admin, [take them off the list](#choose-who-is-an-admin), and make sure that another admin is on it.
3. Look for a `[users.<id>]` table in `config.toml`. `istota setup` writes one for the first admin. If there is one for this user, take the table and its sub-tables out and restart the stack. Otherwise they are created again:

   ```bash
   sudo grep -n '^\[*users' /srv/app/istota/config/config.toml
   ```

   If Ansible or a plan has the user, take them out there too.
4. Check the ID in `sudo istota user list`. The next command does not ask for confirmation.
5. Remove them:

   ```bash
   sudo istota user remove --name alice
   ```

6. Note the `Archive:` line it prints. The folder is on the machine under `/srv/app/istota/data/`, wherever the line says `/data/`. It is private data of a person: decide how long to keep it, and delete it by hand when that time is over. Istota never does.

If it ends with "Not finished" and exits 2, something could not be archived, for example a workspace that was not mounted or a task that was still running. The lines above say what. Correct it, and run the same command again until it exits 0. Do the same if the command was interrupted. It continues with the same archive, and its first line may then be "No profile row for 'alice'", because the first run got that far.

If the ID belongs to no one, the command prints "Error: no user 'alise'", exits 1 and removes nothing. Check the spelling in `sudo istota user list`. A user who is already removed gives the same error.

Backups still hold the user's data until they are replaced, for a week unless you changed that.

If you removed the wrong user, stop and keep the archive. No command puts it back, but the files and databases in it can be copied by hand. The stored credentials cannot.

## Check that it worked

- **Added**: Admin > Users shows the user, and after their first sign-in the time of it.
- **Changed**: `sudo istota user show --name alice` prints the new values.
- **Removed**: `sudo istota user list` does not show them, also after a restart of the stack.

## Related

- [What each setting of a user means](../../reference/configuration/modules-and-users.md#usersid)
- [Where messages are delivered](../../reference/delivery-routing.md)
- [How to change the configuration from the web](change-configuration-from-the-web.md)
