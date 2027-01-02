---
sidebar_label: Shared rooms
---

# Shared rooms

A shared room is a conversation that more than one person reads: a Talk group, a web chat room with several members, a WhatsApp group on the Baileys adapter, or an email thread. SMS and the WhatsApp Cloud adapter have none. The commands are in [Commands](commands.md#shared-rooms).

## People in a room

| Kind | Who |
|---|---|
| Member | An Istota user who belongs to the room. It is in their web chat list |
| Host | One of the members, who decides the room's settings. Answers to guests run on the host's behalf |
| Guest | Everyone else: a Talk guest, a Nextcloud user without an Istota account, a phone number in a WhatsApp group, an Istota user who is not in the room |
| Correspondent | Everyone but the host on an email thread, other Istota users included |
| Bot | Another bot, or this one |

A room is shared when more than one human is present. One person on both Talk and web chat counts once. Bots and people who left do not count.

| Room | Host | Members |
|---|---|---|
| Web | Whoever created it | Added by the creator |
| Talk | Whoever Istota recorded as creator, normally the first user it saw there. Without them, the first member who is present | Istota users in the conversation |
| WhatsApp group | Whoever added the bot's number, or, if that number belongs to no user, another Istota user in the group. A group without any is ignored | Istota users in the group, by their number |
| Email thread | The user whose thread it is | The host alone |
| [Group's room](groups.md#group-rooms) in web chat | The owner who created it, then another owner | The group's members |
| Talk or WhatsApp room [run by a group](groups.md#rooms-on-talk-and-whatsapp) | As above. When the host leaves the room or the group, an owner of the group who is in the room | As above |

A host who is present cannot be replaced. When the host leaves, `!room host` makes the member who sends it the host. Who comes back later has to do the same. In a room that a group runs, one of its owners there takes over without it.

## What is recorded

Every message is recorded with its author before anything decides whether to answer it. That covers messages that nobody addressed to the bot, and those of guests and other bots.

| Room | Recorded |
|---|---|
| Talk, WhatsApp | What is written while the bot is in the group. On Talk also the messages from before, up to [`talk_context_limit`](configuration/messaging.md) (100), which it reads when it is added and can use in its answers. A picture or file nobody addressed to the bot is recorded as a line that says what was sent |
| Web | Every message |
| Email thread | Every mail that reaches the bot and gets past the [confirmation gate](messaging/email.md#which-incoming-mail-waits). A held mail only after its approval |

Nothing is recorded [while the bot is off](#while-the-bot-is-off).

## When a message is answered

The first line that applies decides.

| Message | Answered |
|---|---|
| From another bot | No |
| In a room without a host | No |
| A guest's command, but `!<bot name> off` and `on` | No |
| From a guest, with guest replies `off` | No |
| From a guest, after three answers in a row without a member writing | No |
| In a room that one human reads | Yes |
| Addressed to the bot | Yes |
| Any other | By the [reply mode](#reply-modes) |

The lines on guest replies and on three answers do not hold for email threads, where the [volume limits](messaging/email.md#limits) apply.

### Addressing the bot

| Room | Addressed by |
|---|---|
| Talk | An @mention, or a reply to one of its messages |
| Web | `@name` anywhere, its name as the first word, or a reply to one of its messages |
| WhatsApp group | A mention, its name as the first word, or a reply to one of its messages |
| Email thread | On the host's mail, the bot in To, or its name in the new text. On other mail, its name in the new text, or a message that the host is not on. See [Email thread rooms](messaging/email.md#email-threads) |

A reply to a message in which the bot passed on somebody else's words does not count.

### Reply modes

| `!room speak` | In web chat | A message nobody addressed to the bot |
|---|---|---|
| `classifier` | Decide from context | A small model decides. Without a clear yes the bot stays quiet |
| `mention` | Only when addressed | Not answered |
| `off` | Every turn | Answered |
| `default` | Follow deployment | As [`[speech_gate] mode`](configuration/messaging.md#speech_gate) says, which is `classifier` unless set |

An email thread is always on `mention`.

### Disposition

It has an effect only with `classifier`.

| `!room disposition` | The model says yes to |
|---|---|
| `friendly` | The cases below, and thanks, agreement, a joke, good news, or a remark about what the bot said. The bot can still decide not to answer. Then nothing is posted and nobody is notified |
| `reserved` | A message meant for the bot, a request, or an answer to its question |
| `default` | As `[speech_gate] disposition` says, which is `friendly` unless set |

In a friendly room:

- a remark that follows the bot's answer, from the person it answered, reaches the bot even when the model call fails
- a member's file without a caption in a WhatsApp group is put before the model as well. A guest's file is never opened

### What the small model reads

Up to eight of the room's latest messages, with long ones cut, and the bot's name. They are marked as other people's text. Its reason is stored and is not shown in the room. The sizes, the model and the time limit are [settings](configuration/messaging.md#speech_gate). A message without words, such as a photo alone, is not put to it, but for the file above. Each call is in [Usage records](usage.md#where-a-call-came-from) as `speech_gate`.

### Acknowledgements

In a friendly room, a message that only thanks, agrees, jokes or celebrates gets an emoji on Talk and in WhatsApp groups, and one short line in web chat. If the emoji cannot be sent, it gets the short line too. The operator [chooses the emoji](configuration/messaging.md#speech_gateack_reactions).

### Quoting

An answer quotes its message when something else was posted in between. The latest message is answered without a quote. A mail is answered as a reply to it.

### The log of decisions

Each decision is stored in `speech_gate_decisions` with what decided, the model, how long it took, its reason, the emoji, and a pointer to the message, without the text. `agent_declined` is a row for an answer the bot decided against, and `probable_miss` one for a member who had to call it back within two minutes. Rows are kept for `decision_retention_days`, 30 by default.

## Guest replies

| `!room guests` | In web chat | A guest's message |
|---|---|---|
| `direct` | Answer in the room | Answered there. The start value on Talk and web |
| `held` | Propose the answer to the host first | The host gets the guest's words, up to 500 characters, and the exact answer. It is posted after approval, and not at all if it cannot be proposed. The start value in WhatsApp groups |
| `off` | Record only, never answer | Recorded, not answered |

Email threads do not use it. A group's room in web chat has no guests.

A guest cannot run commands, answer a confirmation, or stop, steer or retry a task.

## What a task can reach

| Whose turn | Runs as | Files, accounts and skills | Personal memory in the prompt |
|---|---|---|---|
| A member's message | That member | All that member has, guest present or not | No |
| A guest's message | The host | None of the host's, but their [My notes](#my-notes) unless guest replies are `direct`. Only the skills that read nothing personal, and the room's `CHANNEL.md`. No web tools | No |
| A member's own scheduled job or briefing for a room they are in | That member | What that member has, but no skill that reaches outside without an approval, and only the network addresses approved for the job. A briefing has nothing that can be approved | No |
| A task nobody in the room asked for: a subtask, a command line task, somebody else's scheduled job | The task's user | None | No |
| The host's own mail on a thread | The host | All the host has | Yes |
| A correspondent's mail | The host | [A short list](messaging/email.md#what-somebody-elses-mail-can-reach) | `USER.md`, unless the host leaves it out |

Personal memory is `USER.md`, dated and recalled memories, stored facts and playbooks. A member can still ask for it, and what the bot then answers is in the room. In a room that belongs to a [group](groups.md#group-rooms) or is run by one, it is left out even while one person is there.

A shared room's turn also gets:

| What | Whose |
|---|---|
| The recent transcript, other people's messages marked as theirs. It includes what was said [before somebody joined](#joining-and-leaving) | The room's |
| `CHANNEL.md`, marked as notes and not instructions, also after the room is private again | The room's |
| Model, effort and brain | The room's |
| Persona and house rules | The install's |
| Changes to skills, in `config/skills/` | The member's, on their turns |
| [My notes](#my-notes) | The member's, on their turns. The host's on a guest's turn, unless guest replies are `direct` |
| A [group's](groups.md#where-a-group-is-used) notebook and folder | Only when every reader is in the group |

Where there is no sandbox (`istota serve` on macOS), the limits hold for the prompt, the skills and the environment. **A task's own tools can still read and change the files on the disk, on a guest's turn too.** The host's `CRON.md` is one of them, and its jobs run as the host. `istota doctor` warns of it. See [The task sandbox](sandbox.md#tasks-with-less).

## Joining and leaving

| Event | What the person sees | What the bot does |
|---|---|---|
| Added to a web room | Every message in the transcript. Whoever adds them has to confirm it | Goes on using all of the room's history |
| Joins a Talk or WhatsApp group | What the app shows. A member can open the room's whole transcript in web chat | The same |
| Copied on an email thread | The mail they get | The same |
| Leaves, or is removed | The room is gone from their list, and old links to it do not open. Their copies in Talk, WhatsApp or mail are theirs | Keeps their messages in the transcript. Stops using their notes and reach there |
| The host leaves a Talk room, or a web room's host is removed from the install | | Records, and answers nobody until `!room host`. If a group runs the room and an owner is there, goes on with the owner as host |
| The host leaves a WhatsApp group | The room is gone from every list. The transcript is kept | Leaves the group and archives the room. If a group runs the room and an owner is there, stays with the owner as host, and the room is gone only from the old host's list |
| A user is [removed from the install](user-removal.md) | Nothing | Takes them out of every room. No room or message is deleted |

A join hides nothing from the bot: its answers, its search of the room and the small model use what was said before, in every kind of room. What was said in the room can come up in front of whoever joins, so use a private room for the rest.

Of the time when one person alone read the room, the bot uses the messages the transcript shows and nothing else: not what it did for an answer, not the result of a job that posted nothing. `!more`, `!retry` and `!resume` do not take such a task in the room, and the memory search and the notes it writes each night leave out what the transcript does not hold. That stays so when the person has left and somebody else is alone in the room. `CHANNEL.md` is read by everyone, with what was written in it before.

The same holds for people. Of the answers from that time a later member sees the text, and not the steps, the text between them, the model or the duration, in web chat, its search and `!export`. An admin in the room is a later member too, though the admin pages and `!more` in a private chat still show an admin any task, except for the questions it asked its owner. The person who was alone in the room keeps seeing all of it. If they run such a task again with Retry or Continue, the steps of the new answer are theirs alone too. Where the install did not record who read an answer, as for a job or in an old room, it goes by who was in the room when the task was made, and hides the steps when only one person is known to have been.

A scheduled job or a briefing whose room is shared is held to the transcript too, whenever it runs. The bot uses its answer if the room was given it, without the job's instructions and without what it did. An answer that went to mail, to a phone or to another room, or that a quiet job kept back, is used nowhere in that room, and `!more` and `!retry` do not take the job there. The members of the room see an answer posted there with its steps, as they do for the answer to a question. The owner of a job can look at it with `!more` in a private chat.

In web chat a member is not removed while a task of theirs runs in the room or waits for an answer. Whoever leaves a Talk conversation or a WhatsApp group loses the room in web chat when Istota next reads the list of participants. In a WhatsApp group, so does anybody with an account whom that list does not show, and Istota tells them. While the list has an entry with no phone number, nobody is dropped, since it could be anyone. Nobody leaves an email thread by not being copied.

## Who can change what

| What | Who |
|---|---|
| Name, model, effort, opening it in Talk, guest replies, reply mode, disposition, group link | The host. The other members can look |
| Provider and brain | The host, if they are an admin |
| Members of a web room | The creator. Anyone else can only take themselves out |
| Members of a Talk or WhatsApp group | The people who manage it there. Web chat adds nobody to either |
| `CHANNEL.md`, which web chat calls Room notes | Every member |
| Colour, notifications, [archiving the room](web-chat.md#archived-rooms) | Each for themselves. Whoever archives a room is still a member and still listed |
| Deleting a message in web chat | Its author |
| Deleting a web room | The creator. It deletes the transcript, `CHANNEL.md`, everyone's My notes and the room's part of the search index, not backups. It is refused while a member's task runs there or waits for an answer. A Talk room cannot be deleted in web chat, and neither can a WhatsApp group's that a group runs |
| Stopping, steering, retrying or answering a task | Whoever it belongs to. For admins see [Commands](commands.md#shared-rooms) |

In a [group's room](groups.md#group-rooms) in web chat the owners of the group take the host's place in this list, and nobody changes the members or deletes the room. In a room [run by a group](groups.md#rooms-on-talk-and-whatsapp) on Talk or WhatsApp, the owners who are in it do, whether or not one of them is the host. While none is there, it is the host.

## Private replies

What the bot has for one member alone goes to that member's own private chat with it: a private answer, a note, a question to approve, a guest's held answer. It uses the first of these there is, and does not make a room:

1. The private chat on the same app: your own WhatsApp chat for a WhatsApp group, your Talk conversation for a Talk room, your default room for a web room. An email thread has none.
2. A private chat in web chat, then Talk, then WhatsApp.
3. The bell in the web UI.

It is never sent by SMS or mail. A private answer and a [secret link](credentials.md#secret-links) do not go to the bell. Without a private chat they are refused.

Once a question is approved, the answer in the room shows "Approval asked for in private." among its steps, and nothing of what the bot wrote before it. The question itself stays in the private chat and the bell. No other member gets it in web chat or `!export`, and `!more` in the room leaves it out for everyone.

| In the private chat | |
|---|---|
| Label | "re:" and the room's name. "a room you left" in web chat afterwards |
| Linked message | A reply to such a message, or a quote of it, shows the bot the room's latest 40 messages, up to 12,000 characters, while you are a member. Its answer stays private. The link holds for that message only |
| Post into the room | Up to 2,000 characters, and from WhatsApp or SMS what fits in one message. The exact text is shown for approval, unless it is your own words and the first thing the task does. By SMS it is always shown |
| Refused posts | To an email thread, a room that is switched off, or one you are not in |
| Approval | A plain yes, while one question is open. `!confirm <id>` with several. A yes in the shared room answers nothing |

When something went to the bell, the room is told: "I've sent a private note to the person who asked. If you don't have a private chat with me yet, message me directly."

## My notes

One file for each member and room, `{bot_dir}/config/rooms/<room token>.md` in the member's own files.

| | |
|---|---|
| Read by the bot | On that member's own messages in the room. On a guest's, when the member is the host and guest replies are not `direct`. It is told not to quote them |
| Read and changed by you | My notes in the room's menu, or in your private chat. `!room notes` lists and shows them, not in a shared room |
| After you leave | Kept, and still listed |
| After the room is deleted | Deleted, for every member |

## Deliveries

A shared room is never the destination of a user's personal deliveries: alerts, briefings, the log, or notifications. The web app refuses to save one, and one that was set elsewhere is dropped. A room that belongs to a group or is run by one is none either, with one person in it. A room that becomes shared stops being anyone's default room. In Talk that is within seconds of somebody being added, and [within minutes](messaging/talk.md) for a guest who comes through a link. While Istota knows that the people changed but cannot reach Talk to read who they are, the room counts as shared. A room that a user has left gets none of their deliveries either. The answer to a message goes to the room it was asked in, and a job or briefing that a member set to run in a room they are in answers there. See [Delivery routing](delivery-routing.md).

What is said in a shared room is not copied into anyone's personal memory by itself. It can go into the room's `CHANNEL.md`, which every member reads.

Location sharing has [rules of its own](modules/location.md#sharing-with-a-room).

## While the bot is off

`!<bot name> off` can be sent by any human in a shared room, guests too. The name is in small letters without spaces, though one with spaces may be typed as it is. A full stop or exclamation mark may follow, and nothing else. By email it is the first line. In a room that one human reads it does nothing.

| | |
|---|---|
| New messages | Not recorded, not answered |
| Earlier ones | Kept |
| Tasks | Those that wait to start are cancelled. A running one goes on to its end, with all it does elsewhere, and only its answer is dropped. One that waits for an approval stays and runs if it is approved, but cannot post into the room |
| Reading on request | Refused: the bot does not read or search the Talk conversation, whoever asks and from whichever chat. What it recorded before can still be found |
| Commands | Ignored, but for `!<bot name> on` |
| Posts into the room | Refused, also those that were approved |
| Location sharing | Ended, and not started again afterwards |
| Web chat | Shows who switched it off. Sending is refused |
| Confirmation | Posted in the room. None on an email thread |

The bot is back when a member has sent `!<bot name> on`, and everyone who switched it off has done so too or has left. On an email thread the member does it in web chat, a guest's mail counts only if it passes DMARC, and nobody counts as having left. After the bot was removed from a WhatsApp group and added again, one member's `on` is enough, whoever removed it, unless somebody who is still there had also sent `off`. When the bot left by itself, because the host did, that does not switch it off.

On an email thread the bot does not read the thread's mail in its own mailbox on request, earlier mail included, and briefings leave it out. `email list` and `email search` name the threads they left out. The bot can still mark or delete such a mail. A mail account you connected yourself is not covered, since the mail there is your own.

The switch of an email thread or a WhatsApp group outlives its room.

On an email thread, after the host deletes the room, new mail on the thread is not recorded or answered, and its mail is still not read on request. What is kept is the Message-ID the thread began with, whose thread it is, when it was switched off, the address of each guest who switched it off, and a fingerprint of the address of everyone else on it. The list of mail already handled keeps the thread's other Message-IDs for as long as the bot is off there, without sender or subject once its [retention](configuration/scheduler.md) has passed. The host switches the thread on with [`!room deleted`](commands.md#shared-rooms) in a private chat, which counts as a member's `on`, and everyone who switched it off still has to agree.

In a WhatsApp group, after the room is deleted, nothing is recorded or answered except `!<bot> off` and `!<bot> on`. The `on` of any user of the install in the group counts as a member's, as does the host's `!room deleted`. Everyone who switched it off still has to agree, or to have left the group, and somebody who comes back counts again. If WhatsApp shows anybody in the group without a number, the bot cannot tell that a user of the install has left, and that user still has to agree. The same holds if the bot was removed from the group and is added again. What is kept is the group's WhatsApp ID (that of an old group contains the number of whoever made it), whose room it was, when it was switched off, and a fingerprint of the number of each person who switched it off. If the host leaves the group, another user in it becomes the host of the switch.

All of this is dropped when the bot is on again and the thread or group has its new room, or when the host's account is removed.

On the other surfaces nothing has to be kept: a Talk room is never deleted in web chat, and a private chat or a web room has nobody outside it who could write next.

The bot's own notices about being switched off and on are in the transcript.

## The announcement

The first time a guest is present in a Talk, web or WhatsApp room with a host, the bot introduces itself, once. It says who it is, what happens to a guest's messages, and how to switch it off. A later change of the text or of the guest setting is not announced.

The operator can replace the first part with `config/room-announcement.md`. It may contain `{BOT_NAME}`, `{BOT_DIR}` and `{HOST}`, the host's display name. It becomes one line and is cut after 800 characters. The other two parts always follow.

An email thread has no announcement. With `[email] thread_disclosure_footer`, off by default, every plain-text mail the bot sends into a thread ends with a line that names the bot, the host and the way to switch it off.

## Used by

- [How to share a room](../how-to/chat/share-a-room.md)
- [How to set when Istota answers](../how-to/chat/set-when-istota-answers.md)
- [How to reply privately from a shared room](../how-to/chat/reply-privately-from-a-shared-room.md)
- [How to switch Istota off in a room](../how-to/chat/switch-istota-off-in-a-room.md)
- [About shared rooms](../explanation/shared-rooms.md)
