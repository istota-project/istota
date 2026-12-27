---
sidebar_label: Notifications
---

# About notifications

An assistant that works while you are away sometimes needs you. A mail waits for your approval, a job has failed five times, a password no longer works. This page explains how Istota brings such things to you, and why it does it in two ways at once.

## The list and the message

A message is good at interrupting and bad at waiting. It arrives in the middle of something, you mean to come back to it, and it is gone under twenty others. It can also fail to arrive.

So Istota keeps a list. Everything that needs you gets one line under the bell, on every page of the web app. Apart from that, it may also send a message, to Talk, mail, ntfy or your phone. The two do not depend on each other. If the message is lost, the line is still there. If you have set up no destination at all, you still have the list.

A line that asks for your approval shows the question, and Open takes you to the place in the chat where it was asked. A mail from a stranger has no Open, since nothing of it is in a chat until you approve it.

## A number that means something

The number at the bell counts what is open. It does not count what is new. Having looked at a question is not the same as having answered it, so a question that you saw and left is still counted.

For that to work, a line has to go when its reason goes. Most lines are about something: a held mail, a paused job, a rejected password. When you answer the question in Talk, the line closes here. When the job runs again, its line closes without your doing anything. Each time you open the list, every line is compared with the thing it is about, so what was settled elsewhere does not look open.

Some lines are only news, such as that a task failed. Nothing will ever settle them, so they close when you have seen them. This is why the list always opens on All. Under a filter for questions the news would never be seen, never close, and the number would grow for ever.

There is one exception. When an answer could not be delivered anywhere, the line holds the only copy that you have. It stays until you dismiss it.

## Once, not four times

In a chat, a job that fails on four nights leaves four messages. Under the bell it is one line, marked four times, and you were alerted once. If you dismiss a line and the same thing happens again, that is news, and you hear about it again. To dismiss means "not now".

The count is also a protection. Anyone can send your bot mail. Fifty forged messages in a minute become one line and one alert.

## What an alert says

An alert travels further than the list. It can appear in a Talk room, in a mail or on a locked phone. So as a rule it says what kind of thing waits and where to answer it, and the text itself stays under the bell, which only you can open after signing in. There are exceptions. The alert for a held mail names the recipients and the subject, since you may have to decide on it from there. One about mail from a stranger can have the sender and the subject. Alerts that the bot writes to you on purpose say what it wrote, and the previews of the iPhone app show the beginning of the text.

Such a preview is convenient, and it passes through Apple. In the standard mode Apple could read it. An install can instead encrypt it for your phone, and Apple then sees only that something arrived. It still sees when, and how often. Turning previews off does not change that, and in the standard mode the room's name still goes with the alert.

Encryption ends at the phone. What the lock screen shows is up to its settings.

## Who gets to interrupt you

Not every line deserves an alert, and what sends one is chosen for each kind. A question that already stands in your private chat is not posted into another room as well. A lab report that you are looking at right now does not also ring.

The bot itself can raise an alert, and has three levels for it. Two of them reach your phone, security and "action needed". It has to name one of these. Whatever it leaves unnamed is a note, which waits in the list and does not ring. So being careless is quiet and being loud takes a decision.

## Read next

- [Notifications](../reference/notifications.md), with every source and how it closes
- [How to get notifications on your phone](../how-to/connect/get-notifications-on-your-phone.md)
- [Delivery routing](../reference/delivery-routing.md)
