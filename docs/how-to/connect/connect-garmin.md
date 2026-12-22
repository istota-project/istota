---
sidebar_label: Connect Garmin
---

# How to connect a Garmin account

This guide shows you how to sign in to Garmin Connect once, for both your health values and the tracks of your runs. You need no terminal.

You type your Garmin password into Istota. It is used to sign in and is not stored. What is stored, encrypted, is the access that Garmin gives back, and your email address. **That access opens your Garmin account without the password until it runs out**, and the operator holds the key that decrypts it.

## Sign in

1. Open Settings > Connections, and find the card "Garmin Connect".
2. Type the email and the password of your Garmin account, and choose Connect.
3. If Garmin asks for a second factor, the card shows "MFA code". Type the 6 digits and choose Verify. You have five minutes.

If the code is wrong or too late, choose Cancel and start again with the password. The same holds if Istota was restarted in between.

## What happens now

| For | What is fetched | When |
|---|---|---|
| [Health](../records/record-health-data.md) | Sleep, stress, body battery, steps, calories, oxygen, heart values, breathing, weight and body fat | Every six hours, the last two days. Never today, since the day is not over |
| [Location](../records/import-garmin-tracks.md) | The points of runs, walks and hikes | Each night, the last seven days |

Each of the two happens only while its module is on. It starts within ten minutes. Istota only reads from Garmin and changes nothing there.

For the last week at once, choose "Sync health data" on the card. For more, ask the bot: "Sync my Garmin data for the last 60 days". That takes a while. If the bot says that it did not finish in time, it is still running, and the values come.

## If Garmin asks you to reconnect

When Garmin no longer accepts the sign-in, you get a notification. The stored access is then deleted and nothing is fetched. Sign in again as above. If Garmin is only out of reach, nothing is deleted and the next run tries again.

## Disconnect

Choose Disconnect on the card. It asks first, since connecting again needs your password, and the second factor if your account uses one. The bot can do it too when you ask it.

- The stored access is deleted, and fetching ends within ten minutes.
- Your Garmin email address stays stored.
- Everything that was fetched stays, in Health and in Location.
- Garmin is not told. A copy of the old access, such as the one in a [backup](../../reference/backups.md), may work until it runs out. It is encrypted there too.

## Check that it worked

The card says "Connected as" with your address. After "Sync health data" it says how many values were added. "0 added" with some "already present" is right too: they were there before.

## Related

- [Health](../../reference/modules/health.md)
- [Location](../../reference/modules/location.md)
