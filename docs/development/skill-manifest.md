# The skill manifest

The front matter of a bundled skill's `skill.md`, the placeholders of its body, and how the values it declares reach its program. [Add a bundled skill](add-a-bundled-skill.md) uses them. A plugin has a stricter manifest, in [Plugin packages](../reference/plugin-packages.md#manifest).

## Fields

The skill's name is its directory's name. A `name` key has no effect. A boolean is `false` and a list is empty unless it is set.

| Field | Type | Effect |
| --- | --- | --- |
| `description` | string | The line in the menu and in `!skills` |
| `triggers` | list | Words that `!skills` shows. They select nothing |
| `always_include` | bool | In every task's prompt |
| `source_types` | list | In the prompt of tasks from these sources |
| `file_types` | list | In the prompt when an attachment has one of these extensions |
| `companion_skills` | list | Brings these skills in with this one |
| `exclude_skills` | list | Takes these skills out when this one is in |
| `admin_only` | bool | Hidden from users who are not admins |
| `requires_permission` | string | Hidden from users without the [permission](../reference/skills.md#repositories), such as `develop`. Admins have every one. A name that does not exist hides the skill from everybody |
| `experimental` | bool | Hidden until the operator turns on the feature flag `skill_<name>` |
| `cli` | bool | The skill has a program |
| `dependencies` | list | Python packages it needs. Hidden when one is missing |
| `requires_capability` | list | Hidden unless the install has all of them: `browser`, `devbox`, `whatsapp`, `nextcloud`, `servarr` (at least one app is set up), `web` (the web app has a public address) or `relics` (`web`, with `[relics]` on). `devbox` is judged per user: the skill is hidden from everyone not in `[devbox] users` |
| `exclude_memory` | bool | A task with this skill loads no memory |
| `exclude_persona` | bool | A task with this skill loads no persona |
| `env` | list of JSON objects | The [variables](#where-a-value-comes-from) that its program needs |
| `shared_room` | string | `private` (the default) or `safe` |
| `egress` | string | `external` (the default) or `local` |

`shared_room` decides whether a task that withholds everything can use the skill. A guest's turn in a [shared room](../reference/shared-rooms.md), and a task that nobody asked for in one, withhold every `private` skill. Any value but `safe` is read as `private`. The `safe` ones are `editing`, `room`, `sensitive_actions`, `untrusted_input` and `writing`. See [Rooms](internals/rooms.md#what-a-task-may-reach).

`egress` says whether the model can choose, through the skill, where data goes. `local` is for a skill that reaches only Istota and services that the operator or the user set up. A scheduled job that is limited to approved hosts loses every `external` skill until its owner approves `skill:<name>`. Any value but `local` is read as `external`. See [the network access of a job](../reference/files/cron-md.md#network-access). `tests/test_egress_grants.py` requires every bundled skill to state it.

## Placeholders

The body of `skill.md` can use these. They are filled in when the skill is loaded for a task.

| Placeholder | Becomes |
| --- | --- |
| `{BOT_NAME}` | The bot's name |
| `{BOT_DIR}` | The bot's directory in the user's workspace |
| `{user_id}` | The user's id |
| `{workspace}` | The path of the user's directory, `Users/<id>` in the workspace |
| `{storage}` | The name of the storage, so that the text need not say "Nextcloud" |
| `{web_url}` | The public address of the web app, `https://<site hostname>/istota`, or the `public_hostname` of a local install that has one. Where there is none, `/istota` |
| `{web_module_pages}` | One line of links for each module that the user has on |
| `{scripts_dir}` | The user's scripts directory |

## Where a value comes from

`env` is a JSON array on one line, or one `- {…}` entry per line. If any entry cannot be read, the skill gets no variables, and a warning in the log names it. Each entry has a `var`, the name in the program's environment, and a `from`:

| `from` | Value |
| --- | --- |
| `config` | The setting at `config_path`. `when`, a path or a list of them, requires those settings to be true |
| `secret` | The user's stored secret at `service` and `key` |
| `setup_env` | What the skill's `setup_env(ctx)` hook returned for this name |
| `template_file` | The path of a file in the user's workspace, made from a template if it is missing |
| `user_id` | The task's user id |

| Flag | Effect |
| --- | --- |
| `sensitive: true` | The value is a credential. The model's environment does not have it, and only this skill's program gets it |
| `admin_only: true` | Only an admin's task gets a value, where `[developer]` is on and has a `repos_dir`. No bundled skill uses it |
| `by_name: true` | A task may also ask for the value by name with `istota-credential env`. A sensitive value from `config` is otherwise never served that way, because most of them belong to the install. The forge tokens set it, for git inside the sandbox |
| `proxy_only: true` | The model's environment does not have it, and every skill's program does. For a value that is no secret and that the model must not hold, such as the path of a database. A spec that is also `sensitive` is treated as a credential |
| `fallback_var: "FOO"` | Reads `FOO` from the daemon's environment when the source gives nothing. A fallback never authorizes the skill |
| `gate_has_discovered_calendars: true` | Gives a value only when the user has a calendar. A scheduled job that runs a skill looks for calendars only if the skill has this flag |

## How credentials reach a skill

```
config.toml / env vars / encrypted secrets table
        |
        v
  build_skill_env(skill_index, ctx)     every manifest's EnvSpecs, resolved
        |
        v
  _split_credential_env(...)            sensitive values, then proxy-only ones
        |                 |
        |                 +--> the task's environment, without either
        v
  SkillProxy(credential_env, derive_skill_credential_map(...), derive_lookup_allowlist(...))
        |
        v
  the skill's subprocess, with what its manifest declares
```

The lists are derived from the manifests, and nothing names a credential by hand. A skill is authorized when its credential resolves for the user, not when it was picked for the prompt: otherwise a request that the selection misread would look like a broken account. Fallbacks are off in that step, so a value in the daemon's environment does not authorize a skill for everybody. [Executor](internals/executor.md#credential-proxy-and-authorization) has the functions.

A few credentials reach one skill without an entry in its manifest: the servarr keys, the browser's API token for `browse` and `markets`, and the model provider's key for `code_review`. Each is given to that skill's program alone.

## Related

- [Add a bundled skill](add-a-bundled-skill.md)
- [Credentials](../reference/credentials.md)
- [Environment variables](../reference/environment-variables.md#a-tasks-environment)
