---
sidebar_label: Write a plugin
---

# How to write a plugin

This guide shows you how to build a skill plugin, a custom skill with a program, from an empty folder to a wheel that can be installed. The files below are a skeleton called `example`: a program with two commands, a secret of the user and a file path. Rename it and replace the commands with your own. If your skill is only instructions, [write a skill without code](write-a-skill-without-code.md) instead.

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and [a checkout of Istota](../../development/setup.md) to try the plugin in. A plugin cannot bring libraries of its own, but it can use [those that Istota's image has](../../reference/plugin-packages.md#libraries). If that or something else rules it out, [About skill plugins](../../explanation/plugins.md#four-ways-to-change-a-skill) has the other ways. If you have not written one before, start with the lesson [Write your first skill plugin](../../tutorials/first-plugin.md).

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

The last line is the name of the skill and its package. [Some names are taken](../../reference/plugin-packages.md#names). Leave `dependencies` empty, and do not list `istota` there: nothing is installed with the plugin.

## Write the instructions

Write `skill.md`:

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

- **Mark every secret in `env` `"sensitive":true`.** Without that, the bot sees the value, and it is shown on the settings page. `env` has [its own rules](../../reference/plugin-packages.md#environment-variables) for names and services.
- Write each field on one line. A list may instead have one `- ` entry per line.
- Say what each command returns and when to use it.
- If the program returns text that somebody else wrote, such as a web page or a message, add `companion_skills: [untrusted_input]`, so the bot treats it with care.

[Plugin packages](../../reference/plugin-packages.md#manifest) lists the fields.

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

Keep these three when you replace the commands:

- **Declare every path with `host_path`, and read the arguments with `parse_and_resolve`.** The bot chooses the path, and the program can open any file of the server. Only this check keeps it to the user's own files, and nothing checks that you use it. A file that you send somewhere needs `mode="egress"`. [The other modes](../../reference/plugin-packages.md#path-arguments).
- **Give each `add_subparsers` a `dest`.** The check needs it.
- **Keep the top of the package quick, and never let it fail.** Istota loads it with every task. Import anything slow inside the function that uses it.

A command that only admins may use has to [ask for that itself](../../reference/plugin-packages.md#admin-only-commands).

## Call a service

Leave this out if your program calls nothing. This adds a command that asks a service whose token the user has stored. The address and the answer's `name` stand for those of your service.

1. In `__init__.py`, put the function above `COMMANDS`:

   ```python
   def cmd_whoami(args):
       import httpx

       token = os.environ.get("PLUGIN_EXAMPLE_TOKEN")
       if not token:
           return {"status": "error", "error": "no token: add one in Settings > Plugins"}
       answer = httpx.get(
           "https://api.example.com/me",
           headers={"Authorization": f"Bearer {token}"},
           timeout=20,
       )
       answer.raise_for_status()
       return {"status": "ok", "name": answer.json()["name"]}
   ```

2. In `build_parser`, add the command below `status`:

   ```python
   sub.add_parser("whoami", help="Say whose API token it is")
   ```

3. Add it to `COMMANDS`:

   ```python
   COMMANDS = {"status": cmd_status, "whoami": cmd_whoami, "wordcount": cmd_wordcount}
   ```

4. Tell the bot about it in `skill.md`, below `status`:

   ```markdown
   - `whoami`: `{"status": "ok", "name": "..."}`, the name that the service has for the user's token.
   ```

`raise_for_status()` turns a refusal into an error, and the bot gets its text, such as `Client error '401 Unauthorized' for url 'https://api.example.com/me'`.

- **Send the token in a header, never in the address.** That text has the whole address. With `?token=…` in it, the bot would see the secret that `"sensitive":true` keeps from it. If a service takes a token in no other way, catch every error of the call and return a message of your own.
- **Always set a timeout.** `requests` has none by default, and the bot waits for the program.
- If the answer has text that somebody else wrote, add [`companion_skills: [untrusted_input]`](#write-the-instructions).

## Try it

1. Install the package into your checkout:

   ```bash
   cd ~/src/istota
   uv pip install -e ../example-plugin
   ```

   Changes to the program count at once. After a change of `pyproject.toml`, run this again.
2. See whether Istota accepts it. The check needs a settings file, and the example in the checkout will do:

   ```bash
   uv run istota -c config/config.example.toml doctor --only skills.plugins
   uv run istota -c config/config.example.toml doctor --deep --only skills.plugin_imports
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
