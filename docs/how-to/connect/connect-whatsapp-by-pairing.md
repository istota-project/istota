---
sidebar_label: Connect WhatsApp by pairing
---

# How to connect WhatsApp by pairing

This guide shows you how to let people write to the bot on WhatsApp, by linking Istota to a phone's WhatsApp account as you would link a computer. It is for the operator: you need to be an admin in the web app and to have a shell on the machine.

The other way is [Meta's Cloud API](connect-whatsapp-through-meta.md). [About the two WhatsApp adapters](../../explanation/whatsapp-adapters.md) compares them.

## Before you start

**Use a number that is for the bot alone, and that you can afford to lose.**

- Istota connects with an unofficial client, and WhatsApp can block a number that it takes for automated. A block takes the number, not only the connection. If you cannot risk that, use the Cloud API.
- **The session that pairing makes is as good as the account.** Whoever has its files can read and send as that number, without a second check. Unlinking the device on the phone is what ends it.
- WhatsApp can change its protocol, and the connection then stays down until a new release of Istota.

You need a phone with WhatsApp signed in to that number. Keep it: WhatsApp unlinks a device when the phone has been offline for long, and you need the phone to link it again.

Be aware of groups too. Anyone who has the number can add it to a group. If one of your users is in that group, the bot records every message there from then on, and [answers some](../../reference/shared-rooms.md#when-a-message-is-answered). A group with none of your users is ignored.

On a Mac, leave out `sudo`, and run `istota-stack shell` first for the steps that edit a file.

## Turn it on

If setup turned the WhatsApp sidecar on, go to [Pair the phone](#pair-the-phone).

1. In `/srv/app/istota/.env`, add `whatsapp-baileys` to `COMPOSE_PROFILES`. The names are separated by commas:

   ```bash
   COMPOSE_PROFILES=browser,whatsapp-baileys
   ```

2. In `/srv/app/istota/config/config.toml`, set these two. If the file has a `[whatsapp]` table already, change it there:

   ```toml
   [whatsapp]
   enabled = true
   provider = "baileys"
   ```

3. Restart. This interrupts running tasks:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   ```

## Pair the phone

**A pairing code is as good as the account while it is shown.** Whoever scans it links a device. Do not share your screen meanwhile.

1. Open Admin > Connections. On the WhatsApp card, press "Unlink and re-pair". It is the right button for a first pairing too, because the web app cannot tell from outside that nothing is linked yet.
2. Type `unlink` to confirm. After a minute or so the card shows a code, which changes about every 20 seconds.
3. On the phone, open WhatsApp, Settings, Linked devices, Link a device, and scan it.

The card says "Paired. The session is linked." You have five minutes. If they pass without a scan, ask again: nothing is linked then. A new request within ten minutes of the last one is refused, and the message says how long to wait.

You can pair in a terminal instead, where the same codes are drawn:

```bash
sudo istota whatsapp pair --reset
```

It needs `--reset` for the first pairing too, and asks you to type `unlink`. It ends with "Paired. The WhatsApp session is linked and open." Ctrl-C stops the display, not the pairing: a scan still completes it until the time is up.

## Link your users' numbers

The bot answers only people whose number belongs to a user. Everyone else is ignored, and nothing of their message is kept.

**A number is a credential here.** Whoever holds it can give the bot work as that user and answer its questions.

1. Open Admin > Users, choose the user, then Edit settings.
2. Under Phone, enter the WhatsApp number with `+` and the country code, and save.
3. Have them send the bot's number a message. The field then says "Enrolled · Baileys" instead of "Waiting for first message".

In a terminal it is `sudo istota user ensure --name alice --whatsapp-number +15551234567`.

When somebody gives up a number, clear it at once. When they keep the number and change phones, the number goes [on hold](../../reference/messaging/whatsapp.md#a-number-on-another-phone) and they get a code by email, which they send to the bot in the same chat. If they cannot, "Reset identity" beside the field ends the hold, and the next message from the number enrolls again.

## Check that it worked

1. Send the bot's number a message from a linked phone. It answers.
2. Run the checks:

   ```bash
   sudo istota doctor --only whatsapp.
   ```

   `whatsapp.common` and `whatsapp.baileys_session` are OK. `whatsapp.baileys_bridge` is skipped in a terminal, since only the daemon can see the connection. Read that one in Admin > Health.

If nothing arrives, see [how to fix a WhatsApp session](../operate/fix-a-whatsapp-session.md).

## Related

- [How to use Istota by text or WhatsApp](../chat/use-istota-by-text-or-whatsapp.md), for your users
- [How to fix a WhatsApp session](../operate/fix-a-whatsapp-session.md)
- [WhatsApp](../../reference/messaging/whatsapp.md)
