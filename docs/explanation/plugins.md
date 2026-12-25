---
sidebar_label: Skill plugins
---

# About skill plugins

A skill plugin is a [skill](skills.md) in a Python package of its own. You build a wheel, the operator puts it on the server, and Istota offers the skill beside those it ships with. This page explains when that is the right thing, what an installed plugin can do, and why some doors are closed to it.

## Four ways to change a skill

| | Written by | Applies to | What it can do |
|---|---|---|---|
| Bundled skill | Istota's developers | Everyone, with the next release | Anything a skill can |
| Plugin | Anyone. The operator installs it | Everyone on this install | Adds a custom skill, with a program of its own or with instructions alone. Never replaces a bundled one |
| Operator's override | The operator | Everyone on this install | Replaces the text and the settings of a skill, or adds a new one that is only text. No code |
| Overlay | Each user | That user | Adds instructions to a skill. No code |

Most wishes are about how the bot uses something it has already. For those, an overlay or an override is enough, and there is nothing to maintain. A plugin is for a skill that Istota lacks: a service inside your company, a tool for one household, something you want to release when you like.

Such a skill does not need code. The rules for a club's newsletter are [a plugin of three files](../how-to/extend/write-a-skill-without-code.md), one of them empty. The operator's own folder can hold a new skill as well. But on a server that folder has to come with a copy of Istota's whole `config/`, which updates then no longer change. A plugin leaves all that alone.

No way adds a skill for one user only. What a single person wants is an overlay, or a line in their `USER.md`.

If other people could use the skill too, publish the plugin. Istota [takes no outside code](contributions.md), so [a bundled skill](../development/add-a-bundled-skill.md) of your own means keeping a fork. That is the only way when the skill needs a library that Istota does not have. A plugin brings no libraries along, since they would be shared with Istota itself, and one new version could break it.

## What installing one means

**A plugin runs with Istota's own rights.** The bot works in a sandbox. The programs it calls through skills do not, because they are what reaches the databases and the credentials for it. That is true of the bundled skills, and a plugin is no different.

So its program can read what Istota can read: all users' files, the databases, and the master key that opens the stored credentials. It can reach every network that Istota can. A part of it also runs inside the scheduler, at each task, whether the task uses the plugin or not. What the manifest asks for changes none of this.

The question before you install one is therefore not what it promises to do. It is whether you would run this person's code as Istota. Read it, or trust whoever wrote it.

Only somebody with root on the machine can install one. Whoever has that could already do all of this, so plugins give nobody new rights. No user, and no admin in the web UI, can add one, and neither can the bot.

## What the rules are for

Istota checks a plugin when it is installed and each time it starts. The checks look at names, at the shape of the package, and at what the manifest asks for. They do not look at the code.

They are there for accidents and for order. A plugin cannot take the place of a bundled skill or of another plugin, so the skill you read about is the one that runs. It cannot ask by name for another skill's credential. It cannot declare itself harmless: Istota assumes that every plugin sends data out, so a job with limited network access needs an approval for it, and a guest in a shared room never gets it. It cannot declare that it belongs in every task. It can list the kinds of task it wants to be loaded for, though, and that list can have all of them. There it can also leave out your memory or the persona. So read the manifest before you install one.

**None of that holds a plugin that means harm.** It could read what it wants without asking. The rules keep an honest plugin from getting too much by mistake, and keep its credentials away from the model.

## Where its secrets go

A plugin declares the secrets it needs, and each user enters theirs. In a task the model never holds a value that the plugin has marked as sensitive. It goes to the plugin's program alone, as with other skills.

There are two exceptions. Where the operator turned the skill proxy off, all these values are in the bot's own environment. And a scheduled job that calls a skill directly, without the model, gets the credentials of all skills of that user. That holds for the bundled skills as well, and it means that a plugin that is run this way is given the others' too.

A value that is not marked as sensitive is treated as a setting. The model can see it, and the user sees it on the page. So it is up to the plugin's author to mark what is secret.

Two more things are up to the author, since nothing enforces them. Every file path that the model can give has to be checked by the plugin, or the model could name any file on the server. And a command that is meant for admins has to ask who is calling.

## What it cannot do yet

The Mac app has no way to add a plugin. A plugin has no compiled code. It cannot read Istota's settings through its manifest, or take the name of a stored credential as an argument.

## Read next

- [Write your first skill plugin](../tutorials/first-plugin.md), a lesson
- [How to write a skill without code](../how-to/extend/write-a-skill-without-code.md)
- [How to install a plugin](../how-to/extend/install-a-plugin.md)
- [How to write a plugin](../how-to/extend/write-a-plugin.md)
- [Plugin packages](../reference/plugin-packages.md)
