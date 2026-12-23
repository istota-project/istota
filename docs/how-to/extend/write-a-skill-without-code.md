---
sidebar_label: Write a skill without code
---

# How to write a skill without code

This guide shows you how to make a custom skill that is only text, such as how your club writes its newsletter, and build it into a file that an operator can install. The text goes into a small plugin. It has no program, so there is no code to write.

Everyone on the install is offered the skill. There is no custom skill for one user alone:

- **For rules of your own** about a skill that exists, [adjust that skill](adjust-a-skill.md).
- **For any other rule of your own,** write it into your `USER.md`.
- **For a skill that has to call a service or work out something,** [write a plugin with a program](write-a-plugin.md).

You need [uv](https://docs.astral.sh/uv/), and [a checkout of Istota](../../development/setup.md) to try the skill in. The commands expect the checkout in a folder `istota`, and make the plugin beside it.

## Write the three files

The skill in this guide is called `newsletter`. Put your own name in its place everywhere. [Some names are taken](../../reference/plugin-packages.md#names).

1. In the folder that holds `istota`, make the package. Its `__init__.py` stays empty, but Istota does not accept the package without it:

   ```bash
   mkdir -p newsletter-plugin/newsletter_plugin
   touch newsletter-plugin/newsletter_plugin/__init__.py
   ```

2. Write `newsletter-plugin/pyproject.toml`:

   ```toml
   [build-system]
   requires = ["hatchling"]
   build-backend = "hatchling.build"

   [project]
   name = "newsletter-plugin"
   version = "0.1.0"
   requires-python = ">=3.12"
   dependencies = []

   [project.entry-points."istota.skills"]
   newsletter = "newsletter_plugin"
   ```

   The last line is the name of the skill and the folder it is in.

3. Write `newsletter-plugin/newsletter_plugin/skill.md`:

   ```markdown
   ---
   description: How the garden club's newsletter is written. Read it before writing or editing an issue
   ---

   # Newsletter

   The newsletter goes to the members of the garden club on the first Friday of the month.

   - Begin with the date of the next meeting.
   - Then one page at most: what happened, what is planned, what is ripe.
   - Address the members as "you". Use no exclamation marks.
   - Name a member only if the user says that they agreed to it.

   Show the user the whole text before it is sent.
   ```

**The bot decides by the `description` whether to read the rest.** Say in it what the skill is for and when to read it, on one line. If the skill has to be read with every task of a kind, such as each briefing, add [`source_types`](../../reference/plugin-packages.md#manifest).

Do not add `cli: true`. It says that there is a program.

## Try it

1. Install the package into your checkout:

   ```bash
   cd istota
   uv pip install -e ../newsletter-plugin
   ```

2. See whether Istota accepts it. The check needs a settings file, and the example in the checkout will do:

   ```bash
   uv run istota -c config/config.example.toml doctor --only skills.plugins
   uv run istota -c config/config.example.toml doctor --deep --only skills.plugin_imports
   ```

   The first says `OK` and `newsletter: newsletter-plugin 0.1.0 (newsletter_plugin)`. The second says `OK` too. For a `FAIL`, [look up the reason](fix-a-plugin-that-does-not-load.md#doctor-gives-a-reason).
3. If an Istota runs from this checkout, restart it. Then ask the bot for a text that the skill is about, and see whether it keeps to your rules. If it does not read the skill by itself, make the `description` clearer.

A change to the text of `skill.md` counts from the next task on. After a change to the fields at its top, restart Istota. After one to `pyproject.toml`, do the first step again.

## Build the wheel

A wheel is the one file that is installed on the server. Build it and look into it:

```bash
cd ../newsletter-plugin
uv build --wheel
unzip -l dist/newsletter_plugin-0.1.0-py3-none-any.whl
```

The list must have `__init__.py`, `skill.md` and the `.dist-info` folder, and nothing else. Then check it as the server will:

```bash
cd ../istota
uv pip uninstall newsletter-plugin
rm -rf /tmp/plugin-tree
unzip -q ../newsletter-plugin/dist/newsletter_plugin-0.1.0-py3-none-any.whl -d /tmp/plugin-tree
uv run python -m istota.lib.skill_module check-tree /tmp/plugin-tree
```

It prints nothing when the wheel is good.

Raise `version` in `pyproject.toml` with each new wheel.

## Install it on the server

Give the wheel to the operator, who follows [how to install a plugin](install-a-plugin.md#install-it). The skill has no credentials, so that section does not apply.

A folder of the operator's own can [hold a new skill too](../../reference/skills.md#which-version-is-used). On a server the plugin is the better way: the folder needs a copy of Istota's whole `config/`, which updates then no longer change.

## Check that it worked

Send `!skills newsletter` in a chat. It shows `Plugin: newsletter-plugin 0.1.0` and `Status: available`. Then ask for a newsletter.

Some tasks do not get the skill, as with every plugin, though `!skills` says that it is available:

| Task | How to allow it |
|---|---|
| A scheduled job with limited network access | [Its owner approves it](install-a-plugin.md#let-a-job-use-it), although the skill sends nothing out |
| A text message (SMS) | Each user adds it in [Settings > Preferences](../../reference/messaging/sms.md#what-a-text-can-reach) |
| Mail that somebody else wrote | An admin [adds it for the user](../../reference/messaging/email.md#what-somebody-elses-mail-can-reach) |
| A guest's message in a shared room | Not possible |

## Related

- [How to install a plugin](install-a-plugin.md)
- [Plugin packages](../../reference/plugin-packages.md)
- [About skill plugins](../../explanation/plugins.md)
