---
sidebar_label: Memory
---

# About memory

A language model remembers nothing. Each task starts empty, and whatever the bot seems to know about you is text that Istota puts in front of your message. So memory is a question of what is written down, who writes it, and which part is read when. This page explains the choices behind it.

## Why there is more than one

One long file about you would be simple. It would also be sent with every message, and most of it would be about something else. So Istota keeps several kinds, by how they are used.

`USER.md` is for how the bot should act: answer briefly, never book before ten. A rule has to be there every time, since the bot does not know when it is about to break one. That is why the whole file is always read, and why it should stay short.

Facts are for what is true: where you work, what you are allergic to. They change, and they have dates. As sentences in a file, the old employer would stand beside the new one until somebody tidied up. As facts, the new one ends the old one, and the bot can still say where you worked before.

Dated memories are the bot's diary. A day has more in it than rules and facts: a plan that changed, the reason for a decision. The last few days are read with each message, and older ones only when the bot looks for them.

The search index is the way back to everything else. It has the conversations themselves, so the bot can find what was said in March without carrying it around.

A rule about one skill belongs with that skill, in an [overlay](../reference/files/skill-overlays.md). It is read when the skill is.

## It writes without asking you

You can tell the bot to remember something, and it will. But most of what it knows it wrote down itself. Every night a model reads your conversations of the day and notes what looks lasting. Nobody approves the result.

The alternative is a question after each conversation, and people stop reading those. The price is that it can note something wrong, or something you would rather have forgotten. That is why these memories are plain files and short statements that you can read, change and delete, and why the nightly pass does not touch `USER.md` unless the operator allows it. What the bot knows about you is a note. What it does for you is an instruction, and an instruction should not change overnight.

Reading the conversations costs a model call, and it sends them to the model provider once more. The provider has seen them before, when you had them. If your install uses one provider for chat and another for its main brain, though, the nightly pass goes to the second.

## Private memory and shared rooms

In a private room the bot has all of it. By SMS it has only `USER.md`, since a text message can be forged. In a room with others it has none of it at hand, even when you are the one who asks. Memory is loaded without a request, and the answer is read by everyone. A question about lunch could come back with a remark about your diet.

You can still ask for something there, and then the bot looks it up. The difference is that you asked, in front of these people. A guest cannot do this with your memory.

A stranger's mail is the difficult case. The bot answers it for you, so it should know how you want to be represented, and it reads `USER.md`. If you let it answer unknown senders, it does not, until you choose that. It does not look into the rest. Otherwise the stranger's words would decide what is searched, and the reply would carry it out of the house. If your `USER.md` has private things in it, [leave it out for such mail](../reference/messaging/email.md#what-somebody-elses-mail-can-reach).

Rooms and groups have memories of their own, and what is in them belongs to everyone there. Any member can write into them. So the bot treats their text as something somebody said, and not as an instruction from you.

## Why forgetting takes several steps

Memory is made of copies. A sentence you wrote is in the conversation, in the search index, perhaps in that day's file and in a fact, and by then in last night's backup. That is what makes the bot good at remembering, and it makes forgetting laborious. "Forget that" reaches the place the bot thinks of.

There is also a trap in it. The request to forget is itself a conversation, and the next night it is read like any other.

Istota could promise more than it does here. Instead, the reference has [a table of what each deletion leaves](../reference/memory.md#after-something-is-deleted), and the guide has the order that works. If you know beforehand that something should not be kept, an [incognito room](../reference/web-chat.md#incognito-rooms) is better than any deletion. Istota keeps it out of the search index and the nightly pass, and tells the bot to write nothing into your memory from there. That last part is an instruction and not a lock.

## Who can read it

Memory is private from other users, and not from the server. Whoever runs the install can open the files and the database. If you run it on a machine of your own, that is you. If it is somebody else, you trust them with this as with your mail.

The model provider gets every prompt, with the memory in it. No setting changes that, except a model that runs on a machine of your own.

## Read next

- [How to correct what Istota remembers](../how-to/records/correct-what-istota-remembers.md)
- [Memory](../reference/memory.md)
- [About shared rooms](shared-rooms.md)
