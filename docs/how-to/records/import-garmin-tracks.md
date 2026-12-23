---
sidebar_label: Import Garmin tracks
---

# How to import tracks from a Garmin watch

This guide shows you how to put the runs, walks and hikes that a Garmin watch recorded on your location map, for the times when the phone stayed at home.

You need the Location module, and your [Garmin account connected](../connect/connect-garmin.md).

## Import them

Once Garmin is connected, there is nothing to do. Each night at 03:40, the last 7 days are imported.

For older ones:

- The last 30 days: in Settings > Connections, on the card "Garmin Connect", choose "Import GPS tracks".
- Longer, up to a year: ask the bot.

> Import my Garmin tracks from the last 90 days

The bot does this without asking you first. The result comes as a notification a little later.

A point is imported only where your phone recorded nothing nearby at that time. If you carried the phone, you may see only the stretches where it had no signal. You can import the same days again. Nothing is doubled.

## Know what it does not do

- Only running, trail running, walking and hiking are imported. Cycling is not.
- A track makes no visits to places, and is never used when you [share your location](share-your-location.md).
- **An old track may go away again soon.** The cleanup of old points looks at the date of the activity. With the usual year, a run from 11 months ago stays one month.
- Disconnecting Garmin removes no track. To delete one, delete that time under "Location history" in Location settings. It takes the points of your phone from the same time with it, and a later import does not bring the track back.

## Check that it worked

The card says how many points came from how many activities. "No new GPS activities to import in the last 30 days" can also mean that there was an activity of another kind. Open Location > History on the day of a run. The line is on the map.

If a night's import fails, you get a notice. If the card says that you have to reconnect, [sign in to Garmin again](../connect/connect-garmin.md#if-garmin-asks-you-to-reconnect).

## Related

- [Location, with the rules of the import](../../reference/modules/location.md#garmin-tracks)
- [How to record health data](record-health-data.md)
