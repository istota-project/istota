---
sidebar_label: Run devboxes
---

# How to run devboxes

This guide shows you how to give a user a devbox, a Linux container of their own where the bot builds and tests projects, and how to take it away again.

## Before you start

- Turn on the developer skill, in `config.toml` or in the terminal setup (`istota-stack setup --force`). Setup also writes the directories the devboxes need, but it resets every setting it does not ask about, and it only writes files. [Go through setup again](manage-the-stack.md#go-through-setup-again) says what that resets and how to finish.
- Do not turn devboxes on in the Mac app's VM. Nothing builds their image there until the app's next update, and the stack does not start without it. If you did and it no longer starts, set `enabled = false` again and run `istota-stack up`.
- Decide who gets one. Each devbox may use up to 4 GB of memory, two CPUs and a quarter of the machine's disk, unless [`[devbox]`](../../reference/configuration/integrations.md#devbox) says otherwise.

## Give a user a devbox

1. In `/srv/app/istota/config/config.toml`, turn devboxes on and list the users:

   ```toml
   [devbox]
   enabled = true
   users = ["alice"]
   ```

2. Build the image and start the containers. Name the release you run now:

   ```bash
   sudo grep ISTOTA_TAG /srv/app/istota/.env
   sudo istota-stack update vX.Y.Z
   ```

   If `ISTOTA_TAG_UNSIGNED=1`, add `--unsigned` and use the name in `ISTOTA_TAG`, such as `main-<commit>`. Do not use `latest`, which would also move you to a newer commit.

   On a Mac with the command-line install, leave out `sudo` for `istota-stack`, and find the release with `istota-stack status`.

`update` is needed the first time, because nothing else builds the image. After that, a change to `users` made with `istota-stack apply` or on the Configuration page adds or removes the containers. After an edit by hand, run `update` again as above.

## Let a build fetch private code

A task's own `git`, `gh`, `glab` and `tea` work without this. Only a build inside the devbox that fetches a private dependency needs it.

1. Have the user [connect a Git account](../connect/connect-a-git-account.md), with a token that has as few rights as the build needs. Any program in that devbox can read it. A user in `forge_users` can connect one without the permission to have the bot write code, once the restart below is done.
2. Add the user to `forge_users`, and restart the stack:

   ```toml
   [devbox]
   forge_users = ["alice"]
   ```

## Build JavaScript projects without a devbox

A devbox has Node.js and npm. With no devbox, builds run in the daemon's own image, which has Node.js only where the developer skill is on and `[devbox]` is off. That is decided when the image is built, so after a change to either setting, build it again. Where only some users have a devbox, or to have Node.js in any case, ask for it:

```bash
sudo istota-stack host-env INSTALL_NODE=1
sudo istota-stack update vX.Y.Z    # the release you run now, as above
```

`INSTALL_NODE=0` keeps Node.js out, and an empty value goes back to the rule above. In the Mac app's VM, run `istota-stack local-layers` in place of `update`.

## Change how much disk a devbox may use

A command in a devbox is stopped when the user's home volume and repositories pass a quarter of the disk, or when less than a tenth of the disk is free. The bot then says that it ran out of space.

1. Set other limits in `config.toml`, as a percentage of the disk or as a size:

   ```toml
   [devbox]
   disk_limit = "40g"
   disk_min_free = "5%"
   ```

2. Run the same `update` as when you [gave the user the devbox](#give-a-user-a-devbox). It starts the devboxes again, which ends what runs in them.

Lowering a limit deletes nothing. A user who is over it can still run commands that free space.

## If files in a devbox belong to root

Nothing in a devbox can become root. Older releases allowed `sudo` there, so files from that time can belong to root. A build then fails with "Permission denied", or the bot says after a reset that some entries could not be removed. Give the files back to the devbox once:

```bash
home=$(sudo docker volume inspect -f '{{ .Mountpoint }}' istota_devbox-home-alice)
sudo chown -R 10001:10001 "$home" /srv/app/istota/data/repos/alice
```

On a Mac, run this in the VM's shell, `istota-stack shell`.

## If the network range is taken

The devboxes use `172.30.0.0/24`. If your network has that range already, set another in both places, and keep them the same. The firewall that keeps devboxes out of your private network goes by it:

1. `network_subnet = "172.31.0.0/24"` under `[devbox]` in `config.toml`.
2. `sudo istota-stack host-env ISTOTA_DEVBOX_SUBNET=172.31.0.0/24`

Then run `sudo istota-stack down`, `sudo systemctl restart istota-devbox-egress` and the `update` from above.

## Take a devbox away

Remove the user from `users` and run the same `update`. The container goes and the home volume stays, so adding the user again brings their files back. To delete the files for good, remove the volume with `docker volume rm` after that. `docker volume ls` lists it with `devbox-home-<user>` in its name.

## Check that it worked

`sudo istota-stack compose ps` lists `devbox-<user>` as running. Then ask the bot, as that user, to run `uname -a` in the devbox.

## Related

- [Devboxes](../../reference/stack.md#devboxes)
- [`[devbox]` settings](../../reference/configuration/integrations.md#devbox)
- [The development container](../../explanation/security.md#the-development-container)
