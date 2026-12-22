---
sidebar_label: Set a reminder
---

# How to set a reminder

This guide shows you how to have the bot remind you of something at a set time. It is for everyone with an account.

## Ask for it

Write to the bot in the chat where the reminder should arrive:

- "Remind me tomorrow at nine to call the dentist."
- "In two hours, remind me to take the bread out."
- "Remind me every Friday at four to send the hours."

In Talk, on WhatsApp and in web chat this works the same. By SMS the bot cannot set one: a text does not prove who sent it.

**Wait for the answer.** It should name the day and the time. The bot writes the reminder down as a small job, and only then does it exist. If the time is wrong, say so.

**It can come a minute or two late.** Istota reads new reminders about once a minute, and one whose minute has passed by then comes at once. If the minute matters, use a timer.

The time is that of your own time zone, and it moves with you. If it belongs to a place, say so: "at nine New York time".

## Where it arrives

In the chat where you asked, or by mail if you ask for that. A web chat room that is also open in Talk gets it on both sides. For a room in web chat only, open the app: whether your phone rings depends on [your notifications](../../reference/notifications.md).

On WhatsApp, some installs may write first only within a day of your last message there. If yours is one, a later reminder does not arrive. Ask for it by mail, or ask your operator.

In a room that you share with others, everyone in it sees the reminder. A reminder cannot arrive in a WhatsApp group or on a mail thread with several people, so ask for it in your private chat.

## What happens then

- **It arrived:** the reminder removes itself.
- **Istota was not running at the time:** it comes late, when Istota is back.
- **It failed:** the bot tries twice more within five minutes. After that it says so under the bell, with Run now. The reminder then stays in your list as suspended and does not come again by itself. Press Run now, give it a new time, or delete it.
- **You left the room:** it does not come.

A reminder that repeats is an ordinary job and goes on until you stop it.

## See, move or cancel one

Ask the bot: "What reminders do I have?", "Move the dentist to ten", "Cancel the one about the bread."

Or open Settings > Scheduled jobs. Reminders have names that begin with `reminder-`, and the badge "One time". Open one to read it, change its schedule or delete it.

## Check that it is set

Open Settings > Scheduled jobs a minute after the bot answered. The reminder is in the list, and its page shows the next run. If the date there is a year away, its time had passed more than an hour before: set it again. The bell says so too.

If the page says "CRON.md has a problem", the file that holds your jobs has a mistake in it. The page says which. Correct it, or ask the bot to.

## Related

- [How to schedule a job](schedule-a-job.md)
- [`CRON.md`: one-time jobs](../../reference/files/cron-md.md#one-time-jobs)
