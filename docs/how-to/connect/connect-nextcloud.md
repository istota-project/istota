---
sidebar_label: Connect Nextcloud
---

# How to connect a Nextcloud

This guide shows you how to connect an install to a Nextcloud you already have, for files, Talk, calendars and address books, and how to take the connection away. It is for the operator: you need a shell on the machine, and an admin of the Nextcloud who can add a user.

Istota works without a Nextcloud. On a Mac, where the files are in a folder on the Mac, it cannot be connected to one.

## Decide where the files are

The bot signs in to Nextcloud as a user of its own in both cases, and Talk and calendars work the same.

| | Files stay on the machine | Files are in Nextcloud |
|---|---|---|
| Where people see them | In Istota, under Files | In Istota, and as a folder in their own Nextcloud |
| Where a deleted file goes | It is gone, except from [backups](../operate/back-up-the-stack.md) | The trash bin of the bot's Nextcloud account |
| Needs | Nothing more | A mount of the bot's files, which setup makes |

## Make an account for the bot

Follow [the steps in the Talk guide](connect-nextcloud-talk.md#make-an-account-for-the-bot), also if you do not want Talk. **Do not use a person's account**, because of what the next section says.

## Know what the bot can reach

- **Everything that is shared with the bot's account**, by anyone on that Nextcloud, and every Talk conversation it is in. Share with it only what the bot may use.
- For each user, Istota filters: a task gets the address books of its own user, and reads only Talk conversations that its user is in. An admin's task is not held to its own user's files: it can reach the files of all users and everything shared with the account. The account itself has no such limit, and neither has anybody who holds its app password.
- With files in Nextcloud, **the files of all users belong to the bot's account**. Its password opens all of them.

## Connect it

**A new install**, or one that you are willing to take through setup again: answer yes to the Nextcloud question. Setup asks for the address, the bot's user name and app password, whether to use Talk, and where the files are to be. [Setup questions](../../reference/setup-questions.md) lists them. Before you go [through setup again](../operate/manage-the-stack.md#go-through-setup-again), read there which settings it puts back to their defaults.

**If you change a running install to files in Nextcloud, setup does not copy the files it has.** They stay in `/srv/app/istota/data/workspace`, and Istota starts with what is in Nextcloud. If people have files in Istota, keep them on the machine.

**A running install whose files stay on the machine:** follow [how to connect Nextcloud Talk](connect-nextcloud-talk.md#connect-it). It is the same connection. If you do not want Talk, leave `enabled = false` in the `[talk]` table there.

## Check it

```bash
sudo istota doctor --only nextcloud
```

Each line names its cause.

| It says | What to do |
|---|---|
| OK for `nextcloud.connection` | The bot can sign in, and Talk is there if it is used |
| A warning that the Nextcloud could not be reached or did not answer properly | Check the address, and that the machine can open it. If it was busy, try again later |
| A warning that Talk is not there | Install Talk in Nextcloud, or turn `[talk]` off |
| A failure to sign in | Correct the user name or the app password, or enable the account |
| A failure with "signed in as" and another `bot_username` | Set `bot_username` under `[talk]` to the account that it names |
| A failure that names the address or an empty user name | Correct it under `[nextcloud]` |
| `nextcloud.rclone_rc` | Only for files in Nextcloud: the control of the mount. It is skipped otherwise |

Admin > Connections has the same result on the Nextcloud card.

With files in Nextcloud, each user now finds a folder with the bot's name in their Nextcloud, shared by the bot's account. They can change and delete what is in it, and the change is made in Istota's files. If a user removes the share, the files stay, and Istota shares the folder again at its next start. To stop that for the whole install, set `auto_share_bot_dir = false` under [`[nextcloud]`](../../reference/configuration/integrations.md#nextcloud).

If the folder does not arrive and the bot's files are on external storage in Nextcloud, sharing is off for that storage until its admin allows it:

```bash
occ files_external:option <mount id> enable_sharing true
```

## Let people use it

Everyone's user ID in Istota has to be [the same as their user name in Nextcloud](connect-nextcloud-talk.md#match-the-user-names). Then each of them can:

- [talk with the bot in Talk](connect-nextcloud-talk.md#talk-to-the-bot)
- [share a calendar](share-a-calendar-with-istota.md) or [an address book](connect-contacts.md) with it
- sign in with Nextcloud, if you [turn that on](../operate/set-up-sign-in.md)

## Disconnect it

1. If the files are in Nextcloud, first [move them to the machine](../install/move-to-a-local-workspace.md).
2. In `/srv/app/istota/config/config.toml`, remove the `[nextcloud]` table, and set `enabled = false` under `[talk]`. If people sign in with Nextcloud, [move sign-in to email](../operate/move-sign-in-to-email.md) before this, or nobody can sign in.
3. Restart, which interrupts running tasks: `sudo istota-stack down && sudo istota-stack up`.
4. In Nextcloud, delete the bot's app password. **Only this ends its access.** Without it, a copy of the password, for example in a backup, still works.

Shares that people made with the bot's account, and links that the bot made, stay in Nextcloud until somebody removes them or the bot's user is deleted. **Deleting the bot's user deletes its files.** Do it only when you have moved or no longer need them.

## Related

- [Nextcloud](../../reference/nextcloud.md)
- [How to connect Nextcloud Talk](connect-nextcloud-talk.md)
- [Storage](../../reference/stack.md#storage)
