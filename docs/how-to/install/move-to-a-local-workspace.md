---
sidebar_label: Move to a local workspace
---

# How to move to a local workspace

This guide shows you how to move an install's files out of Nextcloud and onto the machine that runs Istota. It applies when the workspace is in the bot's Nextcloud files, which `host.env` records as `STORAGE=nextcloud`. Talk and the `nextcloud` skill stay connected to your Nextcloud.

The Nextcloud copy is left in place, so you can [go back](#going-back). [Storage](../../reference/stack.md#storage) describes the two modes, and [Nextcloud](../../reference/nextcloud.md#the-skill) says what each means for the `nextcloud` skill.

Tell your users before you start. After the move, changes they make in their Nextcloud folder no longer reach Istota.

## Before you start

Run a dry run first. It stops nothing and writes nothing but the report, and lists what the copy would skip:

```bash
istota-stack localize-workspace --dry-run
```

The report is `/data/workspace-localize-report.json` in the state directory, and the same summary is printed. The copy skips anything that is not a regular file or a directory: a symlink, a FIFO, a socket or a device. It never follows a symlink, so a link a task left in a user's folder is not copied, and neither is what it points at.

Check that the VM's disk has room for the workspace in `/srv/app/istota/data`. The dry run prints the bytes it would copy for each top-level folder, and `istota doctor`'s `runtime.workspace_disk` warns once the disk is low.

## Running it

```bash
istota-stack localize-workspace
```

It stops the stack, copies the files, changes the config, writes a `MOVED.md` note into each user's Nextcloud folder, turns the Nextcloud mount off and starts the stack again. [`localize-workspace`](../../reference/cli/istota-stack.md#what-localize-workspace-does) lists each step. If it warns that a file was still waiting to upload when the mount stopped, that file is only in the mount's local cache. It uploads if you start the mount again.

The copy ends in one of four ways:

| Exit | Meaning | What happens next |
|---|---|---|
| 0 | copied | the config, `host.env` and the stack move on |
| 1 | refused, nothing written | the verb stops; the stack is down |
| 2 | copied, with entries skipped | the verb asks before changing the config, or stops when there is no terminal |
| 3 | an I/O error partway | the verb stops; the report says how far it got |

When the copy skipped entries, read them first. To go on without a terminal, pass `--resume --accept-skipped`.

An interrupted move leaves the stack down and `config.toml` unchanged. Either run it again with `--resume`, which keeps files already copied with the same size and modification time, or run `istota-stack up` to go back to the mount.

`--resume` keeps every file already in `/data/workspace`, including ones the mount does not have. A VM that ran with a local workspace before it moved to the mount has such leftovers, and the move refuses to start over them without `--resume`. If they are stale, move them aside before the move rather than passing `--resume`:

```bash
istota-stack compose run --rm --no-deps -T --entrypoint istota-drop daemon \
    mv /data/workspace /data/workspace.before-move
```

`--no-note` skips `MOVED.md`.

## A VM the management role manages

This applies only when the optional Ansible management role manages the VM. Then `istota apply` writes `config.toml` from the role's plan, and the next play would undo an edit made on the VM. The verb refuses that config and names this route instead:

1. On the VM, copy the files and leave the stack down:

   ```bash
   istota-stack localize-workspace --copy-only
   ```

   `--copy-only` writes no `MOVED.md`, since the config has not moved yet and the play turns the mount off afterwards. Tell your users that their bot folder in Nextcloud is now a frozen copy.

2. In the role's variables, set `istota_storage: local`, leave `workspace_mount_path` out of the `config` of `istota_plan`, and set `workspace_path = "/data/workspace"` and `[nextcloud] auto_share_bot_dir = false` there. Run the play. If the stack is still down afterwards, run `istota-stack up`.
3. Once the stack is up, rebuild the memory search index:

   ```bash
   istota-stack exec istota workspace reindex --forget-root /mnt/shared
   ```

### If it is refused and there is no plan

An older version put the plan's header on a `config.toml` that was changed on the Configuration page or imported from another install. The verb recognizes a change from the page while the page's history still has it, which is 180 days, and if the file was not edited since. Otherwise it is refused like a plan's file. If you keep no plan for this install, delete the comment lines at the top of `/srv/app/istota/config/config.toml` and run the verb again.

## After the move

Check that `istota doctor` ends with no `FAIL`, that your files are in the web UI under Files, and that the bot answers a message.

Users reach their files in the web UI, under Files. Their bot folder in Nextcloud stays as it was on the day of the move, and the share that showed it to them is left in place. A change made there after the move does not reach Istota.

Back up `/srv/app/istota/data`, which now holds the workspace as well as the databases. See [how to back up the stack](../operate/back-up-the-stack.md#if-the-files-are-on-the-server).

## Going back

The Nextcloud copy is unchanged apart from `MOVED.md`, so returning to the mount is a config change:

1. `istota-stack down`.
2. Copy `config/config.toml.pre-localize` back over `config/config.toml` (as uid 10001, or `chown 10001:10001` afterwards).
3. Set `STORAGE=nextcloud` in `/srv/app/istota/host.env` and run `/srv/app/istota/src/host/provision.sh`, which starts the mount again.
4. Remove the `MOVED.md` notes, which would otherwise tell users their edits are ignored. A `MOVED.md` that is not a note the move wrote is left alone:

   ```bash
   istota-stack compose run --rm --no-deps -T --entrypoint istota-drop daemon \
       istota workspace moved-note --from /mnt/shared --remove
   ```

5. `istota-stack up`.
6. Remove the memory search entries that name the local copy, which stays in the state directory and is not bound into a task on the mount:

   ```bash
   istota-stack exec istota workspace reindex --forget-root /data/workspace
   ```

   It builds the index on the mount again in the same step. While the mount is not there it changes nothing and says so: run it again when the mount is back.

Anything written to the local workspace after the move is not copied back.

## Related

- [`istota-stack` on the VM](../../reference/cli/istota-stack.md)
- [The workspace](../../reference/files/workspace.md)
