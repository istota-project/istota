---
sidebar_label: Use Istota by text or WhatsApp
---

# How to use Istota by text or WhatsApp

This guide shows you how to write to the bot from your phone: how to begin, what you can send, how to answer it, and how to stop its messages.

Your install has to have SMS or WhatsApp turned on. Ask an admin for the bot's number.

## Link your number

Only an admin can link your number to your account. Give it to them with the country code, then send the bot's number a message. The bot answers there, and your chats in the web app get a room named SMS or WhatsApp with the whole conversation. You can read it there. To write, use the phone.

**Your number stands for you.** Whoever has your phone, or a copy of its SIM card, can write to the bot as you and reads its answers. Tell the admin at once when you lose it or give up the number.

**If you change phones or install WhatsApp again**, the bot stops answering on WhatsApp until you confirm that the number is still yours:

1. Send the bot any message on WhatsApp. It answers that it has mailed you a code.
2. Send the code from the mail in the same chat.
3. Send your request again. What you wrote in between is not kept.

Without the mail, open the bell in the web app and press "It's my number", or send `!whatsapp confirm` in a private Talk room. If you get this mail or notification and have not changed phones, somebody else may have your number. Do not confirm it, and tell the admin.

## Ask for something

Write as you would in a chat. Several short messages in a row are several requests, so put one request in one message.

On WhatsApp you can also:

- **send a photo**, with your question under it. The bot sees the picture and keeps a copy in `inbox/` in your files. Send it as a photo and not as a document.
- **send a voice note.** The bot writes down what you say and answers that. A spoken "yes" or "stop" is part of a request, and never an answer or a command.
- **ask for a picture**, such as a chart, if your install is linked by pairing.
- **ask for a page**, such as an itinerary or a game. The bot sends a link that [opens it on the phone](make-a-small-app.md#open-it-on-your-phone).

By text there are no pictures. A picture you send gets "MMS is not supported. Please resend the request as text."

**A text can do less than WhatsApp**, because it does not prove who sent it. It cannot reach your files, mail, memory or money. It can read and change your calendars and search the web. To allow more, open Settings > Preferences in the web app and look at Text messages. Some things cannot be added. Ask for those in the web app, in Talk or on WhatsApp.

**Do not send a password or key.** Ask the bot to store one, and it sends you [a link to a form](../connect/enter-a-secret-from-a-link.md) on WhatsApp or in another private chat. It never sends that link by text message.

## Answer a question

When the bot asks whether to go on, reply yes or no, in your own words if you like. Do it as your next message. Another subject cancels the question.

If the reply is "This needs approval on the web, in Talk or in WhatsApp", a text is not enough for this one. Open the web app and press the bell. No by text always works.

After an outage a late yes or no does not count on WhatsApp. The bot tells you and asks you to answer again.

## Stop the messages

Send STOP. The bot then sends nothing to you there, no reminder or alert either. Send START to go on.

In between, WhatsApp messages you write are ignored, except yes or no to a waiting question. **A text still does what it asks**, and the answer is only in the web app.

STOP on WhatsApp does not affect SMS, and the other way round. It does not silence a WhatsApp group: to do that, [switch the bot off there](switch-istota-off-in-a-room.md).

## Check that it worked

You get an answer on the phone, and the same answer is in the room in the web app.

If there is none, send START, in case messages were stopped. Then ask the admin whether the number is linked, and whether the service works.

## Related

- [SMS](../../reference/messaging/sms.md) and [WhatsApp](../../reference/messaging/whatsapp.md), with every limit
- [How to share a room](share-a-room.md#use-it-in-a-whatsapp-group), for WhatsApp groups
- [Commands](../../reference/commands.md#by-sms) that work by text
