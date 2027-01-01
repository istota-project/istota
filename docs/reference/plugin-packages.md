---
sidebar_label: Plugin packages
---

# Plugin packages

What a [skill plugin](../explanation/plugins.md) has to look like, what it may ask for, and what `istota-stack plugins sync` does with it. Most of these rules are checked, and a plugin that breaks one is not loaded. Not checked: a missing `__main__.py`, which gives only a warning, compiled files in the package, and whether the program checks the paths it is given. `istota doctor --only skills.plugins` says [which one](../how-to/extend/fix-a-plugin-that-does-not-load.md#doctor-gives-a-reason).

Istota checks names, layout and manifest. It does not check the code.

## The package

| Part | Rule |
|---|---|
| File name | `NAME-VERSION-TAGS.whl`. It begins with a letter or a digit, and has only letters, digits, `_`, `.`, `!`, `+` and `-` |
| Wheel | Pure Python. One top-level package and its `.dist-info`. No second package or module, no script, no `.pth` file |
| Entry point | One line or more in the group `istota.skills`, `<skill> = "<package>"` |
| Package | A folder with `__init__.py`, directly in the wheel. Not one that the image has already |
| `skill.md` | In the package. A `skill.toml` is ignored |
| `__main__.py` | Needed with `cli: true`. [The same for every plugin](../how-to/extend/write-a-plugin.md#write-the-program) |
| Libraries | Only [what Istota's image has](#libraries). `dependencies` of the wheel are not installed |

### Names

| Name | Rule |
|---|---|
| Skill | Lower-case letters, digits and `_`, beginning with a letter. Not `files`, `memory`, `recall`, `memory_search`, `developer`, `room_notes` or `web`, and not that of a bundled skill or another plugin. A `name:` in `skill.md` is ignored |
| Package | Letters, digits and `_`, not beginning with a digit, and no dot. Not `sitecustomize` or `usercustomize` |
| Distribution | Not one that the image has. `-`, `_` and `.` count as the same |

### Libraries

A plugin can use Python's standard library and what Istota itself is installed with. For HTTP these are `httpx` and `requests`. The image has [the core packages and every extra](../development/setup.md#dependencies). `pyproject.toml` in Istota's repository names each package. A checkout has only the extras you installed.

The versions are those of the installed release, and an update can change them or drop a library that Istota no longer needs.

In a task, each host that the program looks up goes into the [record of traffic](sandbox.md#the-record-of-traffic). For a site that an admin [blocked](sandbox.md#allowed-and-blocked-sites), the lookup raises an `OSError` whose text begins with `outbound_blocked`.

## Manifest

The fields between the `---` lines of `skill.md`. Each is on one line, except that a list may have one `- ` item per line.

| Field | Default | For |
|---|---|---|
| `description` | | The line the bot sees when it picks a skill, and in `!skills` |
| `triggers` | `[]` | Words shown in `!skills`. They choose nothing |
| `cli` | `false` | The skill has a program. Without it the skill is [only text](../how-to/extend/write-a-skill-without-code.md) |
| `env` | `[]` | [Variables](#environment-variables) for the program |
| `admin_only` | `false` | Offered to admins only. [Not a check](#admin-only-commands) |
| `requires_permission` | `""` | Offered only to users with this permission, and to admins. The one permission is `develop`. [Not a check](#admin-only-commands) either |
| `source_types`, `file_types` | `[]` | Load the skill at once for these kinds of task or attachment |
| `companion_skills` | `[]` | Load these skills with it, such as `untrusted_input` |
| `requires_capability` | `[]` | Offer the skill only where [the service](skills.md#what-a-skill-needs) is set up |
| `experimental` | `false` | Offer it only where the operator turned on `skill_<name>` under [`[experimental]`](experimental-features.md) |
| `exclude_memory`, `exclude_persona` | `false` | Leave out the user's memory, or the persona, when the skill is loaded at once |

Not allowed:

| Field | Why |
|---|---|
| `always_include: true` | It would load the plugin with every task. `source_types` can still name every kind |
| `exclude_skills` | It could take the rules for confirming actions away |
| `dependencies` | Istota would import what it names |
| `egress: local` | Every plugin counts as sending data out. A job with limited network access needs an approval for `skill:<name>` |
| `shared_room`, except `private` | No plugin is offered on a guest's message in a shared room |

### Environment variables

`env` is a JSON list on one line, or one `- {…}` entry per line, each a whole JSON object. An entry has these keys and no others:

| Key | Value |
|---|---|
| `var` | `PLUGIN_<SKILL>_<NAME>`, in capitals. No two plugins may use the same |
| `from` | `secret`: the user's value under `service` and `key`. `user_id`: the task's user. `setup_env`: what [the hook](#setup_env) returns |
| `service` | `plugin_` and lower-case letters, digits or `_` |
| `key` | Lower-case letters, digits and `_` |
| `sensitive` | `true` for a secret |
| `when` | Settings, by path, that have to be on |

| | `"sensitive": true` | Without it |
|---|---|---|
| In the bot's environment | No | Whenever the skill is in use |
| In the plugin's program | Yes | Yes |
| In Settings > Plugins | Never shown again | Shown |

The keeping apart is done by the skill proxy. With [`skill_proxy_enabled = false`](configuration/security.md#skill-and-network-proxies) every value is in the bot's environment, and `istota doctor` reports it under `security.skill_proxy`. A job that calls a skill directly has the variables of all the user's skills. `istota-credential` serves none of a plugin's variables by name.

A plugin has no private channel to the user's [stored credentials](credentials.md#stored-credentials), so it cannot take the name of one as an argument.

## `setup_env`

A function in the package, for a value that is worked out for each task:

```python
def setup_env(ctx):
    return {"PLUGIN_EXAMPLE_CACHE": str(ctx.user_temp_dir / "example")}
```

| | |
|---|---|
| Runs | Inside the scheduler, for every task, whether or not the skill is used |
| Gets | `ctx.config`, `ctx.task`, `ctx.user_config`, `ctx.user_temp_dir`, `ctx.is_admin`. These objects may change with a release |
| Returns | A dictionary of texts. Variables that the manifest does not declare with `"from":"setup_env"` are dropped, with one warning in the log |
| Raises | The task goes on without it, with a warning |

A package that cannot be imported is logged once as an error. Its hook is not tried again until the next restart.

## What a plugin may import

These stay the same between releases. Everything else in Istota may change.

| From | Name | Does |
|---|---|---|
| `istota.skills._cli` | `run_skill_main(main)` | For `__main__.py`. Runs `main` and keeps Istota's warnings out of the answer |
| | `run_skill_cli(commands, args)` | Runs the function for `args.command` and prints what it returns. An error or an exception ends with status 1 |
| | `parse_and_resolve(parser, argv)` | Reads the arguments and checks each path |
| | `emit(payload)` | Prints one answer. Ends with status 1 if it is an error |
| | `fail(message, **extra)` | Prints an error and ends with status 1 |
| | `error_envelope(message, **extra)` | Makes an error without printing it |
| `istota.skills._hostpath` | `host_path(parser, *names, mode=…, note="", **kwargs)` | `add_argument` for a path |
| `istota.config` | `load_config()`, `Config.is_admin(user)` | Whether a user is an admin |

### Path arguments

| `mode` | For | Allowed |
|---|---|---|
| `"read"` | A file that the program reads | The user's workspace, the task's temporary folder, the room's folder, and the task's attachments |
| `"write"` | A file that it writes | The same, without the attachments |
| `"egress"` | A file that it sends somewhere | The user's workspace and the task's temporary folder |
| `"remote"` | A path on another machine | Anything. It is not checked, and `note` has to say why |

`parse_and_resolve` needs a `dest` on each `add_subparsers`. A path outside is refused before the command runs, with `"reason": "host_path_refused"` and status 1. So is an empty one. A relative path is nearly always refused, so the instructions should ask for absolute ones.

**Nothing reports a path argument that was declared without `host_path`.** It can then name any file on the server.

### Admin-only commands

`admin_only` decides who is offered the skill, and not who may run it. A command for admins checks that itself:

```python
import os

from istota.config import load_config
from istota.skills._cli import fail


def require_admin():
    if not load_config().is_admin(os.environ["ISTOTA_USER_ID"]):
        fail("this verb is for admins only")
```

`ISTOTA_USER_ID` is set for each call. Without a list of admins, the only user of an install is one, and with several users nobody is.

## On the server

| Path | Owner | Holds |
|---|---|---|
| `/srv/app/istota/plugins/src/` | root | The wheels, copied there by the operator |
| `/srv/app/istota/plugins/installed/` | uid 10001 | What they were installed into |
| `/srv/app/istota/plugins/.synced` | root | Which wheels that was made from |

The daemon and the web UI have the folder at `/app/plugins`, read-only. No task's sandbox has it, so tasks cannot read a plugin's code. In a development checkout they can. The web UI reads the manifest and runs nothing.

### `plugins sync`

```bash
sudo istota-stack plugins sync [--force] [--no-restart]
```

1. It refuses anything in `plugins/src/` that is not a wheel, or that someone other than root owns or can write.
2. It compares the wheels with the last sync. If they are the same it ends, unless `--force` is given.
3. In a container of its own, it installs them, without libraries and without an index to download from. It refuses a wheel that is no plugin, whose name the image has, or that holds more than one package. It also refuses a plugin whose `env` cannot be read.
4. Only then does it replace what was installed, and restarts the daemon and the web UI. A stack that is down stays down.

| Exit status | Meaning |
|---|---|
| 0 | Nothing changed |
| 1 | Refused, or failed. The plugins are as they were. If only the restart failed, they are new, and `istota-stack up` finishes it |
| 2 | Changed |
| 64 | Wrong usage |

**`--no-restart` is for the [Ansible role](../how-to/operate/manage-a-vm-with-ansible.md#install-skill-plugins),** which restarts by itself. Until the restart, the bot still offers a plugin that was removed, and it fails.

`istota-stack plugins status` lists the wheels, and ends with `synced` or `not synced`. It does not say whether a plugin loaded.

### Where a plugin shows

| Where | What |
|---|---|
| `istota doctor --only skills.plugins` | What loaded, and what did not |
| Settings > Plugins | The plugins that a user can use, and their credentials |
| `!skills`, `!skills NAME` | `plugin:` with the package and version |
| `istota-skill skills list` | `origin`: `bundled`, `plugin`, `operator` or `legacy`. For a plugin, `plugin` has the package and version |

## Used by

- [Write your first skill plugin](../tutorials/first-plugin.md), a lesson
- [How to write a skill without code](../how-to/extend/write-a-skill-without-code.md)
- [How to write a plugin](../how-to/extend/write-a-plugin.md)
- [How to install a plugin](../how-to/extend/install-a-plugin.md)
- [How to fix a plugin that does not load](../how-to/extend/fix-a-plugin-that-does-not-load.md)
