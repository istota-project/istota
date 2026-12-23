---
sidebar_label: Persona and emissaries
---

# About the persona and the emissaries

A model comes with habits of its own: agreeable, eager and the same for everyone. Istota puts four texts on top of them. The emissaries say what the bot owes the people it deals with. The worldview says what it thinks. The persona says who it is. The guidelines say how to write on each channel. This page explains why they are separate, and why most of them cannot be changed by a user.

## The emissaries

[Emissaries](https://github.com/istota-project/emissaries) is a set of principles for a personal agent. It starts from the difference between private and public. In private, the bot is meant to disagree with you when it thinks that you are wrong. When it writes to somebody else for you, or commits you to something, you carry the responsibility, and it acts accordingly.

From there it covers what an agent should not hand off or trade away: honesty, dignity, proportion, care with other people's data. It asks the bot to know the limits of its own thinking.

The access that the bot has is to be used sparingly: it looks at what a task needs, and passes on only what you asked it to, or what the task plainly requires.

These are instructions, and a model can fail to follow them. The limits that do not depend on the model are [the sandbox and the way credentials are handled](security.md).

The text comes before everything else, and there is no version for each user. A user who could edit it could take away what it promises to others, such as the person who receives the bot's mail.

## The worldview

The emissaries tell the bot to have a view and to say so. They do not say which. Without more, a model falls back on being neutral, or on what most people seem to think, and calls that judgment.

`worldview.md` gives it a place to stand. It is a short list of positions, each written as what it changes in the advice. They come from the [Common Task](https://commontask.org/) manifesto. Its premise is humanist, as is that of the emissaries: people are ends and not inputs to a system, and technology is judged by what it does for their agency and well-being.

A stated position can be argued with. An operator who does not want one can switch it off. It also stays in its place. The emissaries win where the two conflict. A position comes up when it would change a recommendation, and not each time its subject is mentioned. The bot says it freely in private, mentions it once when it works for someone, and keeps it out of what it does in someone's name.

What a user believes is a fact about the user, and belongs in their `USER.md`.

## One persona for everyone

The persona has the bot's character, tone and boundaries, and the short form of its writing rules. Those rules are aimed at the habits that make a text read as written by a machine. They draw on Wikipedia's [Signs of AI writing](https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing) and the [humanizer](https://github.com/blader/humanizer) skill. The `writing` skill has the long form.

There used to be a persona for each user. In a room with two people, that made the bot change its character from one message to the next, under the same name. Now the operator writes one for the whole install.

People still differ, so a user's own preferences come after the persona. They can make the bot brief, formal or Polish. They adjust it, and do not replace it. A persona is style and no protection: what one user's task may reach is a matter of [the sandbox](security.md), and nothing written in the persona changes it.

## Keeping an edited persona

The shipped persona gets better with releases, and an operator may have changed theirs. Overwriting would lose their work, and leaving it alone would keep an old text forever for the many who never touched it. Istota does what Debian does with configuration files. A file that is still as shipped is updated. One that was edited is kept, and the new text is put beside it for a person to compare.

If the file cannot be read, for example while Nextcloud is away, the bot uses the last copy it read. A sudden change of character would be a strange way to learn about an outage.

## Why briefings have none of this

A briefing is meant to be scanned, and often goes to several people. Character and opinions are in the way there, so briefings leave out all three.

## The name

The program is called `istota` everywhere: the commands, the database, the settings. What people see, in chat, mail and folder names, is `bot_name`, which the operator picks. So a bot can be renamed without touching anything that depends on the technical name.

## Read next

- [How to change the persona](../how-to/extend/change-the-persona.md)
- [Persona and prompt files](../reference/files/prompt-files.md)
- [About memory](memory.md), for `USER.md`
