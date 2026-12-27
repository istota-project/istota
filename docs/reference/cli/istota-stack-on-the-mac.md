---
sidebar_label: istota-stack on a Mac
---

# istota-stack on a Mac

On a Mac, `istota-stack` makes and controls the virtual machine that Istota runs in, and passes everything else on to [the VM's own `istota-stack`](istota-stack.md). The [command-line install](../../how-to/install/install-on-a-mac-from-the-command-line.md) puts it and `istota` into `~/.local/bin`.

Run it as yourself, never with `sudo`. The VM is the Lima instance `istota`, or the one that `ISTOTA_LIMA_INSTANCE` names.

## Verbs

| Verb | What it does |
|---|---|
| `create` | Makes the workspace folder and the VM, and sets Istota up in it. See [Create](#create) |
| `start` | Starts the VM, and the stack with it |
| `stop` | Stops the stack, for at most 60 seconds, and then the VM |
| `status` | Shows the VM, the release, the containers and the folder |
| `open` | Opens the web UI in the browser, or with `--files` shows the workspace in Finder |
| `shell` | Opens a shell in the VM |
| `autostart` | `on` or `off`: whether the VM starts when you log in |
| `set-port` | Moves the web UI to another port. See [Start, port and size](#start-port-and-size) |
| `size` | Prints what the Mac has and what the VM may take, as `KEY=VALUE` lines |
| `set-size` | Changes the VM's CPUs, memory or disk |
| `allow-host-port` | Lets containers reach one TCP port of programs on the Mac. See [Ports between the Mac and the VM](#ports-between-the-mac-and-the-vm) |
| `deny-host-port` | Takes that back |
| `setup` | Runs the VM's setup, in the terminal or with `--web` in the browser |
| `update` | Runs the VM's update, and then brings this command up to the same release. See [Setup and update](#setup-and-update) |
| `apply` | Applies a plan that is on the Mac |
| `import-bare-metal` | Takes an export folder that is on the Mac |
| `restore` | Makes a new VM from the backups in the workspace. See [Restore](#restore) |
| `import-standalone` | Moves a standalone install into the VM. See [Import a standalone install](#import-a-standalone-install) |
| `destroy` | Deletes the VM. See [Destroy](#destroy) |

Every other verb runs in the VM, as root, with the same arguments and the same exit code: `istota-stack logs`, `istota-stack rollback` and so on. `trust-signer` also [records the key on the Mac](../release-signing.md#where-a-machine-keeps-it). For `apply` with its `--secrets-file`, and for `import-bare-metal`, the file is copied into the VM for the call and deleted there afterwards.

[`public-address`](istota-stack.md#the-public-address) is passed on too. It asks for the tunnel's token in the Mac's terminal, or reads it from stdin. The file of `--token-file` is one in the VM.

`istota` on the Mac is [`istota`](istota.md) in the daemon's container.

## Exit codes

A verb that ran in the VM returns the VM's code. Otherwise:

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | Refused or failed |
| 64 | A usage error |
| 65 | A release folder whose signature does not match |
| 69 | `limactl` is missing or older than 2.3 |
| 78 | A folder, a port, a size, this Mac, or a key in the Keychain was refused |

## Create

```bash
istota-stack create [--workspace DIR] [--port N] [--cpus N] [--memory GIB] [--disk GIB] [--adopt] \
    [--tag TAG] [--signing-key KEY] [--repo DIR | --appliance DIR] \
    [--terminal-setup | --no-setup | --web-setup-in-app]
```

### Create options

`install.sh --local` takes the same options.

| Option | Default | Effect |
|---|---|---|
| `--workspace DIR` | `~/Istota` | The workspace folder |
| `--port N` | `8080` | The port of the web UI, from 1024 to 65535 and not 6080 or 9223 |
| `--cpus N` | `4` | At most what the Mac has |
| `--memory GIB` | `4` | In whole GiB. At least 2 stay for macOS |
| `--disk GIB` | `40` | The most the disk grows to. At least 10 |
| `--tag TAG` | the newest release | The release to install |
| `--signing-key KEY` | the project's key | The key that releases are verified against |
| `--adopt` | off | Takes a folder that already holds files. **The bot can then read and change them** |
| `--terminal-setup` | off | Asks the setup questions in the terminal |
| `--no-setup` | off | Stops before the questions |
| `--web-setup-in-app` | off | Prints the address of the setup page as `ISTOTA_SETUP_URL=<url>` and opens nothing |
| `--repo DIR` | none | Installs from a checkout, which the VM can read and not write |
| `--appliance DIR` | none | Installs from an unpacked release folder, without the network. A release older than the last one is refused |

A second run takes the options of the first. They are in `~/.config/istota-stack/<instance>.env`, or below `$XDG_CONFIG_HOME`.

### What create refuses

Before it makes anything, it refuses:

- a folder in iCloud Drive or another cloud folder (`~/Library/Mobile Documents`, `~/Library/CloudStorage`), where a file can be a placeholder that the VM reads as empty
- a folder under `~/Documents`, `~/Desktop` or `~/Downloads`, which macOS does not let Lima read
- `~/.istota`, the folder of a standalone install
- your home folder, `/`, a folder that contains `~/.lima` or `~/.ssh`, and one inside either
- a folder with files and without the marker `.istota-workspace`, unless `--adopt` is given
- a port that another program uses
- a new VM with less than 25 GiB free on the Mac

A link is followed first, and capitals make no difference. A folder on an external disk is allowed.

### What create does

1. Makes the folder and its marker, `.istota-workspace`.
2. Makes and starts the VM, which verifies the release and runs its `host/provision.sh`.
3. Writes the VM's `host.env`: `STORAGE=host-folder`, `INGRESS=local`, `HOST_LOOPBACK_BLOCK=1`, `HOST_GATEWAY_ADDR=192.168.5.2` and `LOCAL_FORWARD_PORT`.
4. Builds the images with the VM's `istota-stack update`.
5. Runs the setup and starts the stack.
6. Brings this command up to the same release, as [`update`](#setup-and-update) does, copies the master key into your login Keychain (service `istota.local`, account `secret-key-<instance>`), and prints a one-use link for your password. A link that is not at `http://127.0.0.1:<port>/`, or at `localhost` with the same port, is not shown.

A failed step is printed with its command and its last 20 lines. Run `create` again, and it goes on from there with the release that is installed, unless you give `--tag`. When the Keychain holds an earlier VM's key, `create` leaves that item and stores the new key as `secret-key-<instance>:2`, or the next number that neither the Keychain nor the folder's older backups use. **The backups in the folder can only be read with their own key**, so do not delete the old item. [Which key opens a backup](../backups.md#which-key-opens-a-backup-on-a-mac) says how they are told apart.

## Start, port and size

```bash
istota-stack start
istota-stack stop
istota-stack status
istota-stack open [--files]
istota-stack shell
istota-stack autostart on|off
istota-stack set-port N
istota-stack set-size [--cpus N] [--memory GIB] [--disk GIB]
istota-stack size
```

- `open --files` selects your folder under `Users` in Finder, or `Users` itself when there are several. It refuses with 78 when `Users` is a link.
- `start` refuses with 78 when another program uses the web port. It warns about 6080, the port of the browser's console.
- `set-port` changes the port and keeps every other setting. Comments in `config.toml` are lost; the old file stays in the VM as `config.toml.bak.<time>`. Addresses with the old port stop working. It refuses with 78 a port in use, 6080 and 9223, and a VM whose release is too old to change the port alone. Update that VM first. A [public address](istota-stack.md#the-public-address) through the stack's own tunnel is not affected. A front of your own has to be pointed at the new port.
- `set-size` keeps what you do not give. **A disk can grow and never shrink.**
- `set-port` and `set-size` restart a VM that runs. `set-port` starts a stopped one for the change and stops it again. Both can be run again after a failure.

### Ports between the Mac and the VM

The Mac forwards two ports of the VM to its own `127.0.0.1`: the web port and 6080, the [browser's console](../stack.md#the-browser-container). Nothing else that listens in the VM is on the Mac.

```bash
istota-stack allow-host-port N
istota-stack deny-host-port N
```

The VM cannot reach programs that listen on the Mac's `localhost`. `allow-host-port` opens one port to containers, for a model server on the Mac for example. **Every task can then use it.** The browser and a devbox cannot.

Two settings are behind this. The VM's firewall lets containers through to the listed ports only. Lima's `networkOpts.hostLoopback` is on while at least one port is allowed. **While it is on, root in the VM reaches every program on the Mac's `localhost`, not only the listed ports.** `deny-host-port` for the last port turns it off.

- Lima takes the setting only while the VM is stopped. The first port allowed and the last one denied therefore restart the VM. The ports between them do not.
- The VM has to be running for both commands. Both can be run again after a failure.
- The list is kept on the Mac, as `HOST_PORTS` beside the options of `create`. Writing `HOST_LOOPBACK_ALLOW` in the VM's `host.env` does not turn the Lima setting on.
- A VM made by `create` or `restore` has no port allowed.
- An existing VM takes both settings at its next `stop` or `start`, or when `set-port` or `set-size` restarts it. The ports in its `host.env` stay allowed. When the VM is stopped and its ports are not known yet, `start` closes the forwards and reads the ports, and the following `stop` does the rest. `status` has a `Network:` line until then.
- A VM with `HOST_LOOPBACK_BLOCK` other than `1` in its `host.env`, and no list on the Mac yet, keeps its access to every program on the Mac's `localhost`. The `Network:` line says so.
- With a Lima older than 2.3, an existing VM still starts and stops, without the settings, and `status` says so. A VM that was made with Lima 2.3 needs that version.

This does not cover the Mac's address in the local network. A program on the Mac that listens on all addresses is reachable from the VM there. A proxy in the Mac's network settings that listens on `localhost` cannot be reached from the VM.

## Setup and update

```bash
istota-stack setup [--web] [--force] [OPTIONS]
istota-stack update [TAG]
istota-stack update --appliance DIR          # for a VM made with --appliance
```

`setup --web` opens the page once it answers. Ctrl-C ends it and puts the old setup back. `--appliance DIR` must be in the same releases folder that the VM was made with, and is refused with 78 otherwise. What `--force` resets is under [the VM's setup](istota-stack.md#setup). `update` takes the [options of the VM's `update`](istota-stack.md#update-and-rollback).

After `update` and `create`, the Mac replaces `istota-stack`, `istota` and the VM's template with the copies of the release that the VM runs. It first checks them itself: the release's tag has to be signed by the key [recorded on the Mac](../release-signing.md#where-a-machine-keeps-it), and the tag has to name the digest of each file. When one of them does not match, all three stay as they are. They also stay when the release:

- was installed with `--unsigned`
- has no digests in its tag
- is older than the one the Mac's copies are from

The output then says `the Mac scripts were not changed` and why. The update in the VM still counts, and the exit code is 0. To bring the three files up to date without the VM:

```bash
curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh | bash -s -- --local --scripts-only
```

It takes them from `main`, or with `--tag TAG` from that release, and makes or changes no VM.

## Restore

```bash
istota-stack restore [--date YYYY-MM-DD] [--force] [--no-start] [the options of create]
```

**It deletes the VM and makes a new one**, with the settings and databases of a backup in the workspace. What is in the VM and newer than the backup is lost. It first checks the marker, the backups, the key in the Keychain, the options and the free space, that the Keychain has a copy of the VM's own key, that one key opens both the settings and the databases, and that the backup's date and form are ones [the VM's restore](../backups.md#what-istota-stack-restore-does) takes. Then it asks for the VM's name.

| Option | Effect |
|---|---|
| `--date YYYY-MM-DD` | The backup of that day. Without it, the newest |
| `--force` | Accepts a backup whose database is empty, that is dated in the future, or that is not encrypted while others in the workspace are |
| `--no-start` | Leaves the stack stopped, also at the next boot, and off the network until `istota-stack hold off`. `istota-stack create` lets it start with the VM again |

It takes the recorded options of `create`, and installs the release that the VM last ran. It refuses with 78 when the running VM trusts a key that the Mac [cannot vouch for](../release-signing.md#where-a-machine-keeps-it), unless you give `--signing-key`, and when the VM runs an unsigned release that this Mac never asked for, unless you give `--tag`. A VM made with `--appliance` is replaced from a release in its releases folder instead, whichever release and key the VM reports. `--port` cannot differ from the backup's. The ports of the Mac that containers may reach (`allow-host-port`) and the other settings that [a restore leaves alone](../backups.md#the-settings-a-restore-takes) are listed at the end. The credentials of the install (the key for the model, passwords for mail and Nextcloud) are not in the backups. Write them again with `istota-stack put-files`. Do not run the setup again for this: with `--force` it resets restored settings that no question covers. [How to back up and restore a Mac install](../../how-to/operate/back-up-and-restore-a-mac-install.md#restore) has the steps.

## Destroy

```bash
istota-stack destroy [--force] [--purge]
```

**It deletes the VM with its database and settings.** It asks for the VM's name. The workspace folder and the key in the Keychain stay, and `restore` can make a VM from them. The saved options stay too, except the release and the release key. A new VM takes the newest release and the project's key, unless you give `--tag` and `--signing-key`. A VM from a checkout keeps `--repo`, and one from `--appliance` its release directory. A `restore` refuses backups that are newer than the release it installs.

It refuses when the Keychain has no copy of the master key, or when the running VM has another one. `--force` skips that check. The backups are then lost if you have no other copy of the key.

**`--purge` also deletes the workspace folder with every file and backup in it, the key and the saved options.** It first prints what it will delete. It keeps a folder without its marker, one that is reached through a link, and one that another VM uses, and with the folder also the key. It deletes only the key of the VM it removes, and keeps that one too when another install of the same name may need it. It names the items of earlier VMs that it leaves. It keeps the key of a VM whose folder it cannot find, too.

When `--purge` keeps the folder, it makes the same check of the key as `destroy`, and refuses with 78 before it deletes anything. `--force` skips that check too. **The backups in the kept folder are then lost if you have no other copy of the key.** To copy the key of a running VM into the Keychain, run `istota-stack create`. `--purge` asks for the VM's name with `--force` too.

## Import a standalone install

```bash
istota-stack import-standalone [--from DIR] [--config FILE] [--dry-run] [the options of create]
```

It moves an old install in `~/.istota` into the VM, and leaves the old one as it is. Without a VM, it makes one. `--dry-run` needs a VM that runs, and changes nothing.

It refuses with 78 while the standalone install runs, and when a file it needs is missing. When there is a VM, it also refuses one that already has another master key, and an option of `create` that differs from how the VM was made. At the end it runs `istota doctor` in the VM, and returns 1 when a check fails. Run it again after a failure: it goes on, and does nothing twice. 2 means that a part was not imported.

[How to move from the standalone install](../../how-to/install/move-from-the-standalone-install.md) has the steps and says what is moved.

## Used by

- [How to install Istota on a Mac from the command line](../../how-to/install/install-on-a-mac-from-the-command-line.md)
- [How to manage the Mac VM](../../how-to/operate/manage-the-mac-vm.md)
- [How to back up and restore a Mac install](../../how-to/operate/back-up-and-restore-a-mac-install.md)
