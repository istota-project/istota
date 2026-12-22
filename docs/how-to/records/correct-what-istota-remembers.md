---
sidebar_label: Correct what Istota remembers
---

# How to correct what Istota remembers

This guide shows you how to see what Istota keeps about you, how to change it, and how to make it forget something.

**One "forget that" does not reach everything.** What the bot knows may be in several places: `USER.md`, a fact, a dated memory, a room's notes, and the conversation itself. Go through the steps that apply. The last ones keep it from coming back.

Do this in a private room. A shared room does not show your memory with these commands, and what the bot says there is read by everyone.

## See what is there

1. Send `!memory user`. It shows `USER.md`, which tells the bot how to act for you.
2. Send `!memory facts`. With more than 20 facts it lists only names. Send `!memory facts` with a name from the list, such as `!memory facts alice`.
3. **Facts that ended or were replaced are in neither list, and the bot can still find them.** Ask: "Show me the history of the facts about …, ended ones included."
4. Open Search in the web app and enter a word you want to be rid of. Look under Memory, Facts and Chats. This finds it in dated memories, notes and messages.

You can also ask: "What do you remember about …, and where is it stored?"

## Change USER.md

1. In Files, choose Configuration under the bot's name, and Edit beside `USER.md`. On a phone, tap the title Files first to open the sidebar.
2. Change or delete the text and press Save.

Or tell the bot: "In my USER.md, delete the line about …"

It counts from the next message on. To keep a section as you wrote it, end its heading with [`<!-- pinned -->`](../../reference/memory.md#usermd).

## Correct or delete a fact

Facts have no page. Tell the bot what to do, and whether to end or to delete it:

- "I no longer work at Acme. End that fact." The bot stops using it and keeps it as history.
- "Delete the fact that I like olives, do not only end it, and delete older versions of it too." They are removed. For a year, a record of the change still has it.

The change is made after the bot has answered. Check it with `!memory facts` and the name, and ask for the history once more.

## Correct a dated memory

Istota writes one file for each day in My files, in the folder `memories`. **Do not just delete the file:** its text would still be found by search.

1. Open the file's menu, choose Edit, and change the text. To remove everything, empty the file.
2. Press Save.
3. Ask the bot: "Run `istota-skill memory_search index file` on `memories/2026-12-01.md` in my files", with your file's name. This replaces the old text in the search index.
4. If you emptied the file, you can delete it now.

If you have already deleted it, upload a text file with the same name to the same folder, with some other word in it. Do step 3, and delete it again.

## Correct what is kept for others too

| What | Where | Who else sees the change |
|---|---|---|
| The notes of a private room | Memory, in the room's menu | Nobody |
| The notes of a shared room | Room notes, in the room's menu | Everyone in the room |
| Your notes about a shared room | My notes, in the room's menu | Nobody |
| A group's notebook | The group's page, under Groups | Every member |

Every room also has dated memories of its own. They are used only when the bot searches in that room. Files shows them under Rooms but cannot change them. To correct one, ask the bot in that room:

1. "Correct the file of 1 December in this room's `memories` folder." To remove everything, have it replace the text with one harmless word. **Do not have it emptied or deleted yet**, or the old text stays in search.
2. "Run `istota-skill memory_search reindex`." This replaces the old text in the search index.
3. If you want the file gone, have it deleted now.

If your operator turned playbooks on, they are in the folder `playbooks` in the bot's folder in My files. Edit or delete them there. Add `pinned: true` at the top, between the `---` lines, to keep your version. The bot follows within a day.

## Keep it from coming back

At night, Istota reads the day's conversations and writes down what looks lasting. That includes the message in which you asked it to forget.

1. In web chat, find the messages that say it, and choose Delete under each. That also works in your Talk, WhatsApp, SMS and email rooms. In a shared room you can delete only what you wrote, and the answers to it. It takes them out of the search index as well.
2. Delete the messages of today's clean-up too, right away. Your own conversations are read at 2:00 in your time zone, and rooms at 3:00 UTC, which can be your afternoon or evening.

**If you also want to delete the room, delete the messages first.** Deleting an ordinary room leaves its conversations in the search index, and then there is no message left to delete.

A copy in WhatsApp, in an SMS or in your mailbox is not deleted by this. You cannot get a deleted message back.

A message the bot has already read at night is not read again. But as long as the message is there, the bot can find it when it looks for an earlier conversation.

For something you will want to be forgotten, start with an [incognito room](../chat/start-an-incognito-room.md). It is left out of the search index and of the nightly pass. The room's own notes can still hold something, if you ask for it, and they go with the room. The bot is told not to write anything into your memory from there.

## Check that it worked

Repeat the first section with the same word, the history of facts included. `USER.md` and room notes can still show up in search for a day. Look once more the next morning: if the nightly pass wrote it again, it is in a new dated memory or a new fact.

What is then left: the tasks and their logs for about a week, transcripts of whole requests for two weeks on installs that use the native brain, the record of changes, and backups. If you added instructions to a skill, look there too, under Skill instructions in Files. Whoever runs the server can read these. [What is left after something is deleted](../../reference/memory.md#after-something-is-deleted) has the list.

## Related

- [Memory](../../reference/memory.md)
- [About memory](../../explanation/memory.md)
- [What deleting a message or a room removes](../../reference/web-chat.md#what-deleting-removes)
