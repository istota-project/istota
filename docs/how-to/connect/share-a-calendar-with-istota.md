---
sidebar_label: Share a calendar with Istota
---

# How to share a calendar with Istota

This guide shows you how to let the bot see your calendar, how to get its events into yours, and how to take both back. It is for everyone with an account. You need no terminal.

## Choose a way

| Your calendar is in | Use | The bot can |
|---|---|---|
| The Nextcloud that your install is connected to | [The Nextcloud card](#from-nextcloud) | Read it, and change it if you allow that |
| Google | [Your Google account](connect-your-google-account.md), or its secret address | Read it, and change it with read and write. With the address, only read |
| iCloud, Fastmail, or anything else with a secret address | [The secret address](#by-its-secret-address) | Only read it |

If the bot may only read your calendar, it can still [send you events](#get-istotas-events-into-your-calendar).

## From Nextcloud

1. Open Settings > Connections. On the Nextcloud card, choose Connect if it says that you are not connected.
2. Under Calendars, choose Read-only or Read and write for each calendar.
3. Choose Save at the top of the page.

**With Read and write, the bot can move and delete events.** It is told to ask before it deletes one, but Istota does not enforce that. Read-only is enough for questions about your day.

If there is no such card, share the calendar in Nextcloud's own Calendar app, with the user that the bot has there.

## By its secret address

Many services give a calendar an address for other apps, often called secret, private or iCal address. In Google Calendar it is "Secret address in iCal format".

**Whoever has this address can read the whole calendar, without a password.** Copy it straight into Istota, and do not send it in a chat.

1. Copy the address in your calendar's settings.
2. Open Settings > Connections. On the card "Shared with Istota", choose Add calendar, and paste it.

Istota reads the calendar once while you wait. Then it reads it about every 15 minutes, so a change in your calendar takes that long to arrive. The address is stored encrypted and not shown again, not even to the bot.

| It says | What to do |
|---|---|
| That address did not return a calendar | It is probably the address of the web page. Look for the secret or iCal address |
| Istota cannot reach that host | It is in a private network. Your operator can [allow it](../../reference/sharing.md#private-hosts) |
| That calendar is too large | Share a smaller one. Your operator sets the limit |
| Not refreshing, later on the card | The last copy stays in use, and Istota keeps trying. If you reset the address at your provider, remove the calendar and add it with the new one |

## Check that it works

Ask in a private chat: "What do I have on Thursday?" Name an event that you know is there. To see which calendars the bot has, ask it that.

In a room with other people the bot can look in your calendar when you ask, and everyone sees the answer. Guests cannot ask about it.

## Get Istota's events into your calendar

The bot has a calendar of its own, for events that it makes for you. On the card "Shared with Istota", under "Istota's calendar", choose how they reach you:

- **Invitation by email** (at first). Each new event comes as an invitation to the first address in your profile, and nobody else. A move or a cancellation comes as an update. This sends mail, to you only. It needs an address in your profile, and an install that can send mail. Otherwise use the feed.
- **The calendar feed only.** Choose Get feed address, copy it, and subscribe to it in your calendar app. **The address is shown once, and anyone who has it can read all of these events.** On an install that answers only at `localhost`, only apps on that computer can read it, until it is [given a public address](../operate/reach-a-local-install-from-outside.md). Then choose Reset address for a feed that calendar apps elsewhere can read.

Choose one. If you accept the invitations and also subscribe, most apps show each event twice.

The bot can make only events for you this way. To invite other people, do it in your calendar.

## Let the bot see meetings that others plan

Ask the organizer to invite the bot's mail address too. The bot then sees the meeting and its changes. It never accepts or declines. An invitation that you forward does not count, because it does not come from the organizer.

## Take it back

- **A calendar from Nextcloud:** set it to No access and Save, or remove the share in Nextcloud.
- **A calendar by address:** choose Remove in its menu. Istota deletes the address and its copy. **The address itself still works for others who have it.** To end that, reset it at your provider.
- **A Google calendar:** [give Istota less, or take it all back](connect-your-google-account.md#give-it-less), on the Google card.
- **Istota's feed:** Reset address gives you a new one, Remove address gives you none. The old one stops at once. Events that a calendar app has already copied stay there until you remove the subscription.

Events that the bot wrote into your calendar stay. What it read stays in the chats where it told you.

## Related

- [Sharing over open protocols](../../reference/sharing.md)
- [How to accept a shared folder](share-a-folder-with-istota.md)
- [How to connect your Google account](connect-your-google-account.md)
