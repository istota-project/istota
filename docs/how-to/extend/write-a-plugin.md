---
sidebar_label: Write a plugin
---

# How to write a plugin

This guide shows you how to build a skill plugin, from an empty folder to a wheel that can be installed. The example is a skill called `example` with two commands. `status` says whether its API token is set. `wordcount` counts the words in a file. Together they have what most plugins need: a program, a secret and a file path.

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and [a checkout of Istota](../../development/setup.md) to try the plugin in. A plugin cannot bring libraries of its own. If that or something else rules it out, [About skill plugins](../../explanation/plugins.md#four-ways-to-change-a-skill) has the other ways.

## Make the package

1. Make these folders and files:

   ```
   example-plugin/
   ├── pyproject.toml
   └── example_plugin/
       ├── __init__.py      # the program
       ├── __main__.py      # starts it
       └── skill.md         # what the bot reads
   ```

2. Write `pyproject.toml`:

   ```toml
   [build-system]
   requires = ["hatchling"]
   build-backend = "hatchling.build"

   [project]
   name = "example-plugin"
   version = "0.1.0"
   requires-python = ">=3.12"
   dependencies = []

   [project.entry-points."istota.skills"]
   example = "example_plugin"
   ```

The last line makes it a plugin. On the left is the name of the skill, on the right the package.

Leave `dependencies` empty, and do not list `istota` there. Istota is present where the plugin runs, and nothing else is installed with it.

## Write the instructions

`skill.md` has two parts. The fields between the `---` lines say what the skill is and what its program needs. The text below is for the bot, which reads it before it uses the skill.

```markdown
---
description: Count words in workspace files, and check the example API token
triggers: [word count, example]
cli: true
env: [{"var":"PLUGIN_EXAMPLE_TOKEN","from":"secret","service":"plugin_example","key":"token","sensitive":true}]
---

# Example

Run `istota-skill example <verb>`. Every verb prints one JSON object.

- `status`: `{"status": "ok", "token_set": true}` when the user has stored a token.
- `wordcount --file PATH`: the number of words in a file. PATH must be an absolute path in the user's workspace or the task's attachments.

On a failure the answer is `{"status": "error", "error": "..."}` and the exit status is 1. Tell the user what the error says; do not retry with a different path.
```

- **`description` decides whether the skill is used.** It is the one line the bot sees when it picks a skill.
- `cli: true` says that there is a program.
- `env` asks for the user's secret `token` in the service `plugin_example`, as the variable `PLUGIN_EXAMPLE_TOKEN`. **Mark every secret `"sensitive":true`.** Without that, the bot sees the value, and it is shown on the settings page.

Write each field on one line. `env` may instead have one entry per line, `- {…}`. Say what each command returns and when to use it. If the program returns text that somebody else wrote, such as a web page or a message, add `companion_skills: [untrusted_input]`, so the bot treats it with care. [Plugin packages](../../reference/plugin-packages.md#manifest) lists the fields.

## Write the program

1. Write `__init__.py`:

   ```python
   """Example skill plugin: count words in a workspace file."""

   import argparse
   import os

   from istota.skills._cli import parse_and_resolve, run_skill_cli
   from istota.skills._hostpath import host_path


   def build_parser():
       parser = argparse.ArgumentParser(prog="istota-skill example")
       sub = parser.add_subparsers(dest="command", required=True)
       sub.add_parser("status", help="Say whether the API token is set")
       count = sub.add_parser("wordcount", help="Count the words in a file")
       host_path(count, "--file", mode="read", required=True,
                 help="An absolute path in the workspace")
       return parser


   def cmd_status(args):
       return {"status": "ok", "token_set": bool(os.environ.get("PLUGIN_EXAMPLE_TOKEN"))}


   def cmd_wordcount(args):
       with open(args.file, encoding="utf-8") as f:
           words = len(f.read().split())
       return {"status": "ok", "file": args.file, "words": words}


   COMMANDS = {"status": cmd_status, "wordcount": cmd_wordcount}


   def main(argv=None):
       args = parse_and_resolve(build_parser(), argv)
       run_skill_cli(COMMANDS, args)
   ```

2. Write `__main__.py`, the same for every plugin:

   ```python
   """Allow running as `python -m <package>`."""

   from istota.skills._cli import run_skill_main

   from . import main

   run_skill_main(main)
   ```

Three things in it are not optional:

- **Declare every path with `host_path`, and read the arguments with `parse_and_resolve`.** The program runs outside the sandbox and can open any file of the server. The bot chooses the path. Only this check keeps it to the user's own files, and nothing checks that you use it. A file that you send somewhere needs `mode="egress"`. [The other modes](../../reference/plugin-packages.md#path-arguments).
- **Give each `add_subparsers` a `dest`.** The check needs it.
- **Keep the top of the package quick, and never let it fail.** Istota loads it with every task. Import anything slow inside the function that uses it.

`run_skill_cli` runs the function for the command and prints what it returns as JSON. An error in it becomes a JSON answer too.

A command that only admins may use has to [ask for that itself](../../reference/plugin-packages.md#admin-only-commands).

## Try it

1. Install the package into your checkout, so that changes count at once:

   ```bash
   cd ~/src/istota
   uv pip install -e ../example-plugin
   ```

2. See whether Istota accepts it:

   ```bash
   uv run istota doctor --only skills.plugins
   uv run istota doctor --deep --only skills.plugin_imports
   ```

3. Run the program:

   ```bash
   uv run python -m example_plugin status
   PLUGIN_EXAMPLE_TOKEN=test uv run python -m example_plugin status
   ```

   The first says `"token_set": false`, the second `true`.
4. Give it a file. Outside a task you have to say whose files are allowed:

   ```bash
   mkdir -p /tmp/plugin-try/Users/alice
   echo "one two three" > /tmp/plugin-try/Users/alice/note.txt
   export ISTOTA_USER_ID=alice ISTOTA_WORKSPACE_PATH=/tmp/plugin-try
   uv run python -m example_plugin wordcount --file /tmp/plugin-try/Users/alice/note.txt
   uv run python -m example_plugin wordcount --file /etc/hosts
   ```

   The first counts three words. The second must answer with `"reason": "host_path_refused"`.
5. If an Istota runs from this checkout, restart it and its web UI. Then ask the bot to count the words in a file.

## Build the wheel

```bash
cd ../example-plugin
uv build --wheel
unzip -l dist/example_plugin-0.1.0-py3-none-any.whl
```

The list must have the three files of the package and the `.dist-info` folder, and nothing else. In your checkout, check it as the server will:

```bash
cd ../istota
uv pip uninstall example-plugin
rm -rf /tmp/plugin-tree
unzip -q ../example-plugin/dist/example_plugin-0.1.0-py3-none-any.whl -d /tmp/plugin-tree
uv run python -m istota.lib.skill_module check-tree /tmp/plugin-tree
```

It prints nothing and ends with 0 when the wheel is good. Otherwise it says what is wrong.

Raise `version` with each release. The version is in the file's name, and people see it in the web app.

## Check that it worked

[Install the wheel](install-a-plugin.md) on a server. `!skills example` shows `Status: available` and your version. Without a token, `status` says so. After a user enters one in Settings > Plugins, it says `"token_set": true`, and the token itself appears nowhere in the chat.

## Related

- [Plugin packages](../../reference/plugin-packages.md)
- [How to install a plugin](install-a-plugin.md)
- [How to fix a plugin that does not load](fix-a-plugin-that-does-not-load.md)
