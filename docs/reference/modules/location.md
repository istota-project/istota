---
sidebar_label: Location
---

# Location

What the location module stores, who can see it, and its limits. The operator's settings are [`[location]`](../configuration/modules-and-users.md#location). The module works for a user when `[location] enabled` is `true`, which it is not by default, and Location is on in their Settings > Preferences.

## Who can see it

| Who | What |
|---|---|
| You | Everything, on the Location pages and by asking the bot |
| The operator | Everything: the database, its backups, and the transcripts of the bot's tasks. The points are not encrypted on the server's disk |
| The bot, on your own messages | Everything, in your private rooms and in shared ones. **What it answers in a shared room is read by all of its members** |
| The bot, on a message from a guest, from somebody who mails you, by SMS, or on a job that nobody in a shared room asked for | Nothing. For mail you can allow it in [your settings](../../how-to/chat/let-istota-answer-people-you-dont-know.md). For SMS nobody can |
| The members of a room you share with | [One position, or the current one until a time](#sharing-with-a-room) |
| Other users of the install | Nothing, unless you share |

What the bot reads for an answer goes to the model provider, and stays in the history of the task.

## What leaves the server

| Who gets it | What | When |
|---|---|---|
| The provider of map tiles | Which part of the map you look at, from your browser. So it sees the neighbourhood, your IP address and the address of your Istota | You open a map. [`[web.map]`](../configuration/core.md#webmap) sets the provider, OpenFreeMap by default. With a CARTO key of your own in Location settings, it is CARTO |
| OpenStreetMap's address search (Nominatim) | **The exact position of a stop**, from the server and without your name | You open a day, or the bot sums one up, and a stop is at no saved place. The answer is kept on the server, with the position rounded to about 11 metres, for all users and [as long as points are](#how-long-it-is-kept) |
| The same | The text of an event's address | You ask the bot whether you attended something in your calendar |
| The model provider | What the bot reads | You ask the bot |
| Whoever opens a link in a shared location | That is OpenStreetMap, on a click only | |

Nothing is looked up for a stop at a saved place. Sharing looks up nothing either. The time zone is found without a network.

## Pages

| Page | Content |
|---|---|
| Today | The last position, the day's stops, trips, and elevation. It is read again each minute. If there is no data from a tracker at all, your browser is asked for its own position, which is only shown and not stored |
| History | A range from one day to the year so far, as a line or as "Heat map", with Discover for unnamed places |
| Location settings, behind the cog | This device, the map, the devices, the values the operator set for places, and [deleting your history](#how-long-it-is-kept) |

The list of places is at the side, and on a phone behind the Places button.

| Filter | Shows |
|---|---|
| Nearby | Places within 50 km of the last point from a phone. On unless you turn it off. An imported track does not count, and an old point does. When it is over a day old, the page says how old |
| Not visited | Places without a recorded visit |
| Search | Each word in the name, category or notes, in any case and without accents: `lodz` finds Łódź. Quotes keep words together. The filters are off while you search |

"Show all" ends both filters. A place that you open stays on the map in any case.

## Devices

Each device that sends points has a token of its own.

| | |
|---|---|
| What it allows | To add points to your history. It reads nothing and signs in nowhere. **Added points count as where you are**, for places, shares and the time zone |
| Shown | Once, when it is made. The server keeps a hash and the last four characters |
| Number | 20 for each account |
| Ends | When you remove it, or when your account is disabled, at the next attempt. When only the module is turned off, the receiver notices at its next restart, or when any token changes |
| Does not end | When you sign out, change your password or your session expires |
| "last sent" | Updated at most every ten minutes. "never" until the first points |

Turning tracking on again on the same phone replaces its token. "Create code" always makes one more. In Settings > Devices, Revoke on a phone removes the token for quick notes and recordings with it.

"Shared token (from before per-device tokens)" is from an older version. It works until you remove it. Remove it once each device that used it is set up again. The operator can set one, which counts after the web app's next restart:

```bash
istota secret ensure --user alice --service overland --key ingest_token --value …
```

It has to have at least 32 characters, which `openssl rand -hex 32` gives. A shorter one that is already stored works until it is removed, but somebody could guess it, and the log names its user each time the receiver loads. Set up those devices again.

| Message when you add a device | Reason |
|---|---|
| "This account already has 20 devices. Remove one first." | Remove one that you no longer use |
| The location module is off | Turn it on in Settings > Preferences |
| No hostname | The operator has to set `[site] hostname` |

## On the iPhone

The card "This device" is in the app only. A browser shows a sentence in its place. It needs app version 0.6.0, and 0.7.0 to scan a code.

| Item | Meaning |
|---|---|
| Tracking: On, Paused, Off | Paused is iOS saving battery while the phone lies still. It is not a fault |
| Profile: Detailed | A continuous line, sent every minute |
| Profile: Places | Arrivals and departures, sent every five minutes |
| Wifi zone | On this wifi, the saved place you chose is reported, and nothing is measured |
| Queued points | Waiting on the phone |
| Dropped | Lost on the phone and never sent |
| Sending to | The host only. The token is never shown |
| Send now, Rescan code, Refresh | |
| Set up again | Shown when the server refused the token |

Each profile asks for a precision of 100 metres. A phone also sends its battery level, speed, height, kind of movement and the name of the wifi, when it has them. They are stored with the point.

## The address for points

`https://<your hostname>/webhooks/location`. It is part of the web app and has no process of its own.

| | |
|---|---|
| Token | `?token=…` in the address, as Overland sends it, or `Authorization: Bearer …`, as the iPhone app does |
| Answers | 401 without a token, 403 for an unknown one, 400 for a body that is not Overland's format, 413 for a batch over a limit, 429 after too many wrong short tokens |
| One batch | Up to 5,000 points and 2 MB. A batch over a limit is not stored, and a client that keeps it sends it again unchanged, so set a smaller batch size there. Overland's largest, 1,000 points, fits |
| Wrong tokens | After 20 different wrong tokens under 32 characters from one network in 15 minutes, further short ones from there get a 429 with `Retry-After`. The right one does too, if it is short. A token of 32 characters or more is never held up. There is no such limit while [`trusted_proxy_hops`](../configuration/core.md#web) is 0, since the server then does not know who is calling |
| Reachable from outside | It has to be, for the phone. [A public hostname](../../how-to/operate/set-up-ingress-and-tls.md) with TLS is the simplest. An install on your own computer can [be given one](../../how-to/operate/reach-a-local-install-from-outside.md). A hostname in a VPN works too while the phone is connected to it. A code needs `https` |
| Access log | The stack's own nginx does not log this path. **A proxy in front of the stack writes the token into its log**, so turn its access log off for `/webhooks/location` |

One bad point in a batch is left out and logged without its values. The others are stored. The name of a wifi or of a kind of movement is kept up to 64 characters. A batch that a client sends twice is stored once, if its points have a `client_id`.

## Places and visits

| Rule | |
|---|---|
| Radius | 25 to 500 metres in the form, 25 for a new place |
| A name on the map | From zoom level 16, the default map labels shops, cafes and other named places. A click on one opens the form for a new place with its name, position and, for common kinds, category. A saved place or a yellow circle under the click goes first. [`carto` and `osm`](../configuration/core.md#webmap) are pictures, so their names cannot be clicked |
| A visit begins | With two points in a row inside |
| A visit ends | When a point is elsewhere for `visit_exit_minutes`. A silent phone does not end it |
| Inexact points | Worse than `accuracy_threshold_m`, 100 metres by default: stored and drawn, and count for no place |
| A moved or resized place | On the page, old points are sorted again. The bot does so only when asked to |
| A deleted place | The points stay without it, and past visits stay under its name. It cannot be undone |
| A dismissed area | Is not suggested again. "Restore" brings it back |

In a day's summary, a stop ends when you are first seen elsewhere, less the travel time. It is stretched by six hours at most.

## Sharing with a room

| | Once | For a time |
|---|---|---|
| Where | Shared rooms on the web, in Talk, and in WhatsApp groups on a paired number | The same |
| Who can read | Everyone in the room | Members who ask, also those who do not track themselves. The room may only have users of this install, so no guests |
| Your approval | None in the room itself. The exact text, when you ask from your private chat | Always, privately. The preview names up to five readers, or three and the number of the others |
| Which position | The one at the moment you ask | The one at the moment of the question |
| How long | One message, which stays | 5 minutes to 24 hours from your approval. One hour is proposed if you name none |

Not by email or SMS. A guest, a scheduled job and a task that another task started cannot share your location, or stop a share.

| Rule | |
|---|---|
| Current | The newest point from a phone, at most 15 minutes old and exact enough. If the newest is too inexact, there is no answer, and no older one is taken |
| Last known | Only once, only if you ask for it, at most 24 hours old, and marked so |
| Exact | The point, its accuracy and the time |
| Approximate | Both coordinates rounded to two decimals, about a kilometre north to south and less from east to west. No accuracy. It is less exact, not anonymous |
| Never shared | History, names of places, visits, wifi, battery, imported tracks |
| "Declared observation" | The position was reported by the wifi zone and not measured |

A time share ends at its time, on "Stop sharing my location" or "Stop sharing everywhere", when the readers of the room change, when its connection to Talk or WhatsApp changes, when the bot leaves it, and when the bot is switched off there. Each needs a new approval. Archiving the room in web chat does not end a share. A new one for the same room replaces the old. With your Location module off, nobody gets an answer, and the share goes on when it is on again before its end. Stopping works then too.

| Stopping | |
|---|---|
| Ends | Time shares, and those that wait for your approval |
| Withdraws | A single share that waits for your approval, or that you approved and that is not in the room yet. Its question goes from your notifications, and an approval pressed later is refused |
| Leaves | What is in a room already, and any other post that waits for you |
| From | The web, Talk, WhatsApp, SMS and email, in a message of your own. By SMS only "Stop sharing everywhere" |
| Too late for | An answer that was already on its way |

### The map

| Room | Map |
|---|---|
| Web | A card you can move. The reader's browser loads the tiles |
| Talk | A picture after the text. The file stays in the bot's Talk folder in Nextcloud |
| WhatsApp group | The picture with the text, one for each message |

The picture is drawn by the [browser service](../../how-to/operate/run-the-browser-container.md). Without it, or if drawing fails, the text and its link come alone. "Where is everyone?" has no map. "No map" works for a single share. A map stays in the room after a share ends.

## Garmin tracks

The [guide](../../how-to/records/import-garmin-tracks.md) has the steps.

| Rule | |
|---|---|
| Kinds | Running, trail running, walking, hiking |
| When | Nightly at 03:40, the last 7 days. The button takes 30 days, the bot up to 365 |
| Left out | A point that has one from the phone within 300 seconds and 150 metres. A declared point does not count as one |
| Repeated import | Replaces the points of the activity. Nothing is doubled. Time that you deleted stays empty |
| Used for | The map and the day, and your own question where you are, if it is the newest point. Not for visits, sharing, the time zone or Nearby |
| A failed night | One notice when its retries are used up. A limit at Garmin just waits for the next night |

## The time zone

With "Update timezone when I travel" on, Istota looks every 15 minutes. It changes the zone when the newest point, less than two hours old, and one at least an hour older are in the same zone, less than 100 km apart, and its clock differs from yours. A flight does not change it, nor does the open sea. The same zone is not set again for 24 hours. A zone that the operator manages is never changed.

## How long it is kept

| What | Kept |
|---|---|
| Points | `location_ping_retention_days` in [`[scheduler]`](../configuration/scheduler.md#retention): 365 days after they arrived, for an imported track 365 days after the activity. `0` keeps them. Turning your Location module off changes nothing here |
| Looked-up addresses | As many days, from the lookup. `0` keeps them. They are stored for all users together, without a name |
| Visits | Until you delete that time. No retention deletes them |
| Places, dismissed areas | Until you delete or restore them |
| Backups | [Encrypted copies](../backups.md), usually seven days longer |
| What the bot answered, and shared messages | As long as the chat |
| After your account is removed | In the [archive](../user-removal.md) that the operator keeps. The tokens are deleted |

You can delete points before their time, on the card "Location history" in Location settings. It works with the module off too. No command does it, and the bot cannot.

| Deleting your history | |
|---|---|
| Ranges | The last hour, the last 24 hours, the last 7 days, everything, or dates. Dates are whole days in your time zone, and both are included |
| Which points | By when they were recorded, not when they arrived. Imported tracks count too |
| Also goes | Visits in that time. A visit that began before or went on after keeps only that part. The current place, if nothing newer is left. A dismissed area, if no other point is in it. A shared position from that time that is not in a room yet |
| Stays | Saved places. Time shares, which have nothing to answer with until a new point comes |
| Afterwards | The time stays empty: a phone that sends its waiting points late, and a Garmin import, add nothing to it. Istota keeps the start and the end of the deleted time for that. A time with nothing stored cannot be deleted, so if a phone still holds points from it, let it send them first |
| Not reached | Backups, until they are replaced, and a restore of one brings the points back. Chats, shared maps and what the bot noted or answered. Looked-up addresses, which are stored without a name and go by themselves. The activity at Garmin |

## Used by

- [How to track your location](../../how-to/records/track-your-location.md)
- [How to share your location with a room](../../how-to/records/share-your-location.md)
- [How to import tracks from a Garmin watch](../../how-to/records/import-garmin-tracks.md)
- [About location](../../explanation/location.md)
