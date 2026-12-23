# Give Istota a project of its own

We will hand Istota a small research project: a list of short classic novels, and one page that says which to read first. It works on this by itself, in a few short runs. We decide what counts as done, what it may spend and which website it may read, and we change its direction halfway.

You need a finished install with a working model, and the sign-in of its first user or another administrator, because assignments are for administrators. Allow about an hour, much of it waiting. The project gets a budget of one dollar. No run starts once that is spent, but the last one may go a little over it.

## Agree on a charter

An [assignment](../reference/assignments.md) begins with a charter: a short text that says what to reach and what is allowed. Choose **Chat** in the menu bar, open the room **general**, and send this:

> I have an assignment for you. Write its charter and show it to me. Do not start it yet.
>
> Title: Short classics
>
> Goal: a list of short classic novels for me to read, and one page that says which one to read first and why.
>
> Without asking me, you may read pages on en.wikipedia.org and write files in the folder of the assignment. Nothing else.
>
> It is done when these three are true:
> 1. You check that books.csv has the columns title, author, country, year, why, source and at least 8 rows.
> 2. You check that recommendation.md is a Markdown file that can be read.
> 3. I confirm that I have chosen my first book.
>
> Frozen commitment, named sources: every row comes from a Wikipedia page that you opened during the assignment, and its address is in the column source.
>
> Budget: 1 dollar and 6 wakes. Check in every 6 hours.

A wake is one run of the assignment. The answer shows the charter. Go through it with your message beside it:

- The title is "Short classics".
- There are three items for "done": two that the host checks, and one that you confirm. The first names `books.csv`, all six columns and 8 rows.
- The budget is 1 dollar and 6 wakes.

If something differs, say what, and read the charter again.

## Approve it

Send this:

> Start it.

Istota shows the exact charter once more, with the line "This action needs your confirmation." below it. Read the charter and choose **Confirm**.

From here on the assignment works and spends without asking you, up to its budget. The charter tells it what it may do. The host holds three limits whatever the bot does: the budget, the websites it can reach, and that mail to other people waits for you. That it writes only in its own folder is an instruction and not a lock: it can read and change your other files.

## Watch the first wake

1. Open **Settings** and choose **Assignments** in the list at the side.
2. Open **Short classics**.

Beside the title is its state. The first wake starts by itself within a minute or two, and the state is then **Running**. Under **Done when** are our three items. One of them says "You confirm this".

Load the page again every few minutes, until the state is no longer **Running**. **Recent wakes** now has "Wake 1". Open its **Summary** and read what the bot did and what stopped it.

## Let it read one website

The first wake could not open Wikipedia, because an assignment starts with no access to websites.

Look at the card **Network access**. Under **Refused while running** is `en.wikipedia.org`. Choose **Add** beside it. If the wake did not get as far as trying, the host is not in the list. Then write `en.wikipedia.org` under **Add a host** and choose **Add host**.

The host is now under **Approved**. If other entries are listed as refused, choose **Dismiss** beside them. We agreed on one source, and one is enough.

## Change its direction

While we are here, we want a wider list than we asked for. Find the card **Note**, write this and choose **Send**:

> At least three of the books must be by authors from outside Europe and North America. Keep each reason in the column why to one sentence.

The next wake reads a note as your own words. We did not have to touch the charter.

The first wake usually left something for us too. If the page has a card **Steps for you** that asks for the website, write "You can read en.wikipedia.org now" under **Your report** and choose **Mark done**.

Load the page again. The assignment often starts by itself now, and its state is **Running**. If it is not, choose **Wake now** at the top of the page.

## Watch it work

This wake opens the pages and writes the files, so it takes longer than the first. Load the page again every few minutes, until the state is no longer **Running**. Then check three places:

- **Done when**: the two items that the host checks have the badge **Passing**. The host opened the files itself after the wake. It did not take the bot's word for it.
- **Budget**: two wakes of six are used, and some of the dollar.
- **Recent wakes**: the summary of the second wake names what it wrote.

At the top there may be a new card, **It says it is done**. That is the bot's opinion. We look for ourselves before we answer.

If one of the two items is still **Failing**, the text below it says what is missing. Choose **Wake now** and wait again. The project has six wakes for this.

## Read what it made

On the card **Charter**, choose **Open folder**.

1. Open **books.csv**. It has at least eight books. Look down the column **country**: three or more are outside Europe and North America. This is your note at work.
2. Take one row, open the address in its column **source** in your browser, and compare the author and the year.
3. Open **recommendation.md**. It says which book to read first and why.

Step 2 is not for show. The host checks that the table has its columns and rows. Whether they are true, only a reader can say.

If the countries are missing, or a row is wrong, go back to the page, say so in a **Note**, and choose **Wake now**. Use a new note for each thing you find. If the card **It says it is done** is at the top, **Wake now** is not there. Then write what is wrong under **What is missing** on that card and choose **Send back**, and the bot goes on working.

## Finish it

You have the list and the recommendation, so choose your first book. Go back to the assignment's page and choose **Confirm and finish…** beside the third item, then **Confirm and finish** in the question that follows.

The state is **Completed**. The bot could not have reached it alone, because the last item was yours. In the list of assignments, "Short classics" is now under **Finished**.

## What you have now

You have a reading list with its sources, and you have led a project from its charter to its end: a limit on what it spends, a check that does not depend on the bot, one website, and a note that turned it around. The next one can take days instead of an hour. Everything it found is in files, and another part of Istota can read those. We do that in the next lesson.

To undo what we did:

- **The website:** nothing to do. The approval was for this assignment alone, and it makes no more requests.
- **The files:** under Files, My files, open the bot's folder, then `assignments` and `short-classics`. Delete the files in it, then the empty folder.
- **The assignment:** its record stays under **Finished**. It does nothing and spends nothing there.

If you stop halfway, choose **Abandon** on the assignment's page. It then never wakes again.

From here:

- [Build a start page for your day](daily-dashboard.md), which reads `recommendation.md`
- [How to give Istota an assignment](../how-to/automate/give-istota-an-assignment.md), with deadlines, credentials and pauses
- [About unattended work](../explanation/unattended-work.md)
