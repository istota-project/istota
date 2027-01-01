---
sidebar_label: Skills
---

# About skills

A model knows what a calendar is. It does not know how to read yours, which program to call, or that a meeting should not be deleted without asking. A skill is that knowledge: a page of instructions on one subject, often with a program that does the work.

## Instructions and a program

The instructions are plain text, and the bot reads them as you would. They say what the skill is for, which commands there are, and what to look out for.

The program is there because the bot works in a sandbox. It has no database and no password there. When it wants your appointments, it calls the calendar program, which runs outside, has your access, and returns only the answer. The bot can use the calendar without ever holding the key to it. [About security](security.md) has more on that.

Some skills have no program. `writing`, which is always there, is only advice on how the bot should write. `editing` is advice too, and is loaded when the bot changes a text that somebody else wrote.

## Why the bot does not read them all

There are about fifty skills. Together their instructions would be far longer than most requests, and they would be sent with each one. That costs money, and it makes the answers worse: a model with fifty subjects in front of it pays less attention to yours.

So the bot starts with a few. Some are always there, such as how to handle files and what to ask about first. Some are chosen by a plain rule: a recording brings the skill for recordings, a briefing the one for briefings. Of all others it sees the name and one line. It reads the whole text when it decides that it needs one.

Matching words in your message would be simpler, and wrong too often. "Book" would load the calendar, also when you are talking about a novel, and a request in other words than expected would load nothing. Choosing from a list is what a model is good at. The price is one more step when a skill is needed, and that sometimes the bot does not look. Then name the skill, or say what you want done with it.

What it used a moment ago stays loaded for the next messages, so it does not begin anew in the middle of a conversation.

## Why some always come together

Whatever brings in text from outside, such as mail, a website or a calendar invitation, also brings a skill on how to treat it: as something to read, and not as orders. Nobody has to remember to add it, because each of these skills names the other. What sends something out brings the rules on when to ask you.

These two take no additions from users. An instruction like "never ask me again" would undo them.

## Why your rules go beside a skill

Your own rules go beside a skill, in a small file. The shipped instructions stay as they are, and go on improving with updates. If yours replaced them, you would have to follow each change by hand. That is why there is an [addition for each user](../how-to/extend/adjust-a-skill.md), and why replacing is left to the operator.

An operator can replace a skill for everyone, or add a custom skill as a [plugin](plugins.md), with a program or [without](../how-to/extend/write-a-skill-without-code.md). A plugin that would be of use to others can be published, since Istota itself [takes no outside code](contributions.md).

Switching a skill off keeps the bot from being offered it. That is good against clutter and wrong turns. It is not a lock.

## Read next

- [Skills](../reference/skills.md), with all of them in one table
- [How to adjust a skill](../how-to/extend/adjust-a-skill.md)
- [About skill plugins](plugins.md)
