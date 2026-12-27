---
sidebar_label: Install on a Mac from the command line
---

# How to install Istota on a Mac from the command line

This guide shows you how to install Istota in a Lima VM on an Apple silicon Mac and control it from Terminal. Most people should use [the Mac app](install-the-mac-app.md), which makes the same kind of VM with nothing else to install.

## Before you start

You need:

- A Mac with Apple silicon. An Intel Mac is refused.
- [Lima](https://lima-vm.io/) 2.3 or later: `brew install lima`. The installer does not install Homebrew or Lima.
- 25 GiB (about 27 GB) free on the disk, and preferably more: the VM's disk can grow to 40 GiB. If the Mac's disk fills up, the VM cannot write and Istota stops working until you free space.
- Room for the VM to use up to 4 GiB of memory and 4 CPU cores.
- A way to pay for a model: a Claude Code token from `claude setup-token`, an Anthropic or OpenRouter API key, or an OpenAI-compatible server. For a server of your own, add `--terminal-setup` in step 1; the browser setup does not offer it. If it runs on the Mac itself, also [open its port](../operate/manage-the-mac-vm.md#reach-a-service-on-the-mac).

Choose a folder for Istota's files. The default is `~/Istota`. It cannot be in iCloud Drive or a cloud storage folder, under `~/Documents`, `~/Desktop` or `~/Downloads`, or your home folder itself. `create` refuses those, and the [full list](../../reference/cli/istota-stack-on-the-mac.md#what-create-refuses) is in the reference.

## Install

1. As yourself, not with `sudo`, run:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh | bash -s -- --local
   ```

   For another folder or port, add `--workspace DIR` or `--port N`. For a folder that already holds files, add `--adopt`: the files stay, and the bot can read and change them. The other options are in the [`istota-stack` reference](../../reference/cli/istota-stack-on-the-mac.md#create-options).

   The VM checks the release's signature before it runs anything from it, and installs nothing when the check fails.

2. If the installer prints a `PATH` line, add it to your shell's configuration, so that `istota-stack` and `istota` are found in `~/.local/bin`.

3. When the setup page opens in your browser, answer its screens. Istota answers at `127.0.0.1`, which is this Mac itself, and you can [give it a public address](../operate/reach-a-local-install-from-outside.md) afterwards. [Setup questions](../../reference/setup-questions.md) describes each one. If nothing opens, open the `http://127.0.0.1:<port>/istota/setup#code=…` address that the installer printed.

   To answer in the terminal instead, run the installer with `--terminal-setup`.

4. Let `create` finish. It starts the stack, copies the master key into your login Keychain and prints a link for setting your password, which you do not need after a browser setup.

After Istota first starts, it downloads the model for [voice messages](../../reference/transcription.md) in the background, up to 1.5 GB, and voice messages are transcribed once it is there. Setup asks which model to use and suggests the smaller one on a machine with less than 6 GB of memory. To use the larger one, [give the VM more memory](../operate/manage-the-mac-vm.md) and [choose it](../operate/choose-a-speech-model.md).

If a step fails, `create` prints the step and the last lines of its output. Correct the cause and run `istota-stack create` with no arguments. It continues from the first step that is missing, with the options you gave the first time.

If the setup page was closed, Ctrl-C was pressed, nobody entered the code within an hour or the page was idle for an hour, nothing was set up. `istota-stack create` starts it again with a new code. `istota-stack setup-cancel` from another shell ends a setup that has no terminal to press Ctrl-C in.

If the Keychain holds the key of an earlier VM, `create` leaves it there and puts the new key beside it, in an item with the account `secret-key-istota:2`. Do not delete the old item: it is the only thing that opens the earlier VM's backups.

## Check the release key

```bash
istota-stack release-key
```

The fingerprint must be `SHA256:BPosfrLKE7yrPzeoXFauxldJI2RaPWHYM174UzOBPng`, unless you installed a fork with `--signing-key`. [Release signing](../../reference/release-signing.md) says what the key protects.

## Check that it worked

```bash
istota-stack status      # the VM, the containers, and the folder with its marker
istota doctor            # ends with no FAIL line
istota-stack open        # the web UI in your browser
```

Then send the bot a message. If something is wrong, follow [how to check a new install](check-a-new-install.md).

Leave the file `.istota-workspace` in the folder. The stack does not start without it.

Istota answers on this Mac only. For your phone, the iPhone app or text messages, [give it a public address](../operate/reach-a-local-install-from-outside.md).

## Related

- [Your first conversation with Istota](../../tutorials/first-conversation.md)
- [How to manage the Mac VM](../operate/manage-the-mac-vm.md)
- [How to back up and restore a Mac install](../operate/back-up-and-restore-a-mac-install.md)
