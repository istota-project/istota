---
sidebar_label: Manage the stack
---

# How to manage the stack

This guide shows you how to look at a running install, read its logs, restart it, change its settings and turn optional services on or off.

Run every command on the server, as root. On a Mac, run the same `istota-stack` and `istota` commands on the Mac without `sudo`, and open a shell in the VM with `istota-stack shell` for anything else. [How to manage the Mac VM](manage-the-mac-vm.md) covers the VM itself.

Use `istota-stack compose` where you would use `docker compose`. A bare `docker compose` misses the stack's paths and settings.

## See what is running

```bash
sudo istota-stack compose ps                      # the containers and their health
sudo istota doctor                                # what is wrong, with a remedy for each
sudo grep ISTOTA_TAG= /srv/app/istota/.env        # the deployed release
```

## Read the logs

```bash
sudo journalctl CONTAINER_NAME=istota-daemon-1 -f     # follow the daemon
sudo istota-stack compose logs --tail 50 web          # one service's last lines
```

Every service logs to the journal under its container's name. Anything that ships the machine's journal ships the stack's logs with it.

To give logs to someone else, print them with the credentials and address secrets taken out:

```bash
sudo istota-stack logs --since 24h > istota.log
```

If it prints nothing and exits 78, it could not read a file that holds a secret, so it could not redact it. A credential written directly in `config.toml` is not redacted. Run `sudo istota doctor --only security.inline_credentials` first, and move what it names into a credential file.

## Stop, start and restart

```bash
sudo istota-stack down && sudo istota-stack up
```

A running task is interrupted. The stack also starts at boot, and when Docker restarts, as it does after an automatic update. To keep it stopped, run `sudo systemctl disable --now istota-stack`, and `enable --now` to bring it back.

If a command says that another `istota-stack` command holds the lock, wait for that one to finish.

## Change a setting

Choose one way:

- **In the web UI.** An admin [opens Admin > Configuration](change-configuration-from-the-web.md), changes the setting and submits it. The machine checks the change, writes it and restarts the stack.
- **In the file.** Edit `/srv/app/istota/config/config.toml` with `sudo -e`, then restart the stack.
- **From a plan.** Run `sudo istota-stack apply plan.toml --backup 10` with a [settings plan](apply-and-snapshot-settings.md). It restarts the stack only when the change needs it.

If the daemon does not start after an edit, read its log. The web UI keeps the previous file as `config/config.toml.bak.<time>`, and so does `apply` when you give it `--backup 10`, which keeps the newest ten. `apply` without it, and an edit by hand, keep nothing, so copy the file first.

### Close the local network to the containers

The daemon and the web UI can open connections to other machines in the server's local network. If Istota needs few of those machines, or none, drop the rest at the server's firewall. This is off unless you turn it on.

1. List the IPv4 address of everything there that Istota uses: Nextcloud, a mail server, a model server, an ntfy server. Look a name up from the server:

   ```bash
   getent ahostsv4 cloud.example.internal
   ```

2. Set the addresses, then the switch. An entry is an address or a range, with a TCP port if you want to open only that one:

   ```bash
   sudo istota-stack host-env HOST_PRIVATE_ALLOW="192.168.1.20 192.168.1.30:11434"
   sudo istota-stack host-env HOST_PRIVATE_BLOCK=1
   sudo systemctl restart istota-devbox-egress
   ```

3. If the last command fails, `sudo journalctl -u istota-devbox-egress -n 20` says why. When it names an entry of the list, none of your addresses is open. Correct the entry and restart the unit again.
4. Run `sudo istota doctor`, and send the bot a message that uses one of those services.

Add an address before you connect another service in the local network, and change it when a machine gets a new one. To turn this off, set `HOST_PRIVATE_BLOCK=0` and restart the unit. [`host.env`](../../reference/environment-variables.md#hostenv-and-env) says what the block leaves open.

## Replace a credential

1. Write the new value to a private file, with the credential's file name from [Credential files](../../reference/stack.md#credential-files):

   ```json
   {"secrets": {"istota_email_imap_password": "the new password"}}
   ```

2. Store it, delete the file and restart:

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   sudo istota-stack down && sudo istota-stack up
   ```

`put-files` exits 2 when it changed something, which is a success.

If you replace the bot's Nextcloud app password and the workspace is in Nextcloud, the mount has a copy of its own in `rclone.conf`. Run setup again instead, which writes both.

## Go through setup again

Use this to change the storage, the address or the AI service, where several settings and credentials belong together.

```bash
sudo istota-stack setup --web --force    # in the browser
sudo istota-stack setup --force          # in the terminal
```

Both start from the current answers. They write the whole `config.toml`, so a setting that setup does not ask about goes back to its default. If you have changed such settings, use one of the ways under [Change a setting](#change-a-setting).

The browser run stops the stack while the page is open and starts it again at the end. To give up, press Ctrl-C or run `sudo istota-stack setup-cancel`; the previous setup is put back and started.

The terminal run only writes files. Finish it yourself:

```bash
sudo istota-stack check-image || sudo istota-stack update <deployed tag>
sudo /srv/app/istota/src/host/provision.sh
sudo istota-stack down && sudo istota-stack up
```

Add `--unsigned` to that `update` if `.env` has `ISTOTA_TAG_UNSIGNED=1`.

If setup refuses to start, change the value it names on the Configuration page first. [Setup questions](../../reference/setup-questions.md#running-it-again) lists what it refuses and where the previous files are kept.

## Turn an optional service on or off

The browser, the WhatsApp sidecar and the Talk signaling server are off unless setup turned them on.

1. Edit `COMPOSE_PROFILES` in `/srv/app/istota/.env`. It is a comma-separated list of `browser`, `whatsapp-baileys` and `signaling`:

   ```bash
   COMPOSE_PROFILES=browser,signaling
   ```

2. Start or remove the containers, and bring the machine's timers in line:

   ```bash
   sudo istota-stack up
   sudo /srv/app/istota/src/host/provision.sh
   ```

   Both are needed for the browser, whose watchdog timer `provision.sh` turns on or off.

3. Finish the feature's own setup: [the browser](run-the-browser-container.md), [WhatsApp](../connect/connect-whatsapp-by-pairing.md#pair-the-phone) or [the signaling server](../connect/run-the-talk-signaling-server.md).

Turn `whatsapp-baileys` on only with `[whatsapp] provider = "baileys"`.

Location, [SMS](../connect/connect-sms.md) and [Meta's WhatsApp API](../connect/connect-whatsapp-through-meta.md) need no extra service, only settings.

## Free disk space

```bash
sudo istota-stack reclaim                       # what the stack left behind, with sizes
sudo istota-stack reclaim --apply root-caches   # remove the items you name
```

Removing an item cannot be undone. Read [what each one is](../../reference/cli/istota-stack.md#what-reclaim-lists) first: the old state volume can hold the only copy of old data. Do not run `docker system prune -a`. It removes the previous release's images, which `rollback` needs.

Speech and memory-search models have their own command: `sudo istota local-models prune` lists files of theirs that nothing uses, and `--yes` deletes them ([local models](../../reference/cli/istota.md#local-models)).

The database file keeps the space of what was deleted from memory search. To see how much, and to give it back:

```bash
sudo istota-stack compact           # how much is empty; stops nothing
sudo istota-stack compact --apply   # stops Istota for up to a few minutes
```

It is worth it after `istota memory purge-program-output --apply`, after a shorter `memory_retention_days` took effect, and a day after an update from 0.59.0 or older, when the two copies those releases kept of a room's messages have become one. Run `--apply` when no important task is running. [What it needs and when it refuses](../../reference/cli/istota-stack.md#compact).

## Check that it worked

`sudo istota-stack compose ps` shows the services you expect as running and healthy, and `sudo istota doctor` ends with no `FAIL` line. After a change of credential or model, send the bot a message.

## Related

- [The stack](../../reference/stack.md)
- [`istota-stack` on the VM](../../reference/cli/istota-stack.md)
- [How to update Istota](update.md)
