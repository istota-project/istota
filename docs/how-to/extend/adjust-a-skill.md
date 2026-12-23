---
sidebar_label: Adjust a skill
---

# How to adjust a skill

This guide shows you how to add your own rules to one of the bot's skills, such as how you name notes or which calendar to use. They apply to you only. For a custom skill, see [how to write a skill without code](write-a-skill-without-code.md), or [how to write a plugin](write-a-plugin.md) if it needs a program.

## Decide where the rule goes

Your rules for a skill are read only when that skill is loaded, and the bot decides that for each task. So ask: would it be wrong to ignore the rule while the skill is not loaded?

- **It would be wrong.** Put it in `USER.md`, which is read every time. "Never write a new file to the base notes folder" is one: the task that breaks it may not look like a task about notes.
- **It would not matter.** Put it with the skill. How a note is named matters only when one is written.

Think of the action, not the topic. If something can be done without the skill, a rule about it belongs in `USER.md`. Rules about your `CRON.md` are an example, since any task can edit that file and one mistake in it stops all your jobs.

A rule for two skills goes into both files. One for three or more goes into `USER.md`.

## Add the rule

Ask the bot: "Add this to my configuration of the notes skill: …". Or write the file yourself:

1. In your files, open the folder `config/skills` in the bot's folder. Make it if it is not there. It has to be a real folder, not a link.
2. Make a text file with the exact name of the skill and `.md`, in lower case, such as `notes.md`. `!skills` lists the names.
3. Write what you want in plain text or lists. Use no headings larger than `###`.

Write only your additions. Do not copy the skill's own text into the file: the bot would get two versions that contradict each other.

`sensitive_actions` and `untrusted_input` take no additions.

To take a rule back, delete it from the file, or delete the file.

## Check that it worked

Nothing warns you about a misspelled name, and such a file is ignored. So ask the bot to run `istota-skill skills overlays` and show you the result. Your skill must be there with `binds: true`. Otherwise [`reason`](../../reference/files/skill-overlays.md#checking) says what is wrong.

## Related

- [Skill overlays](../../reference/files/skill-overlays.md)
- [About skills](../../explanation/skills.md)
- [Skills](../../reference/skills.md)
