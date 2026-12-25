---
sidebar_label: Release signing
---

# Release signing

Every release is a git tag signed with the project's SSH release key. An install accepts a release only when the key it trusts signed the tag. This page describes the key, the check, and the records that move an install from one key to the next. [Why images are built on the machine](../explanation/deployment.md#why-images-are-built-on-the-machine) says why the tag is the thing to trust.

## The release key

The public key is in the repository at `host/release-signing-key.pub`:

```
ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQCgNzGBKCwSlLWoIOzcbt9Dt3gg4O2Gz1YJVfSgMBsCzDY/jNqgo96qDoucG1wDLBscCFtrARcUijCHFVfuemQHBylQqcrQBrp8vm5mqVsjAMMzx8iw5W00pQgE/9+AfSyw9xmo6pud5AAGAIBSf6yukc4I8TQk97OezAf4OD+//dOa3U5b0J2NpGz1ouQmYm4rEV9onT3hswiS46H66OyJ45EXtQv8DjTE1uFWq1PDHVxQvea+teauQoEaeSZJTQIk2XRbvpkLYQo/R+TDZAUzj7zMsJKpV+4QIV7MtoyahBqC9hUSsxyyEgMB9jeXy8bjE2AyBK9BhZhTklmBaXtWA9PH7HWCLu4SAw11kGT/xTyDaXz9R/IOrFokSz3W7qb8C7TT7fl9pZDSPtf89hOxayNWDffrYWnfbHTcpjZs3YOvAoujciYaMjeVgP+91AlvKVduXGqeIY2UofwPUQoRoyaPF1xmVAwM642lt4oGsEEecz+Jc0RSTPsFTazkTlYpY5eapCsH3POAXeEj3ia+/lrWsM23KHhFR2IjL5YlZrnqJxBJRWgbCHtJYkLgtYF4lH0E+x8/grFJanky8mhPqFP0wkG9CVrGNh4ZaYqi2owafyqpll3R8l5PH6khPOw1Md4TvpePsCsCcOWujfXuG39Oza0Tkxld9fTbmp1q3w== istota-releases
```

Its fingerprint is `SHA256:BPosfrLKE7yrPzeoXFauxldJI2RaPWHYM174UzOBPng`.

`install.sh`, `host/cloud-init.yaml` and the Mac's `istota-stack create` use this key unless you give another with `--signing-key`. The installer itself comes from `main` and is not covered by a signature. It carries the key, so a copy fetched from anywhere but this repository can name a different one. [How to verify and rotate the release key](../how-to/operate/verify-and-rotate-the-release-key.md) has the check.

## Former keys

A machine that trusts one of these has not followed a rotation yet, and an update moves it on.

| Fingerprint | Signed releases |
|---|---|
| `SHA256:msQ02X7UFfotEHfGWtElonM/WEQxCXCMBdLhBAjsX88` | up to 0.55.0 |

## Where a machine keeps it

| File in `/srv/app/istota/` | Holds | Written by |
|---|---|---|
| `allowed_signers` | The one key the machine accepts | `provision.sh`, `trust-signer`, and an update that follows a rotation |
| `host.env`, as `RELEASE_SIGNING_KEY` | The key `provision.sh` writes to `allowed_signers` | The first install, `trust-signer`, and an update that follows a rotation |
| `release-key-history` | One line per change of key | `provision.sh`, `trust-signer`, and an update that follows a rotation |

A Mac with the local VM keeps the key in `~/.config/istota-stack/<instance>.env`, as `SIGNING_KEY`. It takes over the VM's key when rotation records lead to it from the recorded one and the Mac has checked their signatures, or when you give the key to `trust-signer` or `create --signing-key` on the Mac. Any other key gets a warning and is not recorded.

`istota-stack release-key` prints the key, its fingerprint, the last rotation the machine followed and every key it has retired. It changes nothing.

`install.sh --server` run again with a different key is refused, unless that key is one the machine already moved away from.

## What is checked

`install.sh` and `istota-stack update` check the tag with `git verify-tag` against `allowed_signers` alone. Git's global and system configuration is not read, and OpenPGP and X.509 verification are off. They refuse, before anything from the checkout runs:

- a branch
- a lightweight tag
- an unsigned tag
- a tag signed by another key
- a tag signed by a [key retired on that machine](#retired-keys). A key that the machine's history retired is refused even when `allowed_signers` holds it
- a tag ref that points at another release's tag object

With no tag named, both take the newest `vX.Y.Z` tag and check it the same way, even when the machine already runs it. When it fails, they stop, and never fall back to an older tag.

`istota-stack update --unsigned` is the only way past the check, and only for that run.

The annotation of a release's tag ends with one line for each file that a Mac takes from the release (`host/mac/istota-stack`, `host/mac/istota`, `host/lima/istota.yaml`):

```
istota-mac-sha256 <SHA-256 digest> <path>
```

The Mac checks the tag's signature and these digests before it [replaces its copies](cli/istota-stack-on-the-mac.md#setup-and-update).

## Rotation records

A rotation is three files in the repository's `host/release-keys/`. A release carries every rotation made before it.

| File | Holds |
|---|---|
| `NNNN.rotation` | Exactly four lines: `istota-release-key-rotation 1`, `sequence N` (the number in the file name, counted from 1), `from` with the outgoing key's SHA-256 fingerprint, and `to` with the incoming key as one bare public key line |
| `NNNN.rotation.from.sig` | The outgoing key's signature over those bytes |
| `NNNN.rotation.to.sig` | The incoming key's signature over those bytes |

Both signatures are made with `ssh-keygen -Y sign` in the `istota-key-rotation` namespace. Nothing else uses that namespace, so a signature on a tag or on an images manifest cannot stand in for a rotation. The incoming key's signature shows that someone holds its private half, so a mistyped `to` line cannot move machines to a key nobody has.

`scripts/rotate-release-key.sh` writes the next record.

## How an update follows them

`istota-stack update` with a signed tag reads the records out of that tag's own tree, after the fetch and before it checks the tag. The installed `istota-stack` does the reading, so a tag cannot bring its own verifier.

1. It starts from the key in `allowed_signers`.
2. It takes the records in sequence order. A record whose `from` is the current key and whose two signatures verify makes its `to` the current key. Several rotations are followed in one update.
3. It skips records it has followed before, and records for another key, such as a fork's. When the machine's history retired the current key, a record is followed only to the key that replaced it there. Any other is refused.
4. It checks the tag against the key it reached, which must not be a retired one.
5. Only if the tag passes does it write the new key to `host.env`, then one line per record to `release-key-history`, then the key to `allowed_signers`. Each step is logged as `release key rotated: <old fingerprint> -> <new fingerprint> (record N)`.

The walk stops at the first record that:

- is missing a signature
- does not parse
- has a format version it does not know. The message says that the release needs a newer `istota-stack`
- breaks the sequence
- is over 16 KiB
- is not a regular file

It also stops after 100 records.

A tag that fails is refused with exit 65, and none of the three files changes. When the walk stopped, its reason is printed before the refusal. An update stopped between two of the writes is finished by the next update, or by `provision.sh`.

`update --unsigned` and `rollback` never read records. A first install follows them as an update does: `install.sh --server`, `host/cloud-init.yaml` and the Lima template for a Mac carry the same code, so an old installer still installs the newest release.

A machine whose `istota-stack` is older than 0.55.0 cannot follow records.

## The history file

`release-key-history` is root's, with mode 0644. Each line has five fields:

| Field | Value |
|---|---|
| Sequence | The record's number, or `-` for a change that came from no record |
| From | The outgoing key's fingerprint |
| To | The incoming key's fingerprint |
| Time | UTC |
| Source | `rotation`, `trust-signer` or `provision` |

A line that does not parse is skipped with a warning. The file is in no backup, and not in `host.env`, because a restore puts a backup's `host.env` over the live one.

## Retired keys

A key is retired when either is true:

- a line in the history moved away from it, and no later line moved back
- a record in the release the machine runs moved away from it, and `allowed_signers` does not hold it. So a new VM, or one a restore built, still refuses the keys its release rotated away from

| Who | With a retired key |
|---|---|
| `provision.sh` | Never writes one to `allowed_signers`. When `host.env` names a retired key and `allowed_signers` a current one, as after a restore from an older backup, it keeps `allowed_signers` and writes that key back to `host.env`. When both are retired it writes nothing and warns |
| `istota-stack update` | Refuses with exit 65 a tag or an images manifest that a retired key signed, and names `trust-signer`. So does `rollback`, when it has to check the signature. When `allowed_signers` holds a retired key, every signed release is refused until `trust-signer` sets the current one, unless a rotation record leads from it to the key that replaced it |
| `istota-stack trust-signer` | Refuses it, and names the record or change that retired it. `trust-signer --force KEY` writes it anyway, and the key is current again |
| `install.sh --server`, run again | Keeps the machine's key, with a warning, when `--signing-key` names a key this machine retired. A key the machine never trusted is refused |
| The [management role](../how-to/operate/manage-a-vm-with-ansible.md) | Writes its key to `host.env` only until the machine can answer `istota-stack release-key`. After that, its key changes nothing when it is the machine's key or a retired one, and is trusted with `trust-signer` otherwise |
| The Lima template on a Mac | Keeps `host.env`'s key when its own was retired, on a boot that runs its provisioning again |
| The Mac's `istota-stack` | Records the VM's key after `create`, after `update` and when it syncs the deployed release, by [the Mac's own check](#where-a-machine-keeps-it). It does not check a release or follow a record with a key that a published rotation replaced. When no VM can be read and the recorded key is one a published rotation replaced, it uses the project key it carries and says so. Its list of replaced keys comes from the same verified release as that key |

## Rollback

`update` records the tag object it installed, as `ISTOTA_TAG_OBJECT` in `.env`, and moves the previous one to `ISTOTA_PREVIOUS_TAG_OBJECT`.

| The older release's tag | `rollback` |
|---|---|
| Its ref still names the recorded object | Switches without checking the signature again. A release signed by a retired key can be reached this way, and the retired key is not trusted again |
| Its ref names another object | Refused with exit 65 |
| No object was recorded, or the record names another tag | Checked against the current key. After a rotation that refuses a tag signed by the old key, and the message names `istota-stack update --unsigned <tag>` as the explicit way to install it |

A `restore` keeps the machine's own object lines over those in a backup's `.env`. The object IDs are SHA-1, which is no weaker here than the tag signature, since that covers a SHA-1 commit ID.

## What a rotation does not do

- It is only as safe as the outgoing key at the moment of rotation. A later format version reserves a second signature from an offline root key. Today's code stops at such a record.
- It does not revoke a compromised key. Replace one with `trust-signer` on each machine.
- A key replaced with `trust-signer` is retired on that machine alone. No record says so, and the history is in no backup, so a new VM restored from an older `host.env` trusts the old key again. A Mac records the new key when `trust-signer` is run there.
- On a Mac, it does not help a VM that was rolled back to a release signed by the old key, destroyed, and restored from that release's directory. That restore is refused, because the Mac checks the directory against the new key.

## Used by

- [How to verify and rotate the release key](../how-to/operate/verify-and-rotate-the-release-key.md)
- [How to update Istota](../how-to/operate/update.md)
- [How to install Istota on a server](../how-to/install/install-on-a-server.md)
