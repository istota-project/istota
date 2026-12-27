---
sidebar_label: Track your location
---

# How to track your location

This guide shows you how to have your phone send its position to Istota, how to name the places you go to, how to stop, and how to delete what was recorded.

A record of where you were says more about you than most things. Read [who can see it](../../reference/modules/location.md#who-can-see-it) first. Two points matter most. Whoever runs the server can read it, also in the backups. And the points stay for a time that the operator sets, one year unless changed, if you do not [delete them](#stop-or-remove-a-device) before.

## Before you start

The operator turns tracking on for the install, with "GPS location tracking" in `istota setup` or `enabled = true` under [`[location]`](../../reference/configuration/modules-and-users.md#location). Your phone has to reach the server over HTTPS. An install on your own computer needs [a public address](../operate/reach-a-local-install-from-outside.md) for that. If Istota has no Location page, or its settings say "Location module is disabled", turn Location on in Settings > Preferences.

## Track with the iPhone app

1. In the [Istota app](../connect/connect-the-iphone-app.md), open Location, then the cog at the top. The page is called Location settings.
2. On the card "This device", tap "Turn on location tracking".
3. Allow the location when iOS asks. Choose "Always" when it offers that. If you allow it only while you use the app, nothing is recorded in the background. The card then shows "Allow always".
4. Choose a profile. Detailed draws a continuous line, sends every minute and uses more battery. Places records only arrivals and departures and sends every five minutes.

If the app says that the code is for a different server or address, it was connected before the operator turned tracking on. Open App settings in the app, choose Disconnect, and [sign in with a new code](../connect/connect-the-iphone-app.md#sign-in-with-a-code). Signing out is not enough. Disconnecting deletes what the phone has not sent yet.

If you refused the location before, iOS does not ask again. Tap "Open iOS Settings" and allow it there. If the button is missing, the app is too old for this. Update it.

The card also shows "Queued points", "Last sent" and "Last error". "Paused" means that iOS stopped the updates because the phone does not move. It goes on when you move.

### Do not measure the position at home

Under "Wifi zone" you can choose a saved place for the wifi that the phone is on now. While it is on that wifi, the app then reports the place itself and does no measuring, which saves battery. "Turn off" ends it. Such a point is called declared. It says that the phone was on the wifi, and somebody else using a phone there would look the same.

## Track with another app

Overland is an app for iPhone and Android that sends points to an address.

1. In Location settings, on the card "Provision a device", choose "Create code". It is shown once.
2. Copy the "Webhook URL" into Overland as its receiver endpoint. In the Istota app you can scan the code instead, with "Scan a code instead".

**Treat the code and the address like a password.** Who has it can send points as you, and Istota then believes that you are there. It cannot be used to read anything. If you leave the page before you used it, make another and remove the first.

## Name your places

Open Location. On a phone, the list of places is behind the Places button at the top.

- For a new place, choose "+ New place" and click on the map. Give it a name and a radius. A new place has a radius of 25 metres. That is small for a phone indoors, so make it larger for a home or an office.
- For a shop, a cafe or another public place, zoom in to street level, where the map shows its name, and click the name. The form opens with the name, the position and often a category filled in. This works on the default map. CARTO's map and OpenStreetMap's own tiles are pictures, so their names cannot be clicked.
- To name a place where you were often, open History, choose a range such as "This month", and choose Discover. Click a yellow circle to name it. Dismiss hides one that you do not want.

Naming a place also keeps its position from being looked up. When you open a day, Istota sends each stop that is at no saved place [to OpenStreetMap](../../reference/modules/location.md#what-leaves-the-server), to find its address. So name your home first.

"Delete" in a place's form cannot be undone. The points stay and lose the name. Past visits stay under the old name.

## Let the time zone follow you

In Settings, tick "Update timezone when I travel". It is off unless you tick it. When you have been in another zone for an hour or more and are no longer travelling, Istota changes the zone and tells you. Your briefings and jobs then follow the new time. If you set it back by hand, Istota leaves it for a day.

## Check that it worked

Open Location > Today. The map shows where you are, and Location settings shows "last sent" beside the device. After a visit of some minutes, the day lists it. If nothing comes:

| What you see | What to do |
|---|---|
| "last sent never" | The phone cannot reach the server, or the address was copied wrong. "Last error" on the phone says which |
| "Set up again" on the card | The device was removed from the list. Tap it to add the phone again. What it held is then sent |
| Points on the map, and no visits | They are too inexact. A point worse than 100 metres, unless the operator changed that, counts for no place |

## Stop, or remove a device

- To pause, tap Stop on the card "This device", and Start to go on.
- To take a device's access away, choose Remove beside it under Devices in Location settings. Its next attempt is refused. This is right for a lost phone too, together with [the other steps](../connect/connect-the-iphone-app.md#if-you-lose-the-phone).
- **Signing out or changing your password does not stop a tracker.** Remove it from the list.
- **Turning the Location module off does not stop the tracker.** Tap Stop or remove the device first, or points can go on arriving where you cannot see them. The switch hides the pages and deletes nothing. Old points still go when their time is over.

To delete what was recorded, open Location settings and use the first card, "Location history". It says how many points are stored and from when to when. Choose the last hour, 24 hours or 7 days, everything, or your own dates, and the card counts what is in that time. Then press Delete. The dialog names the exact time. **It cannot be undone.** Your visits in that time go too, and your saved places stay. The card is there with the module off as well, at `/istota/location/settings`. [Some copies are out of its reach](../../reference/modules/location.md#how-long-it-is-kept), among them the backups and what was said in a chat.

## Ask the bot

> Where was I last Tuesday afternoon?

> Save the place where I am now as "Library".

The bot can add, change and delete places, dismiss areas and import tracks without asking you first. It cannot delete points: only you can, in Location settings. What you ask in a shared room is answered there, for everyone in it to read.

## Related

- [How to share your location with a room](share-your-location.md)
- [How to import tracks from a Garmin watch](import-garmin-tracks.md)
- [About location](../../explanation/location.md)
