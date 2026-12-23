# Your first conversation with Istota

We will talk to Istota in the web app, give it something to remember, and have it remind us of something five minutes later. Along the way we open what it wrote down, in the app itself.

You need a finished install with a working model, and your sign-in. Allow about fifteen minutes. The menu bar at the top of a wide browser window has everything we use. In a narrow window it is behind the menu button.

## Say hello

1. Sign in to the web app. You see the page **Dashboard**.
2. Choose **Chat** in the menu bar. A room called **general** opens. It is empty and says "Ask anything in #general."
3. Write this in the box at the bottom and press Enter:

   > Hello! What are you called, and what day is it?

Your message appears, and after a moment the answer under it. It gives a name and today's date. The first answer can take a minute.

## Give it something to remember

Now we tell Istota how we like our answers. Send this:

> Remember this in my USER.md: whenever you give me a list, number the items.

The answer says that it noted this down. Let us look at where.

1. Choose **Files** in the menu bar.
2. In the list at the side, choose **Configuration**. It is under the name of your bot. The page says "Istota reads these as instructions.", with your bot's name if you gave it another.
3. Choose **USER.md**. An editor opens with the text of the file.

One line in it is about numbering lists. That line is the memory. It is an ordinary file, and Istota reads it before it answers you.

Choose **Close**.

## See the memory at work

A new room starts with no earlier messages, so whatever Istota knows there comes from what it wrote down.

1. Choose **Chat** in the menu bar, then **New room** above the list of rooms.
2. Type `Kitchen` and press Enter. An empty room opens.
3. Send this:

   > List what I need to bake a simple loaf of bread.

The answer is a list, and its items are numbered. We never asked for that in this room.

## Ask for a reminder

A reminder goes by your own time zone, so we look at that first.

1. Choose your name at the right end of the menu bar. The settings open.
2. Look at **Timezone (IANA)**. If it is not where you are, choose your own and then **Save changes** at the top of the page.
3. Go back to **Chat**, open the room **Kitchen** and send this:

   > Remind me five minutes from now to stretch my legs.

The answer names a time about five minutes ahead. Compare it with your clock.

## Look at the reminder while it waits

1. Choose your name at the right end of the menu bar. The settings open.
2. Choose **Scheduled jobs** in the list at the side.

There is one job, with a name that begins with `reminder-` and the badge **One time**. If the list is still empty, wait a minute and load the page again. Istota reads new jobs about once a minute.

A reminder is a small job that runs once. Jobs that repeat, once you have some, are in the same list.

## Receive it

1. Go back to **Chat** and open the room **Kitchen**.
2. Wait for the time that the answer named. It can come a minute or two late.

A new message about stretching your legs appears, and you did not write anything to get it.

Now open **Scheduled jobs** once more. The page says "You have no scheduled jobs yet." The reminder has done its work and removed itself.

## What you have now

You have a room, a lasting instruction in a file that you can read and change, and you have seen a job from start to end.

To undo what we did:

- **The instruction:** open Files, Configuration, USER.md, delete the line about lists, and choose **Save**.
- **The room Kitchen:** open its menu in the list of rooms, choose **Settings**, then **Delete room**. It asks for the room's name. Its messages go with it.
- **The reminder:** nothing is left to remove.

From here:

- [Build your first morning briefing](first-briefing.md)
- [Have Istota write a script that collects data](script-that-collects.md), the first of three longer lessons
- [How to correct what Istota remembers](../how-to/records/correct-what-istota-remembers.md)
- [How to set a reminder](../how-to/automate/set-a-reminder.md)
