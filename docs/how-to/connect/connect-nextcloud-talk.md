---
sidebar_label: Connect Nextcloud Talk
---

# How to connect Nextcloud Talk

This guide shows you how to let people write to the bot in Nextcloud Talk, on an install that has no Nextcloud connected yet. It is for the operator: you need a shell on the machine, and an admin of the Nextcloud who can add a user.

If you connected a Nextcloud during setup and chose Talk, skip to [Talk to the bot](#talk-to-the-bot).

## Before you start

- You need a Nextcloud with the Talk app. Istota's own stack has none. If an older release ran one for you, see [how to move the bundled Nextcloud](../install/move-the-bundled-nextcloud.md).
- The machine must be able to reach the Nextcloud. The Nextcloud does not need to reach Istota.
- An install on a Mac keeps its files in a folder on the Mac, and cannot be connected to a Nextcloud.

## Make an account for the bot

1. In Nextcloud, add an ordinary user for the bot, such as `istota`. **Do not use a person's account:** the bot reads every conversation that its account is in, and writes as that account. It needs no admin rights.
2. Sign in as that user, open Settings > Security, and create an app password under Devices & sessions.

## Connect it

These steps leave Istota's files where they are, on the machine.

1. Put the app password in a private file, `credentials.json`:

   ```json
   {"secrets": {"istota_nextcloud_app_password": "the app password"}}
   ```

2. Store it and delete the file. `put-files` exits 2 when it changed something, which is a success:

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   ```

3. In `/srv/app/istota/config/config.toml`, add this. The `[talk]` table is probably there already, with `enabled = false`. Change it there:

   ```toml
   [nextcloud]
   url = "https://cloud.example.com"
   username = "istota"
   auto_share_bot_dir = false

   [talk]
   enabled = true
   bot_username = "istota"
   ```

   `bot_username` has to be the bot's user name in Nextcloud, exactly. By it Istota tells its own messages from those of others.

4. Restart, which interrupts running tasks, and check:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   sudo istota doctor --only nextcloud.connection
   ```

   OK means that the bot could sign in and that Talk is there. Otherwise the line says what to correct.

Calendars then come from this Nextcloud too, unless the file has a `[caldav]` section.

To keep Istota's files in Nextcloud as well, go [through setup](../operate/manage-the-stack.md#go-through-setup-again) instead, and read there what that resets.

## Match the user names

Istota knows a person in Talk by their Nextcloud user name. **It must be the same as their user ID in Istota**, shown in Admin > Users. Someone with another name is a guest: in a group the bot answers them on somebody else's behalf, with none of their own things.

A user ID cannot be changed. For somebody whose names differ, [add a user](../operate/manage-users.md#add-a-user) with the Nextcloud name.

## Talk to the bot

1. In Talk, start a conversation and choose the bot's user.
2. Write a message. The bot shows what it is doing and then answers.

In a conversation of two it answers everything. To use it with others, see [how to share a room](../chat/share-a-room.md#use-it-in-a-talk-group).

## If it does not answer

- **Nothing happens at all.** Run the check above. If it is OK, look at `sudo istota-stack compose logs --tail 50 daemon`.
- **It answers alone with you, but not in a group.** Mention it with `@`. If that does not help either, `bot_username` is wrong.
- **It treats you as a guest.** Your user names differ, see [above](#match-the-user-names).

If the bot is in more than a handful of rooms, the [Talk signaling server](run-the-talk-signaling-server.md) makes messages arrive sooner.

## Related

- [Nextcloud Talk](../../reference/messaging/talk.md)
- [How to run the Talk signaling server](run-the-talk-signaling-server.md)
- [How to share a room](../chat/share-a-room.md)
