# Write your first skill plugin

We will write a small program that counts the words in a text file, make it a skill of Istota, and ask Istota to use it. You do not need an install. We work in a copy of Istota's source code, in one new folder that you can delete afterwards.

You need a Mac or a Linux computer, a little experience with Python, [git](https://git-scm.com/) and [uv](https://docs.astral.sh/uv/). For the last step you need an API key from [OpenRouter](https://openrouter.ai/) with some credit, since a model answers there. Allow about half an hour.

A plugin is a Python package with two halves: a text that tells the model what it can do, and a program that does it. [About skill plugins](../explanation/plugins.md) says when one is the right thing.

## Get a checkout

Open a terminal and make the folder for this lesson:

```bash
mkdir ~/plugin-lesson
cd ~/plugin-lesson
git clone https://github.com/istota-project/istota.git
```

Now install Istota in it. This can take a few minutes, because it downloads the libraries:

```bash
cd istota
uv sync --extra local --python 3.12
cd ..
source istota/.venv/bin/activate
istota --version
```

The last command prints `istota` and a version number. From here on, stay in this terminal and in the folder `plugin-lesson`. If you ever lose the terminal, open another one and run these lines before you go on:

```bash
cd ~/plugin-lesson
source istota/.venv/bin/activate
```

## Write the package

Make the folders:

```bash
mkdir -p wordcount-plugin/wordcount_plugin
```

A plugin of this kind has four files. We write them in a text editor, one after the other.

The first one describes the package. Save this as `wordcount-plugin/pyproject.toml`:

```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "wordcount-plugin"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = []

[project.entry-points."istota.skills"]
wordcount = "wordcount_plugin"
```

The last line makes it a plugin. It says that there is a skill `wordcount`, and that it is in the package `wordcount_plugin`.

The second one is for the model. Save this as `wordcount-plugin/wordcount_plugin/skill.md`:

```markdown
---
description: Count the words in a text file, and say how long it takes to read aloud
cli: true
---

# Word count

Run `istota-skill wordcount count --file PATH`. PATH is the absolute path of a text file in the user's workspace.

It prints one JSON object: `words` is the number of words, and `seconds` is the time to read them aloud. Tell the user both numbers as they are. If `status` is `error`, tell the user what `error` says.
```

The line `description` is all that the model sees at first. It reads the rest when it decides to use the skill.

The third one is the program. Save this as `wordcount-plugin/wordcount_plugin/__init__.py`:

```python
"""Count the words in a text file."""

import argparse

from istota.skills._cli import parse_and_resolve, run_skill_cli
from istota.skills._hostpath import host_path

WORDS_PER_SECOND = 2


def build_parser():
    parser = argparse.ArgumentParser(prog="istota-skill wordcount")
    commands = parser.add_subparsers(dest="command", required=True)
    count = commands.add_parser("count", help="Count the words in a file")
    host_path(count, "--file", mode="read", required=True)
    return parser


def count_words(args):
    with open(args.file, encoding="utf-8") as text:
        words = len(text.read().split())
    return {"status": "ok", "words": words, "seconds": round(words / WORDS_PER_SECOND)}


def main():
    args = parse_and_resolve(build_parser())
    run_skill_cli({"count": count_words}, args)
```

The fourth one starts it. Save this as `wordcount-plugin/wordcount_plugin/__main__.py`:

```python
from istota.skills._cli import run_skill_main

from . import main

run_skill_main(main)
```

See whether all four are there:

```bash
find wordcount-plugin -type f
```

It lists `pyproject.toml`, `skill.md`, `__init__.py` and `__main__.py`.

## Run the program

First we need something to count. This makes a folder for the files of an invented user, Alice, with a poem in it:

```bash
mkdir -p workspace/Users/alice
cat > workspace/Users/alice/poem.txt <<'EOF'
The kettle sang a quiet tune,
the cat slept on the stair.
We counted every word by noon
and found that all were there.
EOF
```

Install the plugin into the checkout, and run it for Alice:

```bash
uv pip install -e wordcount-plugin
ISTOTA_USER_ID=alice ISTOTA_WORKSPACE_PATH="$PWD/workspace" python -m wordcount_plugin count --file "$PWD/workspace/Users/alice/poem.txt"
```

It prints this:

```json
{
  "status": "ok",
  "words": 24,
  "seconds": 12
}
```

With `-e`, Istota uses the files in our folder and not a copy of them.

## See it refuse a file

The model will choose the file, so the program must not open just any. Try one that does not belong to Alice:

```bash
ISTOTA_USER_ID=alice ISTOTA_WORKSPACE_PATH="$PWD/workspace" python -m wordcount_plugin count --file /etc/hosts
```

This time `status` is `error`, and the line ends with `"reason": "host_path_refused"`. We did not write that check. It comes from `host_path` and `parse_and_resolve` in our program. A plugin that opens a file [has to use them](../reference/plugin-packages.md#path-arguments), because its program does not run in the [sandbox](../explanation/plugins.md#what-installing-one-means), on a server either.

## Give the checkout its settings

Istota needs to know where its files are, which model to use, and who Alice is. Paste this block as it is. It writes the settings into the checkout, with the path of our folder filled in:

```bash
cat > istota/config/config.toml <<EOF
db_path = "$PWD/state/istota.db"
module_data_dir = "$PWD/state/modules"
temp_dir = "$PWD/state/temp"
workspace_path = "$PWD/workspace"
skills_dir = "$PWD/istota/config/skills"

[brain]
kind = "native"

[brain.native]
provider = "openrouter"
model = "deepseek/deepseek-v4.1-flash-1214"

[security]
sandbox_enabled = false
skill_proxy_enabled = false

[users.alice]
display_name = "Alice"
EOF
export ISTOTA_CONFIG_PATH="$PWD/istota/config/config.toml"
istota init
```

The answer begins with "Database initialized at" and names our folder.

A new terminal now needs the `export` line of this block too, after the two lines from the beginning.

## Ask Istota what it sees

```bash
istota doctor --only skills.plugins
```

One line begins with `OK` and says `wordcount: wordcount-plugin 0.1.0 (wordcount_plugin)`. Istota has found the plugin and accepts it.

If it says `none installed`, or a line begins with `FAIL`, compare `pyproject.toml` and `skill.md` with this page. Then run `uv pip install -e wordcount-plugin` once more, and the doctor again. The advice that the doctor prints behind `->` is for a server. The word at the end of the `FAIL` line is the reason, and [the list of reasons](../how-to/extend/fix-a-plugin-that-does-not-load.md#doctor-gives-a-reason) explains it.

## Ask Istota to use it

**There is no sandbox here.** On a server, the commands that the model starts are shut in. In this checkout they run with your own rights, on a Mac and on Linux alike. They can reach every file that you can, the network, and [the key that you give in the next step](../explanation/security.md#what-istota-relies-on). So ask only what this page asks, and use a key made for this lesson, with a small limit on what it may spend.

1. Give this terminal your key. Run the line, paste the key and press Enter. Nothing appears while you paste:

   ```bash
   read -rs ISTOTA_PROVIDER_OPENROUTER_API_KEY
   ```

2. Start a conversation:

   ```bash
   export ISTOTA_PROVIDER_OPENROUTER_API_KEY
   istota repl
   ```

   It says `user=alice` and waits behind a `»`.

3. Type this and press Enter:

   > How many words are in poem.txt in my folder, and how long does it take to read it aloud? Use the wordcount skill.

Many lines appear. Those with `INFO` and `WARNING` are Istota's log, and we can pass over them here. A line with `▸` stands for each thing that Istota does, and under it is what came back. Under one of them is the JSON of our program, with its 24 and 12.

Then comes the answer. It says 24 words and 12 seconds. The 12 is our own: that we read two words in a second is written only in our program.

If there is an `error:` instead, look at what follows it. `HTTP 401` means that the key is wrong, and `Illegal header value` that nothing was pasted. For both, type `/exit` and begin again with the first step. Do the same if you lose the terminal from here on. If the JSON of our program is nowhere, send this:

> Run istota-skill wordcount count on poem.txt and tell me the two numbers it prints.

## Change it

Read more slowly. In `wordcount-plugin/wordcount_plugin/__init__.py`, change the 2 in `WORDS_PER_SECOND` to 1 and save the file. Then ask in the same conversation:

> I changed the program of the wordcount skill. Run it again on poem.txt. How many seconds is it now?

Now there is a 24 behind `seconds` in the JSON, and the answer says 24 seconds. We installed nothing again and restarted nothing.

Type `/exit` to leave the conversation.

## What you have now

You have a skill of your own: a text that the model reads, and a program that gives the same answer each time. Any Python program that takes arguments, prints JSON and needs no library that Istota lacks can become a skill in this way.

To undo what we did:

- **The folder:** close this terminal, open a new one and run `rm -rf ~/plugin-lesson`. The checkout, the settings, the conversation and the plugin are all in that folder. To keep the plugin, first move `wordcount-plugin` somewhere else. uv keeps the libraries and the Python that it downloaded, for the next time that something needs them.
- **The key:** delete it at OpenRouter. We wrote it into no file, but the commands of the model could read it.

From here:

- [How to write a plugin](../how-to/extend/write-a-plugin.md), with a secret of the user, and as a wheel for a server
- [How to install a plugin](../how-to/extend/install-a-plugin.md)
- [Plugin packages](../reference/plugin-packages.md), with every rule
