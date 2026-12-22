# Adding skills

Skills are self-contained directories under `src/istota/skills/`. Each skill needs a `skill.md` file with YAML frontmatter for metadata and a markdown body for documentation.

This page is for skills bundled in this repository. To ship a skill in its own package instead, see [How to write a plugin](../how-to/extend/write-a-plugin.md).

## 1. Create the skill directory

```
src/istota/skills/my_skill/
├── skill.md       # Frontmatter metadata + documentation (required)
├── __init__.py    # CLI module (optional)
└── __main__.py    # python -m support (optional)
```

## 2. Write skill.md with frontmatter

All metadata lives in the YAML frontmatter block. The markdown body is the documentation the model reads: in the prompt when a rule puts the skill in the eager set, otherwise through `istota-skill skills show <name>` when it picks the skill from the menu.

```yaml
---
triggers: [my_keyword, another_keyword]
description: One-line description shown in the menu catalogue and `!skills`
cli: true
egress: external
dependencies: [some-package]
env: [{"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true}]
---

# My Skill

Instructions for Claude on how to use this skill...
```

Use `{BOT_NAME}`, `{BOT_DIR}`, `{user_id}`, `{workspace}` (the user's `/Users/<id>`), `{storage}` (the storage label, so a body need not say "Nextcloud"), `{web_url}` (the web UI's public address, `https://<site hostname>/istota`), `{web_module_pages}` (one line of web UI links per module the user has switched on, as their navigation shows them) and `{scripts_dir}` placeholders; they are substituted at load time.

### Frontmatter fields

| Field | Type | Purpose |
|---|---|---|
| `triggers` | list | Documentation-only keywords surfaced by `!skills`; not a selector |
| `description` | string | Shown in the menu catalogue and `!skills` |
| `always_include` | bool | Load for every task |
| `admin_only` | bool | Hidden from non-admin users |
| `cli` | bool | Whether this skill has a CLI module |
| `source_types` | list | Auto-include for these task source types |
| `file_types` | list | Auto-include for these attachment extensions |
| `companion_skills` | list | Pull in these skills when this one is selected |
| `exclude_skills` | list | Remove these skills when this one is selected |
| `dependencies` | list | Python packages required (skip skill if missing) |
| `requires_capability` | list | Gate the skill on a runtime capability being configured: `browser`, `devbox`, `whatsapp`, `nextcloud`, `servarr` or `web` |
| `experimental` | bool | Hide unless the operator enables the `skill_<name>` feature flag |
| `exclude_memory` | bool | Skip memory loading for tasks using this skill |
| `exclude_persona` | bool | Skip persona loading |
| `env` | JSON array | Declarative env var specs (see env var sources below) |
| `shared_room` | string | `private` (default) or `safe`. See below |
| `egress` | string | `local` or `external` (default). See below |

Boolean fields default to `false`. List fields default to `[]`. Only include fields that differ from defaults, except `egress`, which every bundled skill states (`tests/test_egress_grants.py` holds that).

`egress` says whether the skill's program reaches the network itself. A scheduled job limited to approved hosts loses every `external` skill until its owner approves `skill:<name>` on Settings, Scheduled jobs; a `local` skill stays available to it. Mark a skill `local` only when nothing it runs sends bytes off the machine. Any value other than `local` reads as `external`. See [network access of a job](../reference/files/cron-md.md#network-access).

`shared_room` decides whether a task that withholds everything can still use the skill. A guest's turn in a [shared room](../reference/shared-rooms.md), and a task nobody asked in a shared room, withhold every `private` skill. Mark a skill `safe` only if it reads nothing belonging to the user it runs as: no workspace, no credential, no personal data. Today that is `room`, `sensitive_actions`, `untrusted_input` and `writing`. Any value other than exactly `safe` reads as `private`. See [rooms and multi-user chat](internals/rooms.md#what-a-task-may-reach).

There is no `name` field. The directory name *is* the skill's identity — `_loader.py` takes `name=skill_dir.name` and never reads a `name:` key, so writing one has no effect and renaming a skill means renaming its directory.

## 3. (Optional) Create a CLI module

A skill with `cli: true` has a program the model runs as `istota-skill my_skill <verb>`. The skill proxy runs it host-side, outside the task's sandbox, as `python -m istota.skills.my_skill`:

```python
# __init__.py
import argparse

from istota.skills._cli import parse_and_resolve, run_skill_cli
from istota.skills._hostpath import host_path


def build_parser():
    parser = argparse.ArgumentParser(prog="istota-skill my_skill")
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("my-command")
    cmd.add_argument("--flag")
    host_path(cmd, "--file", mode="read", help="An absolute path in the workspace")
    return parser


def cmd_my_command(args):
    return {"status": "ok", "flag": args.flag, "file": args.file}


COMMANDS = {"my-command": cmd_my_command}


def main(argv=None):
    args = parse_and_resolve(build_parser(), argv)
    run_skill_cli(COMMANDS, args)
```

`run_skill_cli` runs the handler `args.command` names, prints what it returns as JSON, and exits 1 on an error envelope (`{"status": "error", ...}`) or an exception; `tests/test_skill_cli_facade.py` requires new skills to dispatch through it. `parse_and_resolve` parses, then checks every argument stamped with `host_path` against the task's own places and refuses anything outside them with `reason: host_path_refused`. The program runs with the daemon's view of the filesystem, so every path-shaped argument needs a stamp: `tests/test_skill_host_paths_coverage.py` builds every bundled parser and fails on one without. The modes are `read`, `write`, `egress` (bytes that leave: uploaded, mailed, sent) and `remote` (a path on another machine); [Plugin packages](../reference/plugin-packages.md#path-arguments) has the table.

```python
# __main__.py
from istota.skills._cli import run_skill_main

from . import main

run_skill_main(main)
```

Every `__main__.py` has this one shape, pinned by `tests/test_skill_cli_facade.py`. `run_skill_main` keeps `load_config`'s warnings about the config document off the skill's stderr, then exits with what `main()` returns.

Pattern: `build_parser()` + `main()`, JSON output, credentials via env vars. See [how credentials reach a skill](#how-credentials-reach-a-skill).

## 4. Declare env vars in the manifest

The skill's `env:` block is the **only** place env vars should be wired. The hardcoded credential-injection block in `executor.py` is gone; `build_skill_env()` walks every loaded skill's manifest and resolves each `EnvSpec` against the task's `EnvContext`. The `derive_*` helpers (see [below](#how-credentials-reach-a-skill)) compute the proxy strip-set, auth map, and lookup allowlist directly from these manifests — no executor edits, no separate `_PROXY_CREDENTIAL_VARS` / `_CREDENTIAL_SKILL_MAP` to keep in sync.

```yaml
env:
  - {"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true}
  - {"var":"MY_API_HOST","from":"config","config_path":"my_section.api_host","when":"my_section.enabled"}
```

For complex setups that need to compute values, write helper scripts, or bind-mount files into the sandbox (see `developer` for a worked example), export `setup_env(ctx) -> dict[str, str]` in the skill's `__init__.py` and use `from: "setup_env"` for the corresponding `var`. The hook fires for the full index regardless of selection, so the skill's helper scripts work even when the skill is only in the menu rather than in the eager set. For a skill the task withholds the hook still runs, but what it returns is dropped.

## 5. (Optional) Read workspace files

If your skill reads user files (notes, todos, reminders), read them by **workspace convention** under the user's bot dir (`{BOT_DIR}/notes/`) via the `files` skill's mount-aware `read_text`. There is no longer a declarable resource type for these: the `todo_file` / `reminders_file` / `notes_folder` types were retired by the Resources sunset. Out-of-workspace folder mounts are the only remaining declarable resource (`folder`), provisioned by an operator via `istota resource ensure`.

## 6. Note a change the model should know about

`src/istota/skills/CHANGELOG.md` is shown to the model once per user, on that user's next chat task (Talk, email, web or the REPL) after the bundled skills change. When a new skill or a change to one alters what the model should do, add a dated line saying what it does differently now.

## Env var sources

| `from:` | Purpose |
|---|---|
| `config` | Dotted config path. Use `when:` (string or list) to gate on truthy paths |
| `secret` | Per-user encrypted secret (`service` + `key` from the `secrets` table) |
| `setup_env` | Value computed by the skill's `setup_env(ctx)` hook in `__init__.py` |
| `template_file` | Auto-create file from a template |
| `user_id` | Literal task `user_id` |

`EnvSpec` flags:

| Flag | Meaning |
|---|---|
| `sensitive: true` | Treat as a credential — strip from Claude's env, route through the proxy. Auto-enrolls the skill in `derive_credential_set` / `derive_skill_credential_map` |
| `admin_only: true` | Resolve only for an admin's task: a non-admin gets no value, no auto-authorization and nothing to fetch. For an operator credential that only admins may use; the developer skill's forge tokens set it, matching the admin-only repos bind and forge bindings |
| `by_name: true` | For a `sensitive` value resolved `from: config`, also serve it by name over `istota-credential env`. A config value is the instance's, not the user's, so without this flag it reaches only the declaring skill's CLI, by injection. Only the developer skill's forge tokens set it, for the git credential helper that runs in the sandbox |
| `proxy_only: true` | Withhold from Claude's env and hand to the proxy, *without* credential semantics: no auto-authorization, no manifest lookup, no per-skill scoping. For non-secret values the model still must not hold — today, paths to SQLite files (`HEALTH_DB_PATH`, `LOCATION_DB_PATH`). Mutually exclusive with `sensitive`; the credential split runs first, so a spec marked both routes as a credential |
| `fallback_var: "FOO"` | Read `os.environ["FOO"]` if primary resolution fails. Honored on the value path only — auto-authorization disables fallbacks so an instance-wide `EnvironmentFile` value can't fan out to per-user auth |
| `gate_has_discovered_calendars: true` | Only resolve when CalDAV discovery returned at least one calendar. A scheduled skill task runs discovery only for a skill that declares a spec with this flag |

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

Nothing lists the credentials by hand. Five pure functions in `executor.py` read the manifests:

| Function | Returns |
|---|---|
| `derive_credential_set(skill_index)` | Every variable marked `sensitive: true` |
| `derive_proxy_only_set(skill_index)` | `ISTOTA_DB_PATH`, `ISTOTA_TASK_ATTEMPT` and the `proxy_only: true` variables |
| `derive_authorized_skills(selected, skill_index, ctx, hook_env=None)` | The selected skills, and every skill whose sensitive specs resolve for this task. `hook_env` carries what a `setup_env` hook made; without it such a credential cannot authorize its own skill |
| `derive_skill_credential_map(authorized, skill_index)` | What the proxy may inject into each skill |
| `derive_lookup_allowlist(authorized, skill_index)` | What `istota-credential env` may answer, less `_PROXY_LOOKUP_BLOCKED`. A plugin's variables, and config values without `by_name`, are never served by name |

A skill is authorized when its credential resolves for the user, not when it was selected for the prompt. Otherwise a missed keyword would look like a broken account. Fallbacks are off in this step, so that a value in the daemon's environment does not authorize a skill for everybody.

A few credentials reach one skill without a manifest entry: the servarr keys, the browser API token for `browse` and `markets`, and the provider key for `code_review`. They are injected into that skill alone.

### Add a credential for an integration

1. **Whose account is it?** The bot's own is a credential of the install, a user's is the user's ([About credentials](../explanation/credentials.md#whose-account-it-is)).
2. **The install's**: add the field to its config dataclass, an entry in `SECRET_ENV_OVERRIDES` and a secret file, and an `env:` entry with `from: "config"` and `sensitive: true`.
3. **A user's**: add the service and its keys to `credentials/schema.py`, and an `env:` entry with `from: "secret"`. Mark it `sensitive: true` unless it is an address.
4. **OAuth** needs a route for the redirect, and a place for the tokens: a table such as `google_oauth_tokens`, or a stored secret for the refresh token.
5. Add a row to [Credentials](../reference/credentials.md). `tests/test_docs_inventories.py` fails without one.

## External skill packages

A skill can also live in its own Python package, outside this repository: a skill plugin. A plugin is installed on a server as a wheel and loads beside the bundled skills, under a stricter manifest and with no dependencies of its own. See [About skill plugins](../explanation/plugins.md) for when to choose one, [How to write a plugin](../how-to/extend/write-a-plugin.md) for a worked example, and [Plugin packages](../reference/plugin-packages.md) for the rules.
