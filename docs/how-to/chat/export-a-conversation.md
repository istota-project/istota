---
sidebar_label: Export a conversation
---

# How to export a conversation

This guide shows you how to save a room's conversation as a file, on Talk, web chat or WhatsApp. By SMS the command is refused.

1. Send this in the room:

   ```
   !export
   ```

   It makes a Markdown file. For plain text, send `!export text`.

2. Read the answer. It names the file, which is in your own files under `exports/conversations/` in the bot's folder. Open it from Files in the web UI, or in Nextcloud when your workspace is there.

The file has the last 10,000 questions with their answers. Times are in your time zone.

To bring it up to date later, send the same command again. It adds what is new to the same file and answers "No new messages since last export." when there is nothing. For a new file from the start, delete or rename the old one first.

**In a room with several people, the file also holds what the others wrote.** Everyone who can open your files can read it.

If the answer is that no workspace is configured, the install has no place for files. If it is that the file or its folder could not be written, look at the folder: a link in place of the folder or the file is refused.

## Related

- [Commands](../../reference/commands.md)
- [The workspace](../../reference/files/workspace.md)
