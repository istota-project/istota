---
sidebar_label: Shared rooms
---

# About shared rooms

An assistant that knows your calendar, your mail and your files is a private thing. Put it in a room with other people and three questions come up. Whose assistant is it? When should it speak? And who gets to know what?

## Whose assistant it is

It is the assistant of whoever is speaking. If Alice and Bob share a room, Alice's question is answered with Alice's calendar, and Bob's with his. Bob cannot ask for Alice's calendar. Neither sees anything of the other's, unless one of them has it said aloud.

That last part matters most. When you ask in a shared room, the bot can use everything it can use in your private chat, and the answer is there for everyone to read. Istota treats your asking there as your decision that they may. It does not hold back because a guest is listening. The bot's character stays the same for everybody, since the operator chose it for the [whole install](persona-and-emissaries.md#one-persona-for-everyone).

One thing it does hold back. In a private chat the bot is given your personal memory with each message, without your asking. In a shared room it is not, or a question about lunch might come back with something from your health notes. You can still ask what you once noted. The answer is then in the room. Your own mail on a thread is an exception: there the bot does have your memory, as with any mail you send it.

The bot is also told not to answer a personal question in front of others, about your health or your money, say, but in your private chat. That is an instruction to a model. It helps when you forget, and it is no guarantee. What must not be read in the room is better asked elsewhere to begin with.

## People who are not users

A room often has guests: a friend in the Talk group, a cousin's phone number, whoever is on the mail thread. They have no assistant here. When the bot answers one of them, it does so for the host, the member whose room it is.

A guest gets very little. The bot has none of the host's files, accounts or memory for that answer, and does nothing but reply. The host can also have each answer shown first, or have guests not answered at all. In a WhatsApp group showing first is the rule from the start.

A mail thread works in another way, because it is one person's correspondence. The host is the only member, and other people's mail is handled with a short list of tools and, unless the host changes it, with what the host has written about themselves in `USER.md`. What protects it are the [checks on mail](../reference/messaging/email.md#what-somebody-elses-mail-can-reach), before an unknown sender is answered and before a reply goes out.

The bot reads what other people in the room wrote, and one of them could write something meant to steer it. Their words are marked as somebody else's, which makes this harder and not impossible. What a task has access to is limited in other ways, which do not depend on the model. For a guest, that limit is firm where Istota runs in its sandbox. For your own question there is no such limit.

## It listens even when it does not answer

The bot records what everyone writes in the room, whether it answers or not, and whether the writer has an account or not. It has to, to know what a question is about when somebody asks one. "Reply only when addressed" makes it quieter. It does not make it listen less. Nor does turning off answers to guests. In a Talk group it also reads the latest messages from before it came.

The people in the room did not all choose this. That is why the bot introduces itself when the first guest is there, and why anybody can switch it off, a guest too. From then on it records nothing in that room, and nobody can have it read the Talk conversation, or the mail of the thread, from another chat. To bring it back takes a member, and the consent of everyone who switched it off, as long as they are there. What it had recorded before is not deleted by this. On a mail thread it does not introduce itself, but the operator can have a line added to its mails.

## Why it is sometimes silent

Two people talking do not want a third voice after each sentence. So a small model reads along and decides whether a message is for the bot. When it is in doubt, or does not work, the bot is silent. A wrong silence costs you the bot's name, typed once. A wrong answer interrupts.

Addressing the bot goes around this model. A member who mentions it is answered even if the model is down.

In a friendly room, as a new install has it, the model lets more through and the bot decides for itself in the end. That is why it sometimes answers a joke, and why it can read a message, work on it and then say nothing.

## People who come later

An invitation gives access to what is in the room. A new member should be able to catch up, and to ask the bot about something that was settled before they came. So the bot goes on using all of the room's history when somebody joins, in every kind of room.

**What was said in a room can come up in front of whoever joins it, also what you wrote there while you were alone with the bot.** What should stay between the two of you belongs in a private room. In a web room the newcomer also sees every message from the start, so whoever adds them is told how much that is. In Talk and WhatsApp the app decides what a newcomer sees, but the bot may still answer from the rest.

The bot uses only what the room shows. If a room was yours alone, how it worked on an answer there, such as the files it opened, is left out once somebody else is in the room. The newcomer does not see it in web chat either, while you still do. A scheduled job that runs in the room and sends its answer elsewhere is left out too. The room's notes, `CHANNEL.md`, are read by everyone, whenever they came.

If the past is not for them, start a new room.

## People who go

Whoever leaves no longer sees the room here. What they wrote stays with the others, and what they read stays with them. Nothing is taken back from anyone's phone or mailbox. The room also keeps a location you shared, and the answers the bot gave with your data.

If the host goes, the bot falls silent in a Talk room until a member takes over. It does not choose one, since answers to guests run on the host's behalf, and nobody should find themselves in that place without having said so. A WhatsApp group it leaves. A room that a group runs is different, because the owners said so beforehand: one of those in the room takes the place at once, and the bot stays.

## Groups

A room is a conversation, and a [group](../reference/groups.md) is the people. A family has the same plumber in every conversation, so its notebook goes with the family.

The notebook has one rule: everything in it may be said in front of every member, now and later. There is no way to hide a line from one of them, and whoever joins next year reads what is written today. For anything else there is your own memory.

The bot follows the rule from its side. In a room where one person is not in the group, it is not given the notebook at all. It is not asked to keep quiet about it. Neither does it write there by itself, since only a person can say what everyone may know.

A group's own room goes with the group in the same way. Whoever is in the group is in the room, and reads all of it.

That works in web chat, where Istota decides who is in a room. Talk and WhatsApp keep their own lists, and other people change them. Istota could make such a list follow the group, but then the bot would have to be an admin of every WhatsApp group, and a mistake here would throw somebody out of a conversation there. So it leaves the list alone and looks at it before each answer. While everyone on it is in the group, the notebook is used. As soon as one person is not, it is not, for anybody's question. Letting the members go on using it would show a client or a neighbour the group's notes without anyone having decided that.

A group can still run such a room. Its host gives up the settings, and an owner takes on a room in whose name guests may be answered, so it takes the word of both. From then on the owners who are there decide. If none of them is there, the host does, because the conversation goes on without them and somebody has to be able to manage it.

In a room that its group runs, the bot says who is in the way, by name. Everyone in the room can see who is there, and "someone" would only send people looking. It also tells an outsider the group's name, which the owners accept with the room. In a room that is only linked it says nothing, since nobody asked it to speak up there, and the reason is in the room's settings.

## Who else can read it

All of this is about the people in the room, and what the bot does. Whoever runs the server can read what is stored on it, the transcripts included. Talk, WhatsApp and mail keep copies under rules of their own.

## Read next

- [Shared rooms](../reference/shared-rooms.md), with who can do and see what
- [How to share a room](../how-to/chat/share-a-room.md)
- [How to switch Istota off in a room](../how-to/chat/switch-istota-off-in-a-room.md)
