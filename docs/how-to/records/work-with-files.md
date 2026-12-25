---
sidebar_label: Work with files
---

# How to work with files

This guide shows you how to look at your files in the web app, add and edit them, write a quick note, and give a file to Istota for a task.

Open Files in the bar at the top. In a narrow window, and on a phone, it is under the menu button at the top right. On a phone, tap the title Files to open the sidebar with the places.

## Find a file

- **My files** is your own folder. It is the first entry under the bot's name in the sidebar.
- **Recent**, right below it, lists the files that you or Istota changed last. A change to a note's properties alone does not count. A file that you delete on the Files page leaves the list at once; a change made anywhere else takes a minute or two to show.
- **Rooms** and **Groups** list the folders of your rooms and groups.
- **Linked folders** were added by the operator, and **Connections** has your own Nextcloud and Google Drive.

Choose a folder to open it. The path above the list takes you back. Search in the app finds text in your notes and records, but no file names. Use "Filter files…" for the folder you are in.

A robot beside a place means that your tasks can reach it. "How Istota reaches your files", above the list, says what a task may do there, in your private rooms and in shared ones.

## Add files

1. Open the folder, in My files or in a group's folder.
2. Press Upload, or drop the files on the list. A file may have up to 100 MB, unless the operator chose otherwise.

An upload never replaces a file: when the name exists, the new one gets a number. New folder makes a folder.

**What you put in a group's folder, every member can read, change and delete.** The folder of All users can be changed by admins only.

You cannot add files to a room's folder, a linked folder, Nextcloud or Drive here.

## Edit a text file

1. In My files or a group's folder, open the menu in the file's row and choose Edit. Edit is missing for files over 1 MB and those that are not text.
2. Change the text and press Save.

If the file changed in the meantime, saving is refused and your text stays in the editor. Copy it, open the file again and put your change in. Istota does not keep earlier versions.

## Edit what Istota reads

Under the bot's name in the sidebar:

- **Configuration** has `USER.md`, `CRON.md`, `TASKS.md` and `HEARTBEAT.md`.
- **Skill instructions** has a file for each skill, for [what you want it to do differently](../extend/adjust-a-skill.md).

Choose Edit. `CRON.md` and `HEARTBEAT.md` are checked when you save. If something is wrong in them, nothing is written and the errors are listed below the text. A change to `CRON.md` takes effect at the next check of that file, within about a minute.

**Scripts** and **Prompt files** show the scripts of your jobs and which job uses each. A warning there means that a job names a file that does not exist.

## Write a quick note

1. Once, choose a folder in Settings > Preferences, under Quick notes.
2. Open New note: hold the app's icon on the iPhone, or on a computer or Android open `/istota/notes/new/`. If you installed the web app on your home screen, New note is in its icon's menu.
3. Write. The first line becomes the file's name. The note is saved while you type. Press Done at the end.

Until the server has it, the text is kept in the browser, so you can lose the connection or be signed out and go on later. If the page says that the note was changed or moved elsewhere, press "Save as a new note".

## Give a file to a task

- A task in your private chat reads everything in My files. Name the file and the folder.
- **Pin** a file or folder in its menu, and the bot is told of it with each message in a private room. It reads it only when it needs to. Remove the pin under Pinned in the sidebar. You can pin 50.
- A file in your own Nextcloud is out of reach for tasks. Download it and upload a copy to My files.
- Google Drive is read through its connection, if you gave access to Drive.

## Delete files

**Deleting is permanent.** The page has no trash, and [the backups](../../reference/backups.md) do not hold the files of the workspace.

1. Choose Delete in the file's menu, or tick several and press "Delete selected".
2. Read the names, and confirm.

A folder has to be empty first. In a group's folder the file is gone for everyone.

## Check that it worked

The file is in the list, with its size and the time of the change. If you added it from outside the browser, press "Refresh files".

## Related

- [The workspace](../../reference/files/workspace.md)
- [How to set up a group](../chat/set-up-a-group.md)
- [How to use web chat](../chat/use-web-chat.md)
