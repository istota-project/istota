---
sidebar_label: Change the persona
---

# How to change the persona

This guide shows you how to give the bot another character, and how to keep up with the shipped one afterwards. There is one persona for the whole install, for every user and every room, so this is for the operator.

If only one person wants something else, such as another language, shorter answers or a standing instruction, it does not belong here. They tell the bot, or write it into their own `USER.md`.

## Edit it

1. Open `PERSONA.md` at the top of the bot's file folder, beside `Users/` and `Channels/`:
   - on a server with local storage, `/srv/app/istota/data/workspace/PERSONA.md`
   - with the workspace in Nextcloud, in the bot's Nextcloud files
   - on a Mac, `~/Istota/PERSONA.md`, or in the folder you chose
2. Keep a copy of the file before you change much. The workspace has no versions of its own, unless it is in Nextcloud.
3. Change the text. Write `{BOT_NAME}` where the name goes, so that a new name needs no edit. Keep the file under 64 KiB.

On a server, edit it with `sudo -e`, which keeps its owner.

The bot uses the new text from the next task on. You do not have to restart anything, and an update keeps your file.

The bot's name is not in the persona. Change `bot_name` [on the Configuration page](../operate/change-configuration-from-the-web.md). The bot's folder in the workspace is named after it too.

## When a release changes the shipped persona

If you never edited the file, there is nothing to do: it is updated.

If you did, yours is kept. The new text appears beside it as `PERSONA.md.shipped`, and `istota doctor` warns under `config.operator_persona`.

1. Compare the two, and take over what you want. If your copy still has a section on writing style, you can delete it: those rules are now in the `writing` skill, which every task loads, and a copy in the persona puts them in the prompt twice. Keep the lines that you changed, because the persona wins over the skill.
2. Delete `PERSONA.md.shipped`. The warning ends.

## Go back to the shipped persona

Delete `PERSONA.md`. This throws your text away, so keep a copy if you may want it again. Istota writes the shipped one within five minutes, and updates it from then on.

Do not empty the file instead. The bot then uses the shipped persona too, but the file stays empty.

## If you come from a release with a persona for each user

Before you update, look for users who put a role or standing instructions into their own `PERSONA.md`. Move that text into their `USER.md`, under one `## ` heading that ends in `<!-- pinned -->`, so that the [nightly tidying](../../reference/memory.md#usermd) leaves it alone.

The update stops reading those files. One that was edited is kept as `PERSONA.md.retired` in the user's folder, and one that was not is deleted. To see beforehand what would happen to each:

```bash
sudo istota-stack exec python -m istota.maintenance.persona_retire --list
```

## Check that it worked

```bash
sudo istota doctor --only config.operator_persona
```

It says which persona is in use. If it says that the file was refused, for example because it is a link or too large, the bot goes on with the last good copy. Then ask the bot something, and see whether it answers in its new voice.

## Related

- [About the persona and the emissaries](../../explanation/persona-and-emissaries.md)
- [Persona and prompt files](../../reference/files/prompt-files.md)
