# Build your first morning briefing

We will build a briefing that arrives every morning at seven. It has two blocks: the earthquakes of the day, from a public feed, and our plans for the week, from a file. We have the first edition made today, so that we can read it at once.

You need a finished install with a working model, and your sign-in. No mail or calendar account is needed. Allow about half an hour, some of it waiting.

## Follow a feed

A feed is a list of new posts that a website publishes for programs to read. We take the one in which the US Geological Survey lists the earthquakes of the past day, all over the world.

1. Choose **Feeds** in the menu bar, then the cog titled **Feed settings**.
2. On the card **Subscriptions**, choose **+ Add subscription**.
3. For **URL**, write `https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.atom`. Leave the other fields as they are.
4. Choose **Add**. The address is now in the list. It is not stored yet.
5. Choose **Save changes** at the top of the page. A message says that the list was saved, with "1 added" in it.

Istota fetches a new feed within about five minutes. Load the page again after that. The feed now has a name of its own, "USGS Magnitude 2.5+ Earthquakes, Past Day", and the column **Last fetch** has a date and time.

Go back to **Feeds**, and choose **USGS Magnitude 2.5+ Earthquakes, Past Day** in the list at the side. Each post is one earthquake. Our first block has something to read.

## Make a file for the second block

We let Istota write the file. Choose **Chat** in the menu bar and send this:

> Make a file called this-week.md directly in my own folder, beside inbox and memories. Put these three lines in it:
> Monday: water the tomatoes.
> Wednesday: return the library books.
> Friday: bake bread for the picnic.

When it says that the file is there, we look for ourselves. Choose **Files** in the menu bar, then **My files** in the list at the side. The file **this-week.md** is in the folder. Open it, and you see the three lines.

## Create the briefing

1. Choose **Briefings** in the menu bar, then the plus titled **New briefing**.
2. Leave **Just me** chosen under "Who is it for?".
3. For **Title**, write `Good morning`.
4. Leave **Schedule** at `0 7 * * *`. It means every day at 7:00 in your time zone.
5. Leave **Delivery** at **Web**. The briefing then arrives in your chat.
6. Choose **Create briefing**.

The page of the new briefing opens. Beside **Schedule and delivery** it says **Off**, so nothing runs yet. Under **Content** it says "No blocks yet."

## Add the feed block

1. Under **Content**, choose **Add block**, then **News from feeds**. A form with the title **New block** opens.
2. For **Title**, write `Earthquakes today`.
3. For **Feed or category**, choose **Feed: USGS Magnitude 2.5+ Earthquakes, Past Day**.
4. Choose **Save block**.

"Earthquakes today" is now the first block in the list.

## Add the notes block

1. Choose **Add block** again, then **Notes**. It is in the group **More**.
2. For **Title**, write `This week`.
3. For **File path**, write `this-week.md`. After a moment, the line under the field begins with "Resolves to". Istota has found the file.
4. Choose **Save block**.

The list has two blocks, "Earthquakes today" and "This week". Blocks are saved as you make them.

## Have the first edition made today

A briefing runs at its time, so we give it one that is close.

1. Look at the clock and add five minutes. At 14:05 that is 14:10.
2. Under **Schedule and delivery**, choose **Edit**, and write that time in **Schedule**, the minute first and then the hour. For 14:10 it is `10 14 * * *`.
3. Choose **Save**. After **Runs** it now says "Every day at 14:10".
4. Choose **Turn on**. The mark beside the title changes to **On**.

Now wait until the time has passed. The writing itself takes another minute or two.

## Read it

Choose **Briefings** in the menu bar. If the page still says "No briefings yet", wait a minute and load it again.

The edition is there, with the title "Good morning" and today's date. Check two things:

- **Earthquakes today** names places and magnitudes from the feed.
- **This week** has the tomatoes, the library books and the bread.

The words are the model's own and differ each day. The same edition is also in **Chat**, in the room **general**.

## Set the time for every morning

1. Choose the cog titled **Briefing settings**, and open **Good morning** if it is not open.
2. Under **Schedule and delivery**, choose **Edit**, and write `0 7 * * *` in **Schedule**.
3. Choose **Save**.

The next edition arrives when it is seven o'clock again.

## What you have now

You have a briefing that gathers from two places and arrives by itself every morning. Any block you add later works the same way: choose where it reads from, and save.

To undo what we did:

- **The briefing:** in Briefing settings, open the menu **Briefing actions** at the top of the briefing and choose **Delete**. The edition stays in the archive until you delete it there.
- **The feed:** in Feed settings, choose Delete in the menu of its row, then **Save changes**. Its posts go too.
- **The file:** delete `this-week.md` under Files, My files.

From here:

- [How to build a briefing](../how-to/automate/build-a-briefing.md), with calendar, mail and websites
- [How to follow feeds](../how-to/records/follow-feeds.md)
- [Track a month of spending](track-spending.md)
- [Have Istota write a script that collects data](script-that-collects.md), the first of three longer lessons that end in a start page for your day
