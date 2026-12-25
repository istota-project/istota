---
sidebar_label: Get notifications on your phone
---

# How to get notifications on your phone

This guide shows you how to have Istota reach your phone: through the iPhone app, or through ntfy on any phone. It also shows how to choose what alerts you and what the lock screen shows.

Whatever you choose, everything that waits for you is also under the bell in the web app.

## In the iPhone app

You need the app [connected to your install](connect-the-iphone-app.md).

1. After you sign in, iOS asks whether Istota may send notifications. Allow it. There is no other switch: the app registers the phone by itself.
2. If you said no before, open Settings > Notifications in the app and press "Open iOS Settings". Turn notifications on there, and return to the app.
3. In Settings > Notifications, look at the list under "Push notifications". It has a line that starts with "This iPhone".

If the page says "This server is not set up to send notifications", the operator has to [turn push on](../../reference/configuration/messaging.md#push). Use ntfy until then.

### Choose what alerts you

In Settings > Notifications:

- **For things that wait for you,** turn categories on or off under "Inbox notifications". One that is off sends no alert and is not in the number on the app's icon. It stays under the bell.
- **For chat,** choose "Alerts and badge", "Badge only" or "Off".

Press Save.

One room can differ. Open Settings in the room's menu in Chat and change Notifications there. Only you are affected, also in a room with others.

A chat message alerts you about 15 seconds after it arrives, and not if you read it before. If the server was away, messages older than five minutes only count in the number on the icon.

### Choose what the lock screen shows

A preview has the title and the beginning of the text. Anyone who can see your locked phone can read it.

- **To hide it on the lock screen only,** use Show Previews for Istota in the iOS settings.
- **To leave the text out of the notification,** turn off "Show message previews" in Settings > Notifications. **The name of the room is still sent and shown.**

Who can read it on the way depends on the server. The list of devices says which applies to your phone:

| Label | Apple can read |
|---|---|
| Private previews | A fixed text and the number on the icon. Your phone decrypts the preview |
| Private, no preview | The same. Your phone shows only the fixed text |
| Standard previews | The title and text, or the room's name when previews are off |

[Push delivery](../../reference/notifications.md#push-delivery) has the details, and what a relay sees.

### Take a phone off

- **The phone you hold:** turn notifications off for Istota in the iOS settings. Logging out in the app stops them too, but **it deletes messages, notes and recordings that the phone has not sent yet**, and stops location tracking.
- **A lost or sold phone:** press Remove beside it. This is not enough by itself, since a phone that is still signed in registers again when the app is opened. [End its sign-in too](connect-the-iphone-app.md#if-you-lose-the-phone).

## With ntfy

ntfy is an app for Android and iPhone that shows what is sent to a topic. Whoever knows the name of a topic on a public server can read it and write to it, so choose one that cannot be guessed, or use a server and a token of your own.

**Some alerts have names, addresses and mail subjects in them.** For a mail that is held before it is sent, that is every recipient and the subject. The operator of the ntfy server can read them, and so can everyone who knows the topic.

1. Install the ntfy app and subscribe to your topic.
2. In Istota, open Settings > Connections and enter the topic under ntfy, with the server and token if you have your own. If the server is refused because it is on a private address, ask your operator to [allow it](../../reference/configuration/messaging.md#ntfy-push-notifications).
3. In Settings > Delivery, choose ntfy for "Send alerts to". This replaces the place where alerts went until now. The page takes one place; for several, ask the operator, who can [name more than one](../../reference/delivery-routing.md#destinations).

An alert says what it is about and where to answer it. You cannot answer in ntfy.

## Check that it worked

Lock the phone and have the bot write to you from another device: send a message in Chat in the browser, and close the page before the answer comes. The alert arrives within a minute.

- No alert, but the number on the icon rises: the category or the room is on "Badge only", or a Focus mode hides alerts.
- A warning beside the phone in Settings > Notifications, that the latest notification failed: it goes when the next one arrives. If it stays, the operator looks at `istota doctor --only push`.
- "Notifications to this device have stopped": open the app on that phone, which registers it again.

An operator can send a test with `sudo istota push test --user alice`.

## Related

- [Notifications](../../reference/notifications.md)
- [About notifications](../../explanation/notifications.md)
- [Delivery routing](../../reference/delivery-routing.md)
