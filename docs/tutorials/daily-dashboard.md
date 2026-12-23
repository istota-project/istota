# Build a start page for your day

We will build one page that is ready every morning at seven. It has your appointments, your spending this month, the state of a project, your tasks, the weather, the markets, the news and the earthquakes of the night. Then we answer it: one line on the page becomes a task, and the task is on the next page.

This lesson uses what the two before it made: the file `weather-today.md` and its job from [Have Istota write a script that collects data](script-that-collects.md), and the files of the assignment "Short classics" from [Give Istota a project of its own](first-assignment.md). Do those first, and do not undo them yet. You also need the browser, which is part of a new install unless it was switched off in the setup. Allow about an hour, some of it waiting.

## Put something in each place

A new install has no appointments, no tasks and no spending from this month. We make some up. Choose **Chat**, and send these three messages one after the other. Wait for each answer.

> Put an event in your own calendar for me: tomorrow at 10:00, coffee with Marlow, one hour.

> Add three expenses to my main ledger, dated today, paid from Assets:Checking: 12.50 to Brasswick Bakery in Expenses:Food:Groceries, 30.00 to Lanternfish Books in Expenses:Shopping, and 7.50 to Thimble Cafe in Expenses:Food:Restaurants.

> Make a file called tasks.md directly in my own folder, with these five lines, exactly as they are:
>
> 1. `### NOW`
> 2. `- [ ] Return the library books`
> 3. `- [ ] Water the tomatoes`
> 4. `### LATER`
> 5. `- [ ] Sort the summer photos`
>
> The numbers are not part of the file.

If your install sends mail, an invitation to the coffee comes to your address. You can leave it there.

Look at two of the results. Under **Files**, **My files**, the file **tasks.md** has the three tasks. Under **Money**, **Transactions**, the three expenses are in the list with today's date.

## Follow the earthquakes

If you have built the [first morning briefing](first-briefing.md#follow-a-feed) and kept its feed, it is already there. If not, do the part "Follow a feed" of that lesson now.

Under **Feeds**, the list at the side has "USGS Magnitude 2.5+ Earthquakes, Past Day", and there are posts in it.

## Write a prompt job that gathers the rest

A briefing takes its material from files, feeds and websites. Our appointments, the money and the assignment are none of these. So we let a job look at all three a few minutes earlier and write one file. The briefing reads the file.

1. Open **Settings**, **Scheduled jobs**, and choose **New job**.
2. For **Name**, write `where-things-stand`.
3. For **Schedule**, write `50 6 * * *`. This is ten minutes before the page.
4. Leave **Kind** at **Prompt**. For **Prompt**, copy this:

   > Write the file where-things-stand.md directly in my own folder. Replace the old one. Change nothing else, and send nothing to anyone.
   >
   > The first line is "# Where things stand, " and today's date, like 2026-01-31. Then come three sections with at most four short lines each.
   >
   > "## Appointments": my events of today and tomorrow, each with its day and time. Read them with `istota-skill calendar list --calendar istota`, once for today and once for tomorrow, with my time zone.
   >
   > "## Spending": what I spent from the first of this month until today. Read it with `istota-skill money query`, from the accounts under Expenses in my main ledger. Give the total, then the two largest categories.
   >
   > "## Short classics": the state of my assignment, from `istota-skill assignment show short-classics`. Then read recommendation.md in its folder, assignments/short-classics in your folder, and give the title and author of the book to read first.
   >
   > If a section has nothing to show or cannot be read, write that in one line. Do not guess. When the file is there, answer with one line that says so.

5. Leave **Delivery** at **Web** and **Access** at **Limited**, and choose **Create job**.
6. Open the job. When "Waiting for the next sync" is gone, choose **Run now**.

This job asks the model, so it takes a minute or two and costs a little each day. Load the job's page again until **Last success** has a time. Then open **where-things-stand.md** under **Files**, **My files**, and check it:

- The first line has today's date.
- **Appointments** has the coffee with Marlow, tomorrow at 10:00.
- **Spending** has a total of 50.00, if you had no other expenses this month.
- **Short classics** says that it is completed, and names the book from the recommendation.

The job needed no approval. It read only what is yours and inside Istota.

## Create the page

1. Choose **Briefings** in the menu bar, then the plus titled **New briefing**.
2. Leave **Just me** chosen. For **Title**, write `Start page`.
3. Leave **Schedule** at `0 7 * * *`.
4. Leave **Delivery** at **Web**.
5. Choose **Create briefing**.

The page of the new briefing opens, with "Start page" at the top. Now we give it six blocks. For each one, choose **Add block** under **Content**, choose the kind, fill in the form, and choose **Save block**.

## Add the two notes that jobs write

The first block is a **Notes** block, in the group **More**:

1. For **Title**, write `Where things stand`.
2. For **File path**, write `where-things-stand.md`. The line below the field begins with "Resolves to".
3. Under **Width**, choose **Full width**.
4. Open **Advanced**. For **Directive**, copy this:

   > Copy the lines of this section as they are, without its first line. If the date in the first line is not today, begin with "Old, from" and that date.

5. For **Render mode**, choose **Structured (verbatim)**, and save the block.

A block shows a file however old it is. The directive makes a day on which the job failed visible.

The second block is a **Notes** block too. For **Title**, write `Weather`, and for **File path** `weather-today.md`. For **Directive**, copy this:

> Copy the lines of this section as they are, without its first line. If the date in the first line is two or more days before today, begin with "Old, from" and that date.

It allows one day, because the date is the one in Lisbon. Use the same render mode as before, and leave the width at **Automatic**.

## Add your tasks

Choose **Tasks**, in the group **Your day**.

1. For **Title**, write `To do`.
2. For **File path**, write `tasks.md`.
3. Under **Advanced**, for **Directive**, copy this:

   > List every task under its heading, word for word, also when nothing changed since the last briefing.

4. For **Render mode**, choose **Structured (verbatim)**, and save the block.

## Add the world outside

Three blocks are left.

1. Choose **Markets**. Leave everything as it is, and save.
2. Choose **News from websites**. For **Title**, write `In the news`. For **Source**, choose **BBC News**. Under **Width**, choose **Wide**. Under **Advanced**, write `3` for **Story count**, and for **Directive** copy this:

   > Three stories, one sentence each. Leave out sport and celebrities.

3. Choose **News from feeds**. For **Title**, write `Earthquakes`. For **Feed or category**, choose **Feed: USGS Magnitude 2.5+ Earthquakes, Past Day**. For **Max entries**, write `50`, because the block reads only ten otherwise. Under **Advanced**, for **Directive**, copy this:

   > Name the two strongest, each with its place and magnitude, and then how many there were in all.

The list under **Content** now has six blocks: Where things stand, Weather, To do, Markets, In the news, Earthquakes. If the order differs, the menu of a block has **Move up** and **Move down**.

## Have the first page made

1. Look at the clock and add five minutes. At 14:05 that is 14:10.
2. Under **Schedule and delivery**, write that time in **Schedule**, the minute first and then the hour. For 14:10 it is `10 14 * * *`.
3. Turn on **Enabled**, and choose **Save changes**.

Wait until the time has passed, and two or three minutes more. Then choose **Briefings** in the menu bar. If it still says "No briefings yet", load the page again a minute later.

The edition "Start page" is there. Go through it:

- **Where things stand** goes across the whole page. It has Marlow, the 50.00 and the book.
- **Weather** has the same numbers as `weather-today.md`.
- **To do** has all three tasks, under NOW and LATER.
- **Markets**, **In the news** and **Earthquakes** have numbers, stories and places that come from outside this server.

The model puts the page together, so the wording can differ from one day to the next. When a source has nothing, its block is left out.

## Answer it

The page says that a book has been recommended. We make that a task. Choose **Chat**, open the room **general**, where the edition is too, and send this:

> My assignment "Short classics" recommends a book to read first. Look up its title in recommendation.md, and add a line under NOW in tasks.md: "- [ ] Start reading" and the title. Leave the other lines as they are. Then mark "Water the tomatoes" as done.

Open **tasks.md** under **Files**, **My files**. It has a new line under NOW with the title of your book, and the tomatoes have an `x` between the brackets.

Now we have the page made once more.

1. In **Briefings**, choose the cog titled **Briefing settings**, and open **Start page**.
2. Write a time five minutes from now in **Schedule**, as before, and choose **Save changes**.

When it has passed, open the newest edition. **To do** has your book, and the tomatoes are gone. You wrote one sentence in a chat, and the page knows about it.

## Set it for every morning

In **Briefing settings**, write `0 7 * * *` in **Schedule** again, and choose **Save changes**.

From tomorrow, three things happen in this order: the weather at 6:10, the state of things at 6:50, and the page at 7:00.

The machine has to be awake at these times. A Mac that was asleep does all three when it wakes, and the page may then be made before the new notes are there. **Where things stand** then begins with "Old, from" and a date.

## What you have now

You have a start page that is made from eight places before you are up, and that you can answer. Its first three blocks follow one pattern: one part writes a file, and another part reads it. To put something new on the page, have a script or a job write it into a file, and add a **Notes** block that reads the file.

The page is yours to keep. Appointments are those in Istota's own calendar. To read another one, or to leave out "Short classics" one day, change the prompt of the job **where-things-stand**. Then take the invented things out and put your own in:

- **The expenses:** send "Remove the three expenses at Brasswick Bakery, Lanternfish Books and Thimble Cafe from my main ledger, and nothing else." Then look under Money, Transactions: they are gone.
- **The appointment:** send "Cancel the coffee with Marlow in your own calendar."
- **The tasks:** open the menu of `tasks.md` under Files, My files, choose **Edit**, and write your own.

To undo the rest:

- **The page:** in Briefing settings, open the menu **Briefing actions** and choose **Delete**. Its editions stay in the archive until you delete them there.
- **The job:** in Settings, Scheduled jobs, open **where-things-stand** and choose **Delete**. Its prompt is kept as a file: delete `where-things-stand.txt` under Files, My files, in the bot's folder, `scripts`, `prompts`.
- **The files:** delete `where-things-stand.md` and `tasks.md` under Files, My files.
- **The feed:** in Feed settings, choose Delete in the menu of its row, then **Save changes**.
- **The weather and the assignment:** see the end of [the lesson on the script](script-that-collects.md#what-you-have-now) and of [the lesson on the project](first-assignment.md#what-you-have-now).

From here:

- [How to build a briefing](../how-to/automate/build-a-briefing.md), with mail, calendars and briefings for a group
- [How to schedule a job](../how-to/automate/schedule-a-job.md)
- [Briefings](../reference/briefings.md), with every kind of block and source
