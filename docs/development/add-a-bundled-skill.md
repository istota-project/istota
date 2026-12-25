# Add a bundled skill

This guide shows you how to add a skill to this repository. A skill is a directory with instructions for the model and, if it needs one, a program that the model can run. Istota [takes no outside code](../explanation/contributions.md), so outside the project this is for a fork. To ship a skill in a package of its own, follow [How to write a plugin](../how-to/extend/write-a-plugin.md).

## Create the skill

1. Make a directory under `src/istota/skills/`. Its name is the skill's name. No file repeats it, so renaming the directory renames the skill.

    ```
    src/istota/skills/my_skill/
    ├── skill.md       # Metadata and instructions (required)
    ├── __init__.py    # The program (optional)
    └── __main__.py    # Runs the program (optional)
    ```

2. Write `skill.md`. The front matter is the metadata, and the body is what the model reads:

    ```yaml
    ---
    triggers: [my_keyword, another_keyword]
    description: One line for the menu and for `!skills`
    cli: true
    egress: external
    dependencies: [some-package]
    env: [{"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true}]
    ---

    # My Skill

    Instructions for the model on how to use this skill…
    ```

    [The skill manifest](skill-manifest.md) has every field, and the placeholders that the body may use. Write the `description` with care: the model picks a skill from a menu of descriptions, and reads the body only after it chose. A skill whose rules put it into every prompt of some kind costs context each time.

3. Set `egress`. Use `external` if the model can choose where the skill connects or sends data, as with a browser, a devbox or a website. Use `local` if the skill reaches only Istota and services that the operator or the user set up, as the calendar, bookmarks and email skills do. A `local` skill also runs in a job that is limited to approved hosts. If one of its commands could add a destination, that command has to refuse there: check `egress_limited()` from `istota.lib.egress_log`, as `feeds add` does. Every bundled skill states `egress`.
4. Leave out `shared_room`, unless the skill reads nothing that belongs to the user it runs as: no workspace, no credential, no personal data. Only then set it to `safe`. A task on behalf of a guest can use a `safe` skill.
5. If the skill needs a Python package, add the package to an extra in `pyproject.toml`, and name it in `dependencies`. An install without it hides the skill.
6. If the skill needs something that not every install runs, name it in `requires_capability`. A new capability also needs a line in `Config.available_capabilities`.

## Write the program

With `cli: true`, the model runs `istota-skill my_skill <verb>`. The program does not run in the task's sandbox. The skill proxy starts it as `python -m istota.skills.my_skill` in the daemon's own view of the machine.

1. Write the program in `__init__.py`. Each verb returns a dictionary, which is printed as JSON:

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

2. Mark every argument that is a path with `host_path`. The program can read what the daemon can read, so an unmarked path would reach far outside the user's files. `parse_and_resolve` refuses a marked path outside the task's own places with `reason: host_path_refused`. The modes are `read`, `write`, `egress` (the bytes leave: uploaded, mailed, sent) and `remote` (a path on another machine). [Plugin packages](../reference/plugin-packages.md#path-arguments) describes them. `tests/test_skill_host_paths_coverage.py` fails on a path without a mark.
3. Dispatch through `run_skill_cli`. It prints the result, and exits 1 when a verb raises or returns `{"status": "error", …}`.
4. Write `__main__.py` exactly like this. `run_skill_main` keeps warnings about the config off the skill's error output:

    ```python
    # __main__.py
    from istota.skills._cli import run_skill_main

    from . import main

    run_skill_main(main)
    ```

    `tests/test_skill_cli_facade.py` holds this file and the dispatch to the pattern.
5. To read the user's notes and lists, use `read_text` from the `files` skill on paths under the bot's directory, such as `{BOT_DIR}/notes/`. It works on every kind of storage.

## Give it settings and credentials

Declare each variable in `env:`. This is the only place where one is connected to a skill: the executor and the proxy read the manifests, and need no edit.

```yaml
env: [{"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true},{"var":"MY_API_HOST","from":"config","config_path":"my_section.api_host","when":"my_section.enabled"}]
```

The list can also have one entry per line, each a JSON object that begins and ends on its line:

```yaml
env:
  - {"var":"MY_API_KEY","from":"secret","service":"my_service","key":"api_key","sensitive":true}
  - {"var":"MY_API_HOST","from":"config","config_path":"my_section.api_host","when":"my_section.enabled"}
```

The front matter is not full YAML, so `- var: MY_API_KEY` with the other fields below it does not work. One entry that cannot be read, or has an unknown field, makes Istota refuse the whole list: the skill gets no variables, and the log has a warning, `env_refused`, with the skill's name.

Mark every credential `sensitive: true`. Without that, the value is in the environment of the model's own shell. [Where a value comes from](skill-manifest.md#where-a-value-comes-from) has the sources and the flags.

If a value must be computed, or a helper script written, export `setup_env(ctx) -> dict[str, str]` from `__init__.py` and use `"from": "setup_env"`. The hook runs for every skill in the index, whether or not the task picked it. Where the task withholds the skill, what the hook returns is dropped.

### Add a credential for an integration

1. **Decide whose account it is.** The bot's own is a credential of the install, a user's is the user's. See [About credentials](../explanation/credentials.md#whose-account-it-is).
2. **For the install:** add the field to its config dataclass, an entry to `SECRET_ENV_OVERRIDES` and a secret file, and an `env:` entry with `"from": "config"` and `"sensitive": true`.
3. **For a user:** add the service and its keys to `credentials/schema.py`, and an `env:` entry with `"from": "secret"`. Mark it `sensitive` unless it is an address.
4. **For OAuth:** add a route for the redirect, and a place for the tokens: a table such as `google_oauth_tokens`, or a stored secret for the refresh token.
5. Add a row to [Credentials](../reference/credentials.md). `tests/test_docs_inventories.py` fails without one.

## Tell the model what changed

Add a dated line to `src/istota/skills/CHANGELOG.md` when a new or changed skill alters what the model should do. Each user's next chat after the update carries it once.

## Check it

1. Start a Python shell or a test with `load_skill_index` and look for your skill in the result. A front matter that does not parse leaves the skill out.
2. Write tests for the program. [Testing skills](testing.md#testing-skills) shows how to keep the other skills out of them.
3. Add a row for the skill to [Skills](../reference/skills.md), and a row for each variable to [A task's environment](../reference/environment-variables.md#a-tasks-environment): under what the model's commands have, or for a `sensitive` one under the credentials. `tests/test_docs_inventories.py` fails without them.
4. Run the checks that hold every skill, with your own tests:

    ```bash
    uv run pytest tests/test_skill_cli_facade.py tests/test_skill_host_paths_coverage.py tests/test_egress_grants.py tests/test_docs_inventories.py -q --no-header
    ```

5. See the prompt that a task would get, without a model: `uv run istota task "a request for my skill" -u alice -x --dry-run`. The skill's description is in the menu of the first half.

## Related

- [The skill manifest](skill-manifest.md)
- [About skills](../explanation/skills.md)
- [About skill plugins](../explanation/plugins.md)
