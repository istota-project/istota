---
sidebar_label: Persona and prompt files
---

# Persona and prompt files

The files that give the bot its character and standing rules. All but `PERSONA.md` are part of the release, in `config/` of the checkout, and an update brings the new version.

| File | Holds | Switched with |
|---|---|---|
| `emissaries.md` | What the bot is for and what it owes people. Comes before everything else | [`emissaries_enabled`](../configuration/core.md#top-level-settings) |
| `worldview.md` | The positions the bot judges from | [`worldview_enabled`](../configuration/core.md#top-level-settings) |
| `persona.md` | The shipped persona, which is character and manner, used until there is a `PERSONA.md` | |
| `PERSONA.md`, at the top of the [workspace](workspace.md) | The operator's persona, for every user and room | |
| `guidelines/<source>.md` | How to write for one channel | |
| `system-prompt.md` | A shorter system prompt | [`custom_system_prompt`](../configuration/models-and-brain.md#brain), off by default |

The emissaries, the worldview and the persona are read in this order, and the earlier one wins where they conflict. They are left out of briefings, and of any task with a skill that has `exclude_persona: true`. How the bot writes is in none of them: that is the [`writing` skill](../skills.md), which gives way to all three and to the user's preferences.

No task can open these files. The bot gets their text.

## `PERSONA.md`

Istota compares the file with the shipped persona when it starts and every five minutes.

| State | What happens |
|---|---|
| Missing | The shipped persona is written there |
| The same as any persona ever shipped | Replaced when a release has a new one. This includes a file that somebody changed back to an older shipped text. Line endings and spaces at the ends do not count |
| Edited | Kept. When the shipped persona changes, the new text is written beside it as `PERSONA.md.shipped`, and `istota doctor` warns under `config.operator_persona`. The same happens the first time Istota sees an edited file |
| Empty | The shipped persona is used. The file stays empty and is not updated |
| Not readable: a link, not UTF-8, or over 64 KiB | The last good copy is used, which is kept in the database, or else the shipped persona. `istota doctor` says why |
| The workspace is not there | The same |

`{BOT_NAME}` and `{BOT_DIR}` stand for the bot's name and its folder name. A change counts from the next task on.

Older releases had a persona for each user. When such an install is updated, a copy that was never edited is deleted, and an edited one is renamed `PERSONA.md.retired` in the user's folder and no longer read. Its owner is told once.

## Guidelines

Each is read for the tasks that came in over that channel.

| File | For |
|---|---|
| `talk.md`, `web.md`, `email.md`, `sms.md`, `whatsapp.md` | Messages on these |
| `briefing.md` | Briefings |
| `assignment.md` | One round of work on an assignment |

A file with the name of another source is read as well. `{user_id}` can be used in them too. A `## ` heading that ends in `<!-- files -->` marks a section about handing over files. It is left out when the task cannot reach the user's files.

## `system-prompt.md`

About 1,100 words on tools and working habits, without the parts of Claude Code's own prompt that are about an editor or a person at a terminal. With `claude_code` it replaces that prompt. With `native` it is added to Istota's own.

## Used by

- [How to change the persona](../../how-to/extend/change-the-persona.md)
- [About the persona and the emissaries](../../explanation/persona-and-emissaries.md)
