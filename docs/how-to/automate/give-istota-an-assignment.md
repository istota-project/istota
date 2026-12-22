---
sidebar_label: Give Istota an assignment
---

# How to give Istota an assignment

This guide shows you how to hand the bot a goal that takes days, such as "get three written quotes for a heat pump", and how to follow, steer and stop it. The bot works on it in short runs called wakes, and comes back to you when it needs something.

Assignments are for administrators. If Settings has no Assignments entry, your account cannot use them.

For something that repeats at a fixed time, [schedule a job](schedule-a-job.md). For something that fits in one answer, just ask.

## Agree on a charter

1. Open a private chat with the bot, on the web, in Talk or in WhatsApp. It does not work by email or SMS, in a shared room or in an incognito room.
2. Say what you want: "I have an assignment for you: get three written quotes for a ducted heat pump by the end of March."
3. The bot writes a charter and shows it to you. Go through it and tell it what to change:
   - **The goal.** What is there at the end that is not there now?
   - **What it may do without asking.** Name actions and people: "may write to the installers on my list about quotes". Do not write "whatever is needed".
   - **Done when.** Some items the bot's host checks itself, such as "`quotes.csv` has at least three rows with a source, a date and a price". Others are for you to confirm.
   - **Frozen commitments.** Values that no wake may change, such as the highest price.
   - **The budget**, in dollars and in number of wakes. Both are ceilings. [What the dollars mean](../../reference/assignments.md#the-budget) depends on how your model is paid for.
   - **A deadline** and **how often it checks in**. Without your word it is every six hours.
4. When it is right, say "Start it". The bot shows you the exact text once more and asks for approval. Read it, and approve.

**From here on it runs and spends without asking again, up to the budget.** If you change the charter before you approve, the question is withdrawn and the bot has to ask anew. As long as it is a draft, nothing happens.

What it may do without asking is an instruction to the bot and not a lock. These are held whatever the charter says: the budget, the websites it can reach, and mail to other people, which [waits for you as a draft](../chat/approve-or-discard-held-mail.md). It can change your files and your calendar like any other task of yours.

## Let it reach what it needs

At first an assignment reaches only the services that Istota is set up with. It can open no other web page, and it has no browser.

1. Open Settings, then Assignments, and choose the assignment. On a phone, open the list of settings with Settings at the top left.
2. Under "Network access", add each host it needs, such as `installer.example.com`, or a skill.
3. After the first wakes, look there again. What it tried and could not reach is listed, and so is a notice under the bell. Add only what you expected.

It has none of your stored credentials, also when all your rooms may use them. If it needs one:

1. On the same page, under "Credentials", choose "Add a credential". When the assignment has asked for one, choose Approve beside it.
2. Read which sites the credential is sent to, and confirm.
3. Add those sites under "Network access" too.

It has the credential from its next wake and signs in without asking you. Choose Remove to take it back. When the assignment is completed or abandoned, it loses it by itself.

**The browser and the devbox can send to anywhere once you add them.** [About network access](../../explanation/network-access.md) says what that means.

## Follow it

A wake writes nothing into your chats. You get a notice when it has a step for you, reports progress, is paused, runs low on budget or says that it is done. Notices are under the bell and in the chat where you approved the assignment. To move them, choose another chat under Notices on the assignment's page, or None.

The page shows the state, what was spent, each item under "Done when", and the last wakes with what they did. The text of a wake may quote a website or a mail, so trust it as much as you would trust that.

**A step for you:** do it, write what came of it under "Steps for you" and choose Mark done. Or answer in the chat. If the assignment is waiting for this step, nothing happens until then.

## Steer it

- **Leave a note:** write it under Note and choose Send, or tell the bot in the chat. The next wake reads it as your words, and it comes sooner.
- **Change the charter:** ask in the chat. It counts at once, and the next wake is told.
- **Give it more budget:** choose Dollars or Wakes under Budget, write how much to add, and choose Top up.

Do not steer it by writing into `SCRATCHPAD.md` in its folder. Those are the bot's own notes. It is shown your change, but not as your word, and may delete it.

## Stop it

- **For now:** choose Pause. No new wake starts. By SMS you can say "pause my heat pump assignment" too.
- **For good:** choose Abandon. This cannot be undone. The folder and the record stay.

**Both let a wake that is running finish.** To cut that off as well, pause first. Then send `!stop` in a chat where nothing runs. The bot lists what runs elsewhere, and the wake is the line with `[assignment]`. Send `!stop` with its number. Without the pause, the assignment only sleeps and wakes again.

Mail that it already wrote and that waits for you stays with your drafts until you discard it. What it sent or changed stays as it is.

## When it is paused

An assignment stops itself, and the notice says why.

| It says | Do this |
|---|---|
| Out of budget | Top up, or abandon it. There is no Resume here |
| No progress in several wakes | Read the last summaries. Leave a note that takes it further, then choose Resume |
| Failed several times in a row | The same. If the failures name a host, add it under "Network access" first |
| The same step failed four times | Tell it another way, or do the step yourself and say so |
| The deadline passed | Choose Resume to go on without a deadline, or set a new one in the chat first |

## Check that it worked

When a wake believes that it is done, the host checks its items again. Then the page says "It says it is done".

1. Open the folder with "Open folder" under Charter, and look at the result yourself. The checks test files and not whether what is in them is true.
2. Choose Complete, or write what is missing and choose "Send back".

If the last thing missing is an item for you to confirm, its button is "Confirm and finish…", and the assignment ends with it. If your charter allows it to finish on its own and nothing is left for you to confirm, it is completed without a question.

Finished too early? Choose Reopen and then Resume. An abandoned one cannot be reopened.

## Related

- [Assignments](../../reference/assignments.md)
- [About unattended work](../../explanation/unattended-work.md)
- [How to steer, stop or retry a task](../chat/steer-stop-or-retry-a-task.md)
