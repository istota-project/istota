---
sidebar_label: Keep the settings in a file
---

# How to keep the settings in a file

This guide shows you how to export the settings of an install and its users as one file, a plan, and how to apply such a file to the same install or another one. With it you can keep settings in a repository, or change many at once.

A plan is not a backup. It holds no credentials, history, files or sign-ins. To be able to rebuild an install, [back up the stack](back-up-the-stack.md).

The commands are for a server. On a Mac, leave out `sudo`: `istota` and `istota-stack` pass them on to the VM.

## Save the settings

```bash
(umask 077; sudo istota snapshot > new.toml) && mv new.toml settings.toml
```

After a refusal the message is on the screen, and an earlier `settings.toml` stays as it was.

Do not use the `-o` option here. On the stack it writes the file inside the container.

Treat the file as private. The credentials in the settings read `<unchanged>`, but the text of prompts and commands is copied as it is and is not searched for secrets, and names and addresses are there. Read it before you give it to anyone or commit it.

For some users only, without the settings of the install, add `--user alice`, more than once if you need to.

## See what a plan would change

```bash
sudo istota-stack apply settings.toml --dry-run
```

The plan has to be the first argument. This writes nothing and prints a JSON document with every operation it would do. The exit code says the rest:

- **0**: the install already has these settings.
- **2**: there are changes to make. This is not an error, so a script has to accept it.
- **1**: the plan was refused. `errors` in the document names the field.

Look at the operations before you go on:

- **`[config]` replaces the whole `config.toml`.** A setting that the plan does not have goes back to its default, and comments are lost.
- **A plan brings back old values.** Whatever a user changed in Settings since the snapshot is overwritten. They get a notification that names the fields.

If you want to change a few things only, delete the rest from the plan. A section or a user that is not in it is left alone.

## Apply it

```bash
sudo istota-stack apply settings.toml --backup 10
```

`--backup 10` keeps the present `config.toml` as `config/config.toml.bak.<time>`, with the newest ten such files. **Without it no copy is kept.** It covers `config.toml` only. To be able to go back on users' settings, take a snapshot first, under another name than the plan you are about to apply:

```bash
(umask 077; sudo istota snapshot > before.toml)
```

The stack restarts once, if [one of the changes needs it](../../reference/settings-plan.md#commands), and that interrupts running tasks. To choose the moment yourself, add `--no-restart`. The restart is then taken by the next `apply` without that option, or do it with `sudo istota-stack down && sudo istota-stack up`.

Exit codes are the same: 0 and 2 are success, 1 is not.

## Include credentials

A plan names a user's credentials and never holds their values. Those go into a second, private file:

```json
{"users": {"alice": {"karakeep": {"api_key": "the key"}}}}
```

1. Name the same credential in the plan. In `[users.alice]`:

   ```toml
   secrets = [{ service = "karakeep", keys = ["api_key"] }]
   ```

2. Make the file private: `chmod 600 credentials.json`. One that others can read is refused.
3. Add `--secrets-file credentials.json` to the dry run, and then to the real one.
4. Delete the file, or keep it in a password manager.

Only [some services](../../reference/settings-plan.md#credentials) can be set this way. The install's own credentials are files on the stack, which a plan cannot set: [replace them](manage-the-stack.md#replace-a-credential) instead.

## Remove what is not in the plan

By default, apply only adds and changes. To also delete the folders, briefings, jobs, checks and shared blocks that the plan does not list, use `--prune`. Look at the dry run first, and at every operation whose action is `delete`:

```bash
sudo istota-stack apply settings.toml --dry-run --prune
sudo istota-stack apply settings.toml --prune --backup 10
```

It deletes only within a list that the plan has. With `briefings = []` for Alice, it deletes all of her briefings. With no `briefings` at all, it deletes none, so to remove the last item of a list, leave the empty list in the plan. It never deletes a user. Nothing keeps what it deletes, so take a snapshot to `before.toml` first, as above.

`--prune --prune-secrets` deletes stored credentials too, in the services that a user's `secrets` names. A deleted credential cannot be brought back from a snapshot, which holds no values.

## Apply it to another install

The other install must be set up already, with its own storage. A plan cannot move the folders of an install, and refuses to try.

1. Take the snapshot with `--patch` where paths differ between the two: `--patch '/data/workspace=${WORKSPACE_ROOT}'`. When you apply it there, turn the placeholder into the path of that install: `--patch '${WORKSPACE_ROOT}=/data/workspace'`. Keep the single quotes.
2. Copy scripts, prompts and other files that the jobs use. The plan only names them.
3. Deal with each credential that reads `<unchanged>` in `[config]`. If the other install does not have it in its `config.toml`, it refuses the plan. Delete the line where that install has the credential as a file, or [supply the value](../../reference/settings-plan.md#the-credentials-file).
4. Do a dry run there, and then apply.

Group briefings need more: the group must exist, `--actor` names one of its owners, and a new one is created switched off. [Group briefings](../../reference/settings-plan.md#group-briefings) has the rules.

## Keep the settings in Ansible

If [the Ansible role manages the machine](manage-a-vm-with-ansible.md), it takes the plan from the inventory:

```bash
plan=$(ssh vm sudo istota snapshot --format ansible) \
  && printf '%s\n' "$plan" | ansible-vault encrypt --output inventory/group_vars/istota/istota_plan.json -
```

Keep the two steps. Piped straight into `ansible-vault`, a failed snapshot would replace the plan in your inventory with an empty file.

Set credentials beside it, from the vault:

```yaml
istota_plan_secrets:
  users:
    alice: {karakeep: {api_key: "{{ vault_alice_karakeep }}"}}
```

A play replaces changes made on the Configuration page. If someone changed something there, take the snapshot again before the next play. To close that page to changes, set `managed: true` under `meta` in the plan.

## If an apply fails

- **It exits 1 and prints no JSON document**: the images are older than the `istota-stack` command. Run `sudo istota-stack update` first.
- **Nothing was written** when the result has `partial` as `false`. Most refusals are of this kind. Correct the field that `errors` names, and run it again.
- **Some of it was written** when `partial` is `true`. The document lists what was completed, what failed and what was skipped. The stack was not restarted. Correct the cause, apply the same plan again, then restart the stack.
- **`state_changed`** means that someone changed a setting in the meantime. Run it again.
- **An old `config.toml`** is put back [as after a change from the web](change-configuration-from-the-web.md#if-istota-does-not-come-back-or-you-cannot-sign-in).

## Check that it worked

Run the dry run again, with the same options. It exits 0 and reports no changes. Then run `sudo istota doctor`.

## Related

- [Settings plans](../../reference/settings-plan.md)
- [About configuration](../../explanation/configuration.md)
- [How to manage a VM with Ansible](manage-a-vm-with-ansible.md)
