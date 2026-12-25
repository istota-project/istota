---
sidebar_label: Manage the Mac VM
---

# How to manage the Mac VM

This guide shows you how to run the VM that Istota lives in on a Mac: starting and stopping it, changing its port or size, letting it reach a service on the Mac, changing its setup, and removing it.

The commands are the Mac's `istota-stack`, run as yourself without `sudo`. With the [Mac app](../install/install-the-mac-app.md), use the app where a section names a menu or a setting. For the rest, install the command-line tools in its Settings.

## Start, stop and look at it

```bash
istota-stack status            # the VM, the release, the containers, the folder, autostart
istota-stack open              # the web UI in your browser
istota-stack open --files      # your folder in Finder
istota-stack stop              # stop Istota, then the VM; gives its memory back to the Mac
istota-stack start             # start the VM, and Istota with it
istota-stack shell             # a shell in the VM
```

In the app, the menu-bar menu has the same actions. Quit Istota stops the VM too.

Use `istota-stack stop` rather than stopping the VM with `limactl`, so that the databases are closed cleanly.

If `start` says that another program listens on the port, quit that program or [move Istota to another port](#change-the-web-port).

## Sign in and out in the app

The app signs you in with a one-use code from the VM, so it asks for no password. Email sign-in stays on for a phone or another browser.

After you sign out, the app stays at the login page. To sign in again, choose Sign In on This Mac in the menu. To end every session, on this Mac and elsewhere, choose Sign Out Everywhere.

Only one Istota runs on a Mac at a time. If the command-line install or another program holds the app's port, the app says so and starts nothing.

## Start it when you log in

```bash
istota-stack autostart on      # `off` turns it back off
```

It takes effect at your next login. In the app, choose Open at Login in the menu.

## Keep scheduled jobs running

The VM is paused while the Mac sleeps. A job or briefing that was due during sleep runs once after the Mac wakes, if it is less than 12 hours late. A job that is later than that is skipped until its next scheduled time. If a job must run on time, keep the Mac awake at that hour, or run Istota [on a server](../install/install-on-a-server.md).

## Change the web port

Only the port changes. Your other settings stay.

1. Choose a free port from 1024 to 65535. 6080 and 9223 are taken inside the VM and are refused.
2. Move Istota to it:

   ```bash
   istota-stack set-port 8081
   ```

   In the app, choose Change… beside the port in Settings.

A running VM is restarted. If a step fails, run the same command again. If it asks you to update first, the release in the VM is too old to move the port alone: [update Istota](update.md), then run it again.

Then replace your bookmarks: links for the old port stop working, enrolment and setup links included. Passkeys keep working. If people sign in with Nextcloud, change the redirect address of the OAuth client in Nextcloud's admin settings too, since `set-port` cannot. The same goes for the redirect address of a Google client. If a tunnel or proxy of your own serves [a public address](reach-a-local-install-from-outside.md), point it at the new port. The tunnel that Istota runs needs no change.

## Reach it from a phone or another computer

The web UI answers on this Mac only. To open it elsewhere, or to use the iPhone app, location from a phone or text messages, [give it a public address](reach-a-local-install-from-outside.md).

## Change the VM's size

If Istota is slow, or its disk runs out of room, give the VM more:

```bash
istota-stack size                          # what the Mac has, the limits, and the current size
istota-stack set-size --memory 12          # 12 GiB of memory; CPUs and disk stay
istota-stack set-size --cpus 6 --disk 200  # 6 CPUs and a disk that can grow to 200 GiB
```

In the app, use Resources in Settings.

A running VM is restarted. A disk can grow but never shrink, so raise it in steps you can spare. If a step fails, run the same command again.

To see what the disk takes now, run `du -sh ~/.lima/istota`. Finder may show the file at its full limit instead. The app keeps its VM under `~/Library/Application Support/Istota`.

## Reach a service on the Mac

The VM cannot reach anything that listens on the Mac's loopback, such as a development database or a local model server. To open one port, for example Ollama's:

```bash
istota-stack allow-host-port 11434     # LM Studio is 1234
```

In the app, choose the service under Add-ons in Settings.

Then use `http://192.168.5.2:11434` as its address in Istota's settings, with `/v1` added for a model server. Open only ports you need, since the port is open to the whole daemon, not to one user. The bot's browser and a devbox still cannot reach it. To close the port again, run `istota-stack deny-host-port 11434`.

The first port you open and the last one you close restart the VM, which takes a minute or two. While any port is open, root in the VM can reach every program on the Mac's loopback. [Ports between the Mac and the VM](../../reference/cli/istota-stack-on-the-mac.md#ports-between-the-mac-and-the-vm) has the details.

If `istota-stack status` has a `Network:` line that asks for a stop and a start, run `istota-stack stop` and then `istota-stack start`. Ports you opened stay open.

## Change the setup

For one setting, use the admin Configuration page, or `istota-stack apply plan.toml` with a [settings plan](apply-and-snapshot-settings.md) on the Mac. To edit the file itself, run `istota-stack shell`, then `sudo -e /srv/app/istota/config/config.toml`, and restart with `istota-stack down && istota-stack up`.

To go through the setup questions again:

```bash
istota-stack setup --web --force   # in the browser, filled in with the current answers
istota-stack setup --force         # in the terminal
```

A re-run writes the whole `config.toml` from its answers, so any setting it does not ask about goes back to its default. If you have changed such settings, use one of the other ways. The previous files are kept; [Running it again](../../reference/setup-questions.md#running-it-again) says where.

The browser re-run stops Istota while the page is open. To give up, press Ctrl-C or run `istota-stack setup-cancel`; the previous setup is put back and started.

If `istota-stack status` says that nginx publishes on another port than the one the Mac forwards, run `istota-stack setup --web --force` and keep the `localhost:<port>` address it shows.

## Remove it

To remove the VM and keep the folder, its backups and the master key, so that you can [restore](back-up-and-restore-a-mac-install.md) later:

1. Turn off the start at login and delete the VM:

   ```bash
   istota-stack autostart off
   istota-stack destroy
   ```

   `destroy` asks you to type the VM's name. If it refuses because the Keychain has no copy of the master key, run `istota-stack create`, which copies it. If the Keychain has a different key, rename the `istota.local` item in Keychain Access first. Do not add `--force` unless you are ready to lose the backups: without that key nothing can open them.
2. Remove the commands:

   ```bash
   rm ~/.local/bin/istota-stack ~/.local/bin/istota
   rm -f ~/.local/share/istota/istota.yaml ~/.local/share/istota/scripts-release
   ```

To delete everything, use `istota-stack destroy --purge` in step 1. It deletes the workspace folder with all your files and backups, the master key and the saved settings, and nothing is left to restore from. It lists what it will delete before you confirm.

With the app:

1. In Settings, under CLI Tools, remove the tools if you installed them.
2. In Settings, under Maintenance, choose Remove Istota…. The folder and the master key stay.
3. Quit Istota and drag it to the Trash.
4. Delete `~/Library/Application Support/Istota` and `~/Library/WebKit/org.istota.desktop`.

Delete the folder, and the `istota.local` item in Keychain Access, only when you want nothing left to restore from.

## Check that it worked

After a change of port, size or setup, run `istota-stack status` and `istota-stack open`. After a removal, `limactl list` no longer shows `istota`.

## Related

- [`istota-stack` on the Mac](../../reference/cli/istota-stack-on-the-mac.md)
- [About where Istota runs](../../explanation/deployment.md)
- [The workspace](../../reference/files/workspace.md)
