---
sidebar_label: Fix a plugin that does not load
---

# How to fix a plugin that does not load

This guide shows you how to find out why an installed skill plugin is missing or does not work, and what to do about it. It is for the operator. Where the package itself is wrong, whoever wrote it has to build a new one.

Begin with what Istota sees:

```bash
sudo istota-stack plugins status
sudo istota doctor --only skills.plugins
```

| What you see | Go to |
|---|---|
| `plugins status` ends with `not synced` | Run `sudo istota-stack plugins sync`. If it fails, [the sync refuses it](#the-sync-refuses-it) |
| `skills.plugins.problems` fails | [Doctor gives a reason](#doctor-gives-a-reason) |
| `skills.plugins.wheels` fails | [The wheel loads as no plugin](#the-wheel-loads-as-no-plugin) |
| `skills.plugins.entry` warns | The package has no `__main__.py`, so its program cannot start. It needs [a new build](write-a-plugin.md#write-the-program), with that file, or without `cli: true` if the skill is only text |
| All is well, but the bot does not use it | [It loads, but does not work](#it-loads-but-does-not-work) |

## The sync refuses it

Nothing was changed, and Istota runs with the plugins it had. The reason is above the last line.

| The message says | What to do |
|---|---|
| "no … directory" | Run `sudo /srv/app/istota/src/host/provision.sh` |
| "has no docker/docker-compose.plugins.yml" | The installed release is too old for plugins. Update Istota first |
| "is not a wheel", or something about the owner or the mode of a file | `plugins/src/` may hold only wheels that belong to root and that nobody else can write. Delete what is not one. Copy the wheel in again with the `install` command from [the install guide](install-a-plugin.md#install-it) |
| "is not a directory owned by root and writable by it alone" | Run `provision.sh` |
| Two versions of one package | Delete the older wheel |
| "declares no istota.skills entry point" | The wheel is no plugin. Libraries cannot be added this way |
| "already has a distribution of this name", "already imports" | The image has a package with that name. The plugin needs another name |
| "not a plugin's package or its metadata" | The wheel holds more than its one package. It has to be built without the rest |
| "env in … skill.md" | The manifest's `env` cannot be read. The message says which entry is wrong. Correct it by [the rules](../../reference/plugin-packages.md#environment-variables) and build the wheel again |

If the last line says that the plugins are installed but the stack did not restart, run `sudo istota-stack up`.

## Doctor gives a reason

| Reason | What is wrong | What to do |
|---|---|---|
| `clashes_with_bundled` | Istota has a skill with this name. After an update, a new one may have come | The plugin needs another skill name |
| `duplicate_plugin` | Two plugins have the same skill name, so neither is loaded | Remove one |
| `duplicate_env_var` | Two plugins use the same variable, so neither is loaded | Remove one, or rename it in one |
| `bad_name`, `reserved_name` | The skill's name is not allowed | Rename it, by [the rules for names](../../reference/plugin-packages.md#names) |
| `bad_value` | The entry point does not name one package | In `pyproject.toml`, write the package alone: `example_plugin`, not `example_plugin.cli` or `example_plugin:main` |
| `module_not_found` | There is no package with that name in the wheel | Compare the entry point with the folder |
| `not_a_package` | It is a single file | It has to be a folder with `__init__.py` |
| `namespace_package` | The folder has no `__init__.py` | Add one, empty or not |
| `shadowed` | Another package of the same name is found first | Rename the package |
| `no_skill_md` | The package has no `skill.md` | Put it beside `__init__.py`, and look into the wheel with `unzip -l`: the build may leave it out |
| `unparseable_skill_md` | `skill.md` does not begin with fields between two `---` lines, or a list in it is no valid JSON | Correct it |
| `forbidden_manifest_field` | The manifest has a field that plugins may not use | Take it out. [The list](../../reference/plugin-packages.md#manifest) |
| `forbidden_env_spec` | `env:` cannot be read, or an entry of it breaks a rule | [The rules](../../reference/plugin-packages.md#environment-variables) |

Then build the wheel again, put it in place of the old one, and sync.

A plugin with one of these reasons keeps its scheduled jobs until it loads again.

## The wheel loads as no plugin

Doctor found a wheel in `plugins/src/` and no plugin from it.

1. Run `sudo istota-stack plugins sync`. The wheel may never have been installed.
2. If doctor still says so, a package in Istota's image has the same name and hides the plugin. This can begin after an update of Istota. The plugin's package needs another name.

## It loads, but does not work

1. Look whether it starts:

   ```bash
   sudo istota doctor --deep --only skills.plugin_imports
   ```

   A warning with `ModuleNotFoundError` means that it wants a library that the image does not have. Plugins bring none along.
2. Send `!skills example` in a chat, with the plugin's name.

   | `Status` | Meaning |
   |---|---|
   | `available` | The bot is offered it. Ask for it by name |
   | `disabled by config` | It is under Disabled skills, in the user's Settings > Preferences or in the install's configuration, or it needs a service that is not set up |
   | `not available to you` | Its manifest asks for a permission that this user does not have. An admin [gives it](../operate/manage-users.md#let-the-bot-write-code-for-a-user) |
   | Nothing about the plugin, only a list | No skill has this name |

3. If it says `Access: admin only`, others are not offered it.
4. If it says that a credential is missing, look in Settings > Plugins. Each user has their own values.
5. If only a scheduled job fails, with `egress_not_approved`, its owner has to [approve the plugin](install-a-plugin.md#let-a-job-use-it).
6. If an answer has `outbound_blocked`, an admin [blocked the site](../../reference/sandbox.md#allowed-and-blocked-sites) that it calls.
7. If its package cannot be imported, the log of the daemon has one ERROR line with the plugin's name after each start: `sudo istota-stack logs --since 24h | grep "skill plugin"`. It is not tried again until the next restart.
8. If its `setup_env` fails, there is a WARNING at each task instead: `sudo istota-stack logs --since 24h | grep "setup_env() failed"`. The skill then runs without the values that this function gives it.

## Check that it worked

`sudo istota doctor --only skills.plugins` names the plugin with its version and has no failure. In a chat, `!skills example` shows it as available, and the bot can use it.

## Related

- [How to install a plugin](install-a-plugin.md)
- [Plugin packages](../../reference/plugin-packages.md)
- [Doctor checks](../../reference/doctor-checks.md#users-and-configuration)
