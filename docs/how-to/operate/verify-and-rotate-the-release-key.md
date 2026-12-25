---
sidebar_label: Verify and rotate the release key
---

# How to verify and rotate the release key

This guide shows you how to check which release key a machine trusts, how a machine moves to the project's next key, and how to replace the key by hand when it is compromised or when you change to a fork.

## Before you start

The commands are for a server. On a Mac with the command-line install, run the `istota-stack` ones on the Mac, as yourself and without `sudo`. The Mac app's VM gets its releases from the app, so do not run `update` there.

## Check the key a machine trusts

1. Print the fingerprint:

   ```bash
   sudo istota-stack release-key
   ```

   A release older than 0.55.0 does not have this command and prints its usage instead. Compute the fingerprint from the file then, with the command at the end of this section.

2. Compare the `fingerprint=` line with the one in [The release key](../../reference/release-signing.md#the-release-key). Read that page from the project's site or repository on another computer, not from the machine you are checking. For a fork, compare it with what the fork publishes.

3. Act on the result:

   - **It is the current key.** The machine is up to date with the project's key.
   - **It is under [Former keys](../../reference/release-signing.md#former-keys).** The machine is genuine and behind by a rotation. Update it, as in [Follow the project's rotation](#follow-the-projects-rotation).
   - **It is neither, and not your fork's.** Do not update. The machine would accept releases from whoever holds that key. Find out who changed it, starting with `/srv/app/istota/release-key-history`.

To compute the fingerprint without `istota-stack release-key`, take the key out of the file first, since `ssh-keygen -lf` cannot read `allowed_signers` itself:

```bash
awk '{print $3, $4}' /srv/app/istota/allowed_signers | ssh-keygen -lf -
```

`retired=` lines are keys the machine has moved away from, and are normal after a rotation.

## Follow the project's rotation

You do nothing special. The old key signs off on the new one, and an ordinary update follows that:

```bash
sudo istota-stack update
```

The output has a line `release key rotated: <old fingerprint> -> <new fingerprint> (record N)`. If the machine moved on in an earlier update, there is no such line.

**From a release older than 0.55.0**, the machine cannot follow a rotation, and refuses the first release signed by a new key. Go through 0.55.0, which the old key signed:

```bash
sudo istota-stack update v0.55.0
sudo istota-stack update
```

**If an update is refused** because the tag's signature does not match, nothing was changed. Read the line before the refusal, which says where following the records stopped. Do not use `--unsigned` to get past it. If the refusal says that a key is retired on this machine, see [If no key is trusted after a restore](#if-no-key-is-trusted-after-a-restore).

## Replace the key by hand

Do this when the project says that its key is compromised, or when the machine should take its releases from someone else. A rotation does not help with a compromised key, because whoever holds it can sign one too. Until you have the new key, do not run `update`.

`trust-signer` makes the change at once and does not ask you to confirm. Check the key first.

1. Get the new public key, one line that starts with `ssh-`, and its fingerprint from two places you trust.

2. Compute the fingerprint of the line you have, and compare:

   ```bash
   echo 'ssh-rsa AAAA... comment' | ssh-keygen -lf -
   ```

3. Keep a copy of the key the machine trusts now:

   ```bash
   sudo istota-stack release-key
   ```

4. Make the new key the release key:

   ```bash
   sudo istota-stack trust-signer 'ssh-rsa AAAA... comment'
   ```

   It prints `release key:` with the new fingerprint and `replacing:` with the old one. It writes `host.env` and `allowed_signers`, and adds a line to `/srv/app/istota/release-key-history`. On a Mac, run it on the Mac and not in `istota-stack shell`: it then also records the key there, for the day the VM is lost.

5. If you are changing to a fork, point the machine at the fork's repository too. `trust-signer` changes only the key, and updates would still fetch the old repository's releases and refuse them. On a Mac, run `istota-stack shell` first and give these two commands in the VM:

   ```bash
   sudo git -C /srv/app/istota/src remote set-url origin https://git.example.com/you/istota.git
   sudo git -C /srv/app/istota/src remote -v
   ```

6. Update, so that the machine runs a release signed by the new key:

   ```bash
   sudo istota-stack update
   ```

   If it says that the machine `still runs vX.Y.Z` and exits with 65, it installed nothing: that release is from the old key, and there is no newer one yet. Run it again when a release signed by the new key is out.

   If it says `git fetch failed` after you changed the repository, and names tags that the checkout already has, the new repository has tags of its own under those names. Take over its tags, and name the release. Its signature is checked as usual:

   ```bash
   sudo git -C /srv/app/istota/src fetch --tags --force origin
   sudo istota-stack update vX.Y.Z
   ```

7. Make a new [backup](back-up-the-stack.md), so that your copy of `host.env` names the new key. Where the workspace is in Nextcloud or in a folder on the Mac, the update has already put a new copy in `Backups/config/`.

Do this on every machine. The old key is now retired on that machine, and `provision.sh` does not bring it back there.

**A rebuilt machine does not know about the change.** The history of keys is in no backup, and [a restore does not set the key](../../reference/backups.md#the-settings-a-restore-takes): a new VM trusts the one it was installed with. After every restore, run `sudo istota-stack release-key`, and repeat `trust-signer` before you update if it prints the old key.

If `trust-signer` says that the key is a retired one, the machine moved away from it before. Check that you have the right key. `trust-signer --force` puts a retired key back, and is right only when you replaced a good key by mistake. Never use it for a compromised key.

You can also change `RELEASE_SIGNING_KEY` in `host.env` and run `provision.sh`. That prints no fingerprints to compare, and it does not bring back a retired key.

## If no key is trusted after a restore

When both `host.env` and `allowed_signers` name retired keys, `provision.sh` warns and writes neither, and `update` refuses releases with exit 65 and names `trust-signer`. Give the machine the current key with `trust-signer`, as above, then update.

## Check that it worked

`sudo istota-stack release-key` prints the new fingerprint, and the old one on a `retired=` line. `sudo istota-stack update` accepts a release signed by the new key. If the machine already runs the newest release, `update` says `already on vX.Y.Z` once it has checked that release against the new key.

## Related

- [Release signing](../../reference/release-signing.md)
- [How to update Istota](update.md)
- [`istota-stack` on the VM](../../reference/cli/istota-stack.md)
