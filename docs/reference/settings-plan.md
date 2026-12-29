---
sidebar_label: Settings plans
---

# Settings plans

A settings plan is a [TOML 1.1](https://toml.io/en/v1.1.0) or JSON document with the settings that an install should have. `istota snapshot` writes one, and `istota apply` compares it with the install and makes the changes.

## Commands

| Command | Effect |
|---|---|
| `istota snapshot` | Prints the present settings as a plan. Messages go to stderr |
| `istota apply -f PLAN` | Applies a plan. `-f -` reads it from stdin, as JSON when it starts with `{` and as TOML otherwise |
| `istota-stack apply PLAN` | The same for the stack, with a restart when a change needs one. `PLAN` is the first argument |

Both `istota` commands need the name of the configuration file, in `-c` or `ISTOTA_CONFIG_PATH`. On the stack it is set.

| Option of `snapshot` | Effect |
|---|---|
| `--format toml\|json\|ansible` | TOML by default. `ansible` is JSON under the key `istota_plan` |
| `-o FILE` | Writes a file with mode 0600, only after everything was read. A link or a special file is refused |
| `--user USER` | Only this user, without the settings of the install. Repeatable |
| `--no-meta` | Leaves out `[meta]` |
| `--patch SOURCE=DEST` | [Rewrites paths](#path-patches). Repeatable |

| Option of `apply` | Effect |
|---|---|
| `--dry-run` | Checks everything against the install and reports the changes. Writes nothing |
| `--check` | Checks the structure and the types only, without looking at the install. With `--json`, the answer is JSON |
| `--format text\|json` | How the result is printed |
| `--backup N` | Keeps the replaced `config.toml` as `config.toml.bak.<UTC time>`, and the newest `N` of those. `N` is at least 1. Without it, no copy is kept |
| `--user USER` | Only this user of the plan, without the settings of the install. Repeatable |
| `--prune` | [Deletes](#pruning) what the plan's lists leave out |
| `--prune-secrets` | Deletes stored credentials that the plan leaves out. Needs `--prune` |
| `--secrets-file FILE` | [Values of credentials](#the-credentials-file) |
| `--patch SOURCE=DEST` | [Rewrites paths](#path-patches). Repeatable |
| `--actor USER` | Whose authority a change of a group briefing uses |
| `--continue-on-error` | Goes on with the other users when one fails. A plan that is refused beforehand is still refused |
| `--input-format plan\|role-vars` | `role-vars` reads the variables of the Ansible role instead of a plan |

`istota-stack apply` takes the same options. It always prints the result as JSON on stdout and its own messages on stderr. It adds `--no-restart`, which leaves a restart that is needed to the next `apply` without the option. New values of credentials, the content of briefings, `CRON.md` and `HEARTBEAT.md` need no restart. The plan and the credentials file are read on the machine, and on a Mac, on the Mac. The credentials file must be a regular file with mode 0600.

## Exit codes

| Code | `apply` | `apply --check` | `snapshot` |
|---|---|---|---|
| 0 | Nothing to change | Valid | Written |
| 1 | Refused or failed | Refused | Refused. Nothing was written |
| 2 | Changed, or with `--dry-run` would change | | |

## The document

| Table | Holds |
|---|---|
| `[meta]` | About the plan |
| `[config]` | The whole of `config.toml` |
| `[users.<id>]` | A user |
| `[[shared_briefing_blocks]]` | Shared briefing blocks, by `name` |
| `[[group_briefings]]` | [Group briefings](#group-briefings), by `group_id` and `name` |

Every table is optional. A field that the schema does not know is refused, except inside `[config]`, where an unknown key is a warning. A value in `[config]` that Istota would discard is refused. `null` is refused: leave the field out. User ids that differ only in case are refused.

### `[meta]`

| Field | Default | Meaning |
|---|---|---|
| `version` | `1` | The only version |
| `managed` | `false` | Marks the configuration as managed by the plan, which makes it read-only on the [Configuration page](config-editor.md#managed-resources) |
| `source` | `"plan"` | The name shown as the manager, up to 64 characters. With `"snapshot"` and no `managed`, the mark stays as it is |

### `[users.<id>]`

| Field | Holds |
|---|---|
| `profile` | The user's settings |
| `profile_mode` | `"update"` (default) sets the given fields. `"managed"` also locks them in the web app, and releases the ones the plan no longer gives. `"seed"` writes a new user in full, fills only an empty SMS number or WhatsApp binding of an existing one, and releases every locked field |
| `permissions` | What the user is given beyond the default. The one permission is `develop`, which lets the bot [write code](skills.md#repositories) for them. The list is the whole set: `[]` takes everything away, and without the field nothing changes. An admin has them all and needs none |
| `enrollment` | WhatsApp: `number`, `bsuid`, or `clear = true` |
| `resources` | [Linked folders](configuration/modules-and-users.md#usersid): `type` (`"folder"`), `path`, `name`, `permissions` (`"read"` or `"readwrite"`), `extra` |
| `briefings` | `name`, `cron`, `title`, `conversation_token`, `output`, `enabled`, `blocks`. A new one with no `output` goes to `web`, or to `talk` when it has a `conversation_token` or the web app is off |
| `scheduled_jobs` | The jobs in the user's `CRON.md`, by `name` |
| `heartbeat` | `settings` and `checks` of the user's `HEARTBEAT.md` |
| `secrets` | The names of [credentials](#credentials): `service` and `keys` |

A user who does not exist is created. A user the plan does not name is left alone.

`profile` takes the settings of [`[users.<id>]` in `config.toml`](configuration/modules-and-users.md#usersid), apart from `resources` and `vault_path`, and these, which that table does not have:

| Field | Meaning |
|---|---|
| `language` | Language of Istota's own messages, such as `"pl"`. Empty is English |
| `document_languages` | Up to 3 [languages of the user's pictures and scans](languages.md#document-languages), such as `["pl", "de"]`. Empty follows `language` |
| `default_room` | The [default room](delivery-routing.md#the-default-room) |
| `relay_delivery` | Where questions from other users arrive |
| `calendar_delivery` | How events in Istota's calendar arrive |
| `quick_notes_folder` | Folder for quick notes |
| `weak_turn_scopes` | More skills that a text message may reach |

A briefing's block has `title`, `directive`, `render_mode`, `options` and `sources`, and a source has `kind`, `enabled` and `config`:

```toml
[[users.alice.briefings]]
name = "morning"
cron = "0 6 * * *"
conversation_token = "room123"
output = "both"

  [[users.alice.briefings.blocks]]
  title = "Today"
  render_mode = "structured"

    [[users.alice.briefings.blocks.sources]]
    kind = "calendar"
    config = {}

    [[users.alice.briefings.blocks.sources]]
    kind = "todos"
    config = { path = "istota/TODO.md" }
```

A heartbeat check can have `reset`, a list of `cooldown_minutes`, `interval_minutes` and, for `file-watch`, `max_age_hours`. It takes the check's own value away, so that the general one applies. It is not written to the file.

## How a plan is merged

| In the plan | Effect |
|---|---|
| A table that is absent | Left alone |
| `permissions` | Replaced whole, without `--prune`. Taking one away stops the user's running tasks |
| `[config]` | Replaces `config.toml`. A setting it lacks goes back to its default, and comments are lost |
| A field of `profile` | Set. An empty string or list clears it |
| An entry in a list with names | Changes the entry of that name, or adds it. Others stay |
| Blocks and sources of a briefing | Matched by position. Later ones stay. `options` and a source's `config` are replaced whole |

A user whose profile an apply changed gets a notification with the names of the fields, without values.

`CRON.md` and `HEARTBEAT.md` are rewritten, and the scheduler reads them on its next pass. A job that was suspended after failures stays suspended unless what it runs has changed.

A plan with anything besides `[config]` cannot also change `db_path`, `workspace_path`, `workspace_mount_path`, `temp_dir`, `module_data_dir`, `bot_name` or `repos_dir`.

## Pruning

`--prune` deletes the entries that a list in the plan does not have. It works inside the lists that are present only, and an empty list deletes all entries.

It never deletes a user, a profile, a group briefing, a job that belongs to a module, a folder that Istota sorts shared files with, history, or, without `--prune-secrets`, a credential. It refuses to delete a shared block that a briefing still uses, and an entry that a table in `config.toml` would bring back.

`--prune-secrets` deletes stored credentials in the services that a user's `secrets` names. `keys = []` deletes all of that service. A service that is not named is left alone.

## Credentials

A credential in `[config]` that has a value reads `<unchanged>` in a snapshot. When applied, it keeps the value that the install has in its `config.toml`, and is refused where there is none.

A user's stored credentials appear as names. The services are `karakeep`, `ntfy`, `provider_keys`, `feeds`, `overland`, `carto`, and those of skill plugins. Entries in Settings > Credentials, sign-ins and passwords that Istota generated are left out, with a message. A named credential that the install does not have, and that no value was given for, is a warning.

A credential inside a briefing's source or a folder's `extra` makes a snapshot refuse, with `embedded_briefing_credential` and the name of the field.

### The credentials file

TOML or JSON, with mode 0600. A link and stdin are refused.

| Field | Holds |
|---|---|
| `version` | `1` |
| `users` | User, then service, then key, with the value. Each must be named in the plan |
| `config` | A list of `path` and `value`. `path` is a list with one item for each level, and a number for a position in an array. The credential must be in the plan's `[config]` |

A credential of the install that has [a file of its own](stack.md#credential-files) or comes from an environment variable is refused here.

## Path patches

`--patch SOURCE=DEST` replaces the start of a path. Both are absolute, or start with a placeholder such as `${WORKSPACE_ROOT}`, which is kept as text and never expanded. The longest match wins, and each value is changed once. A patch that matched nothing is a warning.

It changes the settings that hold paths: folders in `resources`, `prompt_file` of jobs, paths in checks, paths in briefing sources, and path settings in `[config]`. It does not touch commands, prompts, addresses or credentials.

## Group briefings

| Field | |
|---|---|
| `group_id`, `name` | Which briefing. Neither can be changed |
| `title`, `cron`, `timezone`, `channel`, `enabled` | As in the web app |
| `generation_mode`, `generation` | How it is made |
| `excluded_user_ids` | Members who do not get it. `[]` clears it. New ones must be members |

A change needs `--actor`: an owner of the group, or an admin for the group of all users. A new briefing must have `enabled = false`. It can be switched on after its sources are approved. A plan cannot grant those approvals. `--prune` never deletes a group briefing.

## What a snapshot leaves out

- Values of credentials
- Sign-ins, WhatsApp bindings, consent and approvals for sources
- Tasks, messages, briefings that were made, and other history
- The files in the workspace, apart from the jobs and checks. Scripts and prompt files are only named
- The admins file, `host.env`, `.env` and the credential files

It does not search prompts and commands for secrets.

A snapshot is read twice. If a setting changed in between, it starts again once, and then refuses with `state_changed`.

## Errors

The JSON result has `changed`, `partial`, `restart_required`, `counts`, `operations`, `warnings` and `errors`. An error has a code and the path of the field, never the value.

A plan is checked completely before anything is written. After that, each part is written for itself, so a later failure leaves the earlier parts in place, with `partial` as `true` and exit code 1. `istota-stack apply` does not restart the stack then.

| Code | Meaning |
|---|---|
| `validation_error` | The value is not allowed. The path says which |
| `state_changed` | Someone changed the same settings in the meantime |
| `lock_timeout`, `db_busy` | Something else was writing |
| `target_roots_changed` | The plan moves storage and has other settings too |
| `prune_required` | `--prune-secrets` without `--prune` |
| `secret_service_not_provisionable` | The credential cannot be set by a plan, or its plugin is not installed |
| `secret_value_too_short` | The value has too few characters. A location token needs 32, unless it is the one already stored. On a new database nothing is stored, so replace a shorter one in the plan first |
| `unknown_user` | The user named with `--user` does not exist |
| `cron_file_invalid`, `heartbeat_file_invalid` | The user's file has a mistake, or a field that would be lost |
| `user_initialization_required_run_istota_init` | A user in `config.toml` is not in the database yet. Restarting the stack does it |

## Used by

- [How to keep the settings in a file](../how-to/operate/apply-and-snapshot-settings.md)
- [How to manage a VM with Ansible](../how-to/operate/manage-a-vm-with-ansible.md)
- [`istota`](cli/istota.md)
