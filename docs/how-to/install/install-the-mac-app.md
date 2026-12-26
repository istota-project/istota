---
sidebar_label: Install the Mac app
---

# How to install the Mac app

This guide shows you how to install Istota on an Apple silicon Mac with `Istota.app`. You need no Homebrew, no Lima and no terminal.

If you want to run the VM from Terminal only, pick the release tag or signing key yourself, or work on a checkout of the repository, [install from the command line](install-on-a-mac-from-the-command-line.md) instead.

## Before you start

You need:

- A Mac with Apple silicon (M1 or later). Intel Macs are not supported.
- macOS 14 or later.
- 25 GB free on the startup disk, and preferably more: the VM's disk can grow to 40 GiB.
- A way to pay for a model: a Claude Code token from `claude setup-token`, or an Anthropic or OpenRouter API key. To use a model server on the Mac, such as Ollama or LM Studio, set up with one of these, then [open its port](../operate/manage-the-mac-vm.md#reach-a-service-on-the-mac) and change the [model settings](../connect/choose-a-model-provider.md#use-a-model-server-or-a-gateway-of-your-own).

## Install

1. [Download the newest version](https://stacks.cynium.com/istota-mac/download.html), which saves `Istota-<build>.dmg`. The build number is the app's own, not Istota's version.

   To check the download, save `https://stacks.cynium.com/istota-mac/<build>/Istota-<build>.dmg.sha256` to the same folder and run `shasum -a 256 -c Istota-<build>.dmg.sha256` there.
2. Open the DMG and drag Istota into Applications.
3. Open Istota from Applications. macOS asks once whether to open an app downloaded from the internet.

The app names anything the Mac is missing. With a requirement missing, it offers only Connect to a Remote Istota, which opens an Istota running on a server in the app's window.

## Set up Istota

1. On the Welcome screen, choose the option that fits:

   - **Set Up Istota on This Mac** for a new install. It is called Set Up a New Istota when an older standalone install is on this Mac.
   - **Move Your Command-Line Istota into the App**, which is offered when the command-line install is on this Mac. Read [how to move a command-line install into the Mac app](move-a-command-line-install-into-the-mac-app.md) first, since a stopped install moves only what its last backup holds.
   - **Import Your Standalone Istota**, which is offered when an older standalone install (`~/.istota`) is on this Mac. Its conversations, settings and files are copied into the new VM, and `~/.istota` is left as it is.

2. Choose the folder for Istota's files, `~/Istota` by default, and the port its window opens on. The folder cannot be in iCloud or a cloud storage folder, or under Documents, Desktop or Downloads. Leave Resources as it is unless you want another size for the VM.
3. Wait for the progress screen. Nothing is downloaded in this step. If you choose Cancel…, Resume continues later, also after you quit the app.
4. When the setup page opens in the window, answer its screens. Istota answers on this Mac only, and you can [give it a public address](../operate/reach-a-local-install-from-outside.md) afterwards. [Setup questions](../../reference/setup-questions.md) describes each one.

The app then signs you in and opens the web UI. In the background it installs Claude Code and Google Chrome inside the VM. Istota works meanwhile, except for what needs them: a Claude subscription as the model, and browsing the web. The menu shows their progress, with Retry if one fails. Istota also downloads the model for [voice messages](../../reference/transcription.md), up to 1.5 GB, and transcribes them once it is there. An outbound firewall such as Little Snitch may hold these downloads until you allow the app's `limactl` to connect.

## Install the command-line tools

If you want `istota-stack` and `istota` in Terminal, open Settings, CLI Tools, and choose `/usr/local/bin` or `~/.local/bin`. macOS asks for an administrator password for `/usr/local/bin` unless your account can already write there. If the command-line install is also on this Mac, choose `/usr/local/bin`, since `~/.local/bin/istota-stack` is that install's own command.

## Check that it worked

Send the bot a message in the window. If it answers, the install works. If it does not, install the command-line tools and follow [how to check a new install](check-a-new-install.md).

To open Istota at login, choose Open at Login in the menu-bar menu. Closing the window leaves Istota running; Quit Istota stops it.

Istota answers on this Mac only. For your phone, the iPhone app or text messages, [give it a public address](../operate/reach-a-local-install-from-outside.md).

## Related

- [Your first conversation with Istota](../../tutorials/first-conversation.md)
- [How to manage the Mac VM](../operate/manage-the-mac-vm.md)
- [How to back up and restore a Mac install](../operate/back-up-and-restore-a-mac-install.md)
