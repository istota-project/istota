---
sidebar_label: Install on a server
---

# How to install Istota on a server

This guide shows you how to install Istota on a Debian 13 machine and get it to the point where you can sign in. A VPS, a VM or a physical machine works the same way.

The machine has to be dedicated to Istota. The stack grants its container the permissions the task sandbox needs, which is only acceptable when nothing else shares the host. On a Mac, use [the Mac app](install-the-mac-app.md) or [the command line](install-on-a-mac-from-the-command-line.md) instead.

## Before you start

You need:

- A fresh Debian 13 machine and root on it, with at least 4 CPU cores, 4 GiB of memory and 40 GiB of disk. That is [the smallest size Istota is known to run at](../../explanation/deployment.md#what-the-vm-takes-from-the-mac).
- A way to pay for a model: a Claude Code token from `claude setup-token`, an Anthropic or OpenRouter API key, or an OpenAI-compatible endpoint for the [native brain](../connect/choose-a-model-provider.md#use-a-model-server-or-a-gateway-of-your-own). For an endpoint of your own, answer setup in the terminal; the browser does not offer it.
- For your own web address with a certificate from Let's Encrypt: a DNS name that points at the machine, with ports 80 and 443 open to the internet.
- With the larger [speech model](../../reference/transcription.md), which reads voice messages more accurately, better 6 GiB of memory or more: it takes 2 GB while it transcribes. The smaller one fits in 4 GiB.
- Optional: an existing Nextcloud, with a user and an app password for the bot. Without one, files are kept on the machine and you chat in the web app.

If the machine is at home, or cannot open these ports, answer "Only on this computer" in setup and [give it a public address through a tunnel](../operate/reach-a-local-install-from-outside.md) afterwards.

[Setup questions](../../reference/setup-questions.md) lists everything setup asks, so you can collect the answers first.

**Close all other ports.** If your provider has a firewall outside the machine, let in only TCP 22 for SSH, 80 for the certificate check and 443 for setup and the web app. [Behind a proxy of your own](../operate/set-up-ingress-and-tls.md#behind-a-reverse-proxy), the web app is on the port that you give setup instead, and only the proxy has to reach it. `ufw` on the machine cannot do this for Istota, since [Docker's published ports go past it](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw).

**Automatic updates get turned on.** The installer sets up `unattended-upgrades` for Debian and Docker. If you update the machine some other way, read [Updates of the operating system](#updates-of-the-operating-system) first.

## Install

1. As root, or with `sudo`, run the installer on the machine:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh | sudo bash -s -- --server
   ```

   To read it first, download it, then run the copy:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh -o install.sh
   less install.sh
   sudo bash install.sh --server
   ```

   The installer picks the newest release, checks its signature against the project's release key before it runs anything from it, sets the machine up and builds the images there. It stops with nothing installed when the signature does not match. If the build fails, correct what it names and run the same command again.

2. When the installer prints an address, a setup code and a certificate fingerprint, open the address in your browser. The code works once.

   Your browser warns that the connection is not private, because the setup page uses a certificate made on the machine. Compare the certificate's SHA-256 fingerprint in the browser with the printed one before you continue. If they differ, stop: something else is answering at that address.

   On a cloud machine behind its provider's NAT, the printed address is the private one. Open the public address instead, with the same `/istota/setup#code=…` ending.

3. Answer the screens and choose Finish. The machine builds what your answers need and starts the stack, which takes several minutes when Claude Code or the browser has to be built. The page then sends you to the sign-in page.

If you lose the address or the code, `sudo istota-stack setup-code` prints them again while setup is running. If nobody entered the code within an hour, or the page was idle for an hour, it has stopped and nothing is set up. Run `sudo istota-stack setup --web` for a new code.

After Istota first starts, it downloads the model for [voice messages](../../reference/transcription.md) in the background, up to 1.5 GB, and voice messages are transcribed once it is there. Setup asks which model to use and suggests the smaller one on a machine with less than 6 GB of memory.

## Check the release key

The installer carries the project's release key. To confirm that the machine verifies releases with that key, print its fingerprint:

```bash
sudo istota-stack release-key
```

It must be `SHA256:BPosfrLKE7yrPzeoXFauxldJI2RaPWHYM174UzOBPng`. To compute it from the file the machine uses, take the key out of that file first, since `ssh-keygen -lf` cannot read `allowed_signers` itself:

```bash
awk '{print $3, $4}' /srv/app/istota/allowed_signers | ssh-keygen -lf -
```

[Release signing](../../reference/release-signing.md) says what the key protects.

## Updates of the operating system

The machine installs Debian's updates for its release, security updates included, and new versions of Docker by itself, once a day, through `unattended-upgrades`. An update of Docker restarts the stack. It is back after about a minute, and a task that was running is interrupted.

This remains for you:

- **Reboots.** The machine never reboots by itself, and a new kernel is used only after a reboot. `istota-stack update` says when one is due, and so does the file `/run/reboot-required`. Run `sudo reboot` when no important task is running. The stack starts again at boot.
- **Istota's own updates.** Run [`sudo istota-stack update`](../operate/update.md).
- **New Debian releases.** `unattended-upgrades` stays on Debian 13.

If apt on the machine is already set not to run `unattended-upgrades`, for example with `sudo dpkg-reconfigure unattended-upgrades`, it stays off and nothing is changed. The same goes when you remove the package after the install.

To have Istota leave automatic updates alone, set this and provision the machine:

```bash
sudo istota-stack host-env SECURITY_UPDATES_ENABLED=0
sudo /srv/app/istota/src/host/provision.sh
```

That turns off what Istota had turned on. If the machine's image came with automatic updates of Debian, as Debian's cloud images do, those go on, and only Docker's stop. `sudo dpkg-reconfigure unattended-upgrades` turns those off too. With [Ansible](../operate/manage-a-vm-with-ansible.md), set `istota_security_updates_enabled: false`.

## Install another way

**A specific release, or a fork.** Add `--tag vX.Y.Z` for a specific release. For a fork's releases, add `--signing-key 'ssh-ed25519 AAAA...'` with the fork's key. Later updates are checked against the key you give here.

**Answer the questions in the terminal.** Add `--terminal-setup`. The terminal asks every question, operator settings included. Without a terminal, this path stops after the build and prints the commands that are left.

**A cloud machine from user data.** Give `host/cloud-init.yaml` from the repository to the provider as user data. It installs the newest release as it is; set `TAG` in it for a specific release, or the repository and key for a fork. The setup address, code and fingerprint are printed on the machine's console. The file is about 29 KB. If the provider caps user data at 16 KB, as EC2 does, give it the output of `gzip -9 cloud-init.yaml`, about 9 KB.

**Many machines in an Ansible inventory.** Install as above, then add the optional [management role](../operate/manage-a-vm-with-ansible.md).

**A machine that takes over from an older bare-metal install.** Do not use the installer, which starts the stack too early for that. Follow [how to move a bare-metal install](move-from-bare-metal.md).

## Check that it worked

1. Sign in at the address you chose, and send the bot a message.
2. On the machine, run `sudo istota doctor`. It ends with no `FAIL` line.

If either fails, follow [how to check a new install](check-a-new-install.md).

Before you rely on the install, back up `/srv/app/istota/data`. It holds the databases, the master key and, with local storage, everyone's files. Losing the master key makes the stored credentials unreadable. See [how to back up the stack](../operate/back-up-the-stack.md).

## Related

- [Your first conversation with Istota](../../tutorials/first-conversation.md)
- [How to update Istota](../operate/update.md)
- [How to manage the stack](../operate/manage-the-stack.md)
