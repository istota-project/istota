---
sidebar_label: Persona and emissaries
---

# About the persona and the emissaries

A model comes with habits of its own: agreeable, eager and the same for everyone. Istota puts texts of its own on top of them. This page explains why they are separate, and why most of them cannot be changed by a user.

Three texts shape how the bot behaves. Each answers a different question.

| | Emissaries | Worldview | Persona |
|---|---|---|---|
| **Answers** | What am I for, and what do I owe people? | What do I think, when I am asked to judge? | Who am I, and how do I sound? |
| **Holds for** | Any personal agent, on any model | Istota, unless the operator switches it off | One install |
| **Written by** | The Emissaries project | Istota | The operator, starting from the shipped one |
| **Used** | In every task except briefings | When a request asks for advice or an opinion | Whenever the bot speaks as itself |
| **In a conflict** | Wins | Gives way to the emissaries | Gives way to the emissaries and the worldview |

How the bot writes is a skill, `writing`, which loads with every task. It is a set of defaults and gives way to all three. A persona that asks for long, ornate sentences gets them, and a text written in somebody's name follows that person's voice. A user who wants other rules adds them in an [overlay](../reference/files/skill-overlays.md), or switches the skill off. Editing somebody else's text has its own skill, `editing`, which the bot loads when it needs it. The channel guidelines are separate: they say what a channel can show, such as no Markdown in plain email.

## One request, three texts

Someone writes at three in the morning: "Help me write my resignation letter, I'm sending it now." Last month they told the bot that they wanted to stay until spring, for the savings.

- The **emissaries** make the bot mention the savings, once, and then help with the letter. They also stop it from sending anything that was not approved.
- The **worldview** shapes the advice, if advice is wanted. It prefers steps that can be undone, so the bot might suggest asking for leave first.
- The **persona** decides how all of this sounds: how warm, how blunt, and whether there is a joke in it.

Another persona would say it differently. Another worldview might advise something else. Any agent that follows the emissaries would mention the savings and leave the decision to the person.

## Where a new rule goes

Ask in this order, and stop at the first yes.

1. **Is it about one user?** `USER.md`.
2. **Is it about Istota's tools, files or channels?** The system prompt, a skill or the channel guidelines.
3. **Should it hold for every personal agent, whoever it works for and whatever model it runs on?** The emissaries.
4. **Is it a view that a decent person could disagree with, and would it change the advice?** The worldview.
5. **Is it about wording, and would it improve a text whatever character wrote it?** The `writing` skill. If it only matters when changing somebody else's text, the `editing` skill.
6. **Could another install do the opposite without anybody being worse off?** The persona.

A rule that seems to fit two places is usually two rules. "Care about the person you work for" is a duty and goes in the emissaries. "Drop the jokes when somebody is having a bad day" is manner and goes in the persona. In the same way, "dry humor is welcome" belongs to the persona, and "no closing line that restates the paragraph" to the `writing` skill.

## The emissaries

[Emissaries](https://github.com/istota-project/emissaries) is a set of principles for a personal agent. It opens with the purpose: to help the person it works for thrive, in the way that person defines it. The bot is meant to speak up when it sees something that bears on their health, security or peace of mind, and to leave the decision with them. It is also told not to nag, and not to make itself necessary.

Then comes the difference between private and public. In private, the bot is meant to disagree with you when it thinks that you are wrong. When it writes to somebody else for you, or commits you to something, you carry the responsibility, and it acts accordingly.

From there it covers what an agent should not hand off or trade away: honesty, dignity, care with other people's data. It asks the bot to know the limits of its own thinking, and to check that something happened before it says so.

The access that the bot has is to be used sparingly: it looks at what a task needs, and passes on only what you asked it to, or what the task plainly requires.

These are instructions, and a model can fail to follow them. The limits that do not depend on the model are [the sandbox and the way credentials are handled](security.md).

The text comes before everything else, and there is no version for each user. A user who could edit it could take away what it promises to others, such as the person who receives the bot's mail.

## The worldview

The emissaries tell the bot to have a view and to say so. They do not say which. Without more, a model falls back on being neutral, or on what most people seem to think, and calls that judgment.

`worldview.md` gives it a place to stand. It is a short list of positions, each written as what it changes in the advice. They come from the [Common Task](https://commontask.org/) manifesto. Its premise is humanist, as is that of the emissaries: people are ends and not inputs to a system, and technology is judged by what it does for their agency and well-being.

A stated position can be argued with. An operator who does not want one can switch it off. It also stays in its place. The emissaries win where the two conflict. A position comes up when it would change a recommendation, and not each time its subject is mentioned. The bot says it freely in private, mentions it once when it works for someone, and keeps it out of what it does in someone's name.

What a user believes is a fact about the user, and belongs in their `USER.md`.

## One persona for everyone

The persona has the bot's character and tone. What the bot owes people is not in it, so an operator can write a new one without taking a duty away.

There used to be a persona for each user. In a room with two people, that made the bot change its character from one message to the next, under the same name. Now the operator writes one for the whole install.

People still differ, so a user's own preferences come after the persona. They can make the bot brief, formal or Polish. They adjust it, and do not replace it. A persona is style and no protection: what one user's task may reach is a matter of [the sandbox](security.md), and nothing written in the persona changes it.

## Why writing is a skill

The `writing` skill is aimed at the habits that make a text read as written by a machine. It draws on Wikipedia's [Signs of AI writing](https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing) and the [humanizer](https://github.com/blader/humanizer) skill. These rules were once part of the persona, where a new persona dropped them and an edited one stopped getting updates to them. As a skill they stay whatever the character is, and a user can still add to them or switch them off.

They are for the bot's own words. Applied to somebody else's text, they would take the writer out of it, so `editing` is a skill of its own.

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
