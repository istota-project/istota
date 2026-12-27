---
sidebar_label: Build a briefing
---

# How to build a briefing

This guide shows you how to have the bot put together a personal summary at a set time, such as the headlines, your calendar and your open tasks each morning. It is for everyone with an account. For one that several people get, see [how to share a briefing with a group](share-a-briefing-with-a-group.md).

A briefing is a list of blocks. Each block is a section with a title and the sources it is made from. If you would rather give the bot free instructions and let it look for itself, [schedule a job](schedule-a-job.md).

## Make it

On a phone, open the list of settings with Settings at the top left.

1. Open Briefings and choose the cog, Briefing settings.
2. Choose New briefing, and leave "Who is it for?" on "Just me".
3. Give it a title.
4. Under Schedule, write when it runs, as a cron expression in your own time zone: `0 7 * * *` is every day at 7:00, and `30 6 * * 1-5` is Monday to Friday at 6:30. The hint beside the field says the time in words.
5. Under Delivery, choose where it goes. It starts at Web, which is your default room in web chat. Email, ntfy and the others are listed once they are [set up for you](../../reference/delivery-routing.md#destinations). For Talk, choose the room as well, one of your own. A briefing cannot be sent to a room that you share with others. If you leave its room later, it no longer runs, and its page says so.
6. Choose Create briefing. The page of the new briefing opens.

It is off until you turn it on.

## Fill it with blocks

1. Under Content, choose Add block.
2. Choose a preset, such as News from websites, Calendar or Tasks. A preset that cannot be used yet says what is missing.
3. Give the block a title and look at its sources. [Briefings](../../reference/briefings.md#sources) says what each kind reads.
   - **News from websites** has a list of front pages, or any address.
   - **Tasks, Notes and Reminder** read a file in your folder, and you name it. If there is none yet, the block stays out until there is.
   - **My email** reads one of your mailboxes.
4. To say how it should be written, use Instructions: "The three most important stories, one sentence each."
5. Choose Save block.

A saved block counts from the next edition on, without another save. The menu on each block moves it up or down, copies or deletes it.

A block whose sources all have nothing is left out. A briefing with no blocks, or with nothing in any of them, sends nothing.

## Turn it on

Under "Schedule and delivery", choose "Turn on". The mark beside the title changes from Off to On.

## Check that it works

There is no button to run a personal briefing at once. Under "Schedule and delivery", choose Edit, set the schedule to a few minutes from now, save, and wait for it. Then:

1. Look where it should arrive.
2. Open Briefings. The edition is there too, whatever the delivery is.
3. Read each block against its source. If one is missing, its source was empty or could not be read. A warning sign on a block means that part of it is missing. Point at it or tap it to see which sources and why.
4. Set the schedule back to the time you want, and save.

From then on, Preview under Content shows the latest edition with your new order, titles and widths. It does not write anything new.

## Change, stop or delete it

- **The time, the title or where it goes:** choose Edit under "Schedule and delivery".
- **For a while:** choose "Turn off" there. Nothing is lost.
- **For good:** open Briefing actions, the menu at the top of the briefing, and choose Delete. The schedule and the blocks are gone. Past editions stay in your archive. The bot removes the schedule only, and the briefing stays in the list until you delete it here.
- **Paused by an administrator:** only an admin can start it again. You can still change it.
- **As plain text:** mail comes as HTML. Turn off "Send as HTML" under Delivery in the same settings, and save.

You can also ask the bot in a chat: "Add the weather page to my morning briefing", or "Move my briefing to 6:30".

## Related

- [Briefings](../../reference/briefings.md)
- [How to share a briefing with a group](share-a-briefing-with-a-group.md)
- [How to schedule a job](schedule-a-job.md)
