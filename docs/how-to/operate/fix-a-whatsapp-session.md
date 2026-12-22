---
sidebar_label: Fix a WhatsApp session
---

# How to fix a WhatsApp session

This guide shows you how to get WhatsApp working again on an install that is connected [by pairing](../connect/connect-whatsapp-by-pairing.md), and how to put an old session back. It is for the operator.

**Find out what is wrong before you pair again.** Pairing disconnects a session that may be fine, and for some faults it does not help.

On a Mac, leave out `sudo`.

## Find out what is wrong

1. Look for an alert under the bell, and at the line `whatsapp.baileys_bridge` in Admin > Health.
2. Read the end of the log. It names each closed connection with a number:

   ```bash
   sudo istota-stack exec tail -n 50 /data/db/whatsapp/whatsapp-baileys-session/sidecar.log
   ```

| What you see | Go to |
|---|---|
| The device is unlinked | [Pair again](#pair-again) |
| "Another client is using this WhatsApp session", or 440 in the log | [Another client has the session](#another-client-has-the-session) |
| "WhatsApp has not been connected for a while", or 405 in the log | [The connection stays closed](#the-connection-stays-closed) |
| "The saved WhatsApp credential cannot be read" | [The credential cannot be read](#the-credential-cannot-be-read) |

Meanwhile messages to WhatsApp fail with an error and are not sent later. Answers are still in the room in web chat.

## Pair again

Use this when WhatsApp has unlinked the device: after a long time with the phone offline, or because somebody removed it on the phone.

1. In Admin > Connections, press "Re-pair" on the WhatsApp card. If the card has "Unlink and re-pair" instead, press that and type `unlink`.
2. On the phone, open WhatsApp, Settings, Linked devices, Link a device, and scan the code. You have five minutes.
3. When the bot answers again, [remove the old session](#remove-old-sessions).

`sudo istota whatsapp pair --reset` does the same in a terminal.

The old session is moved aside, not deleted. If nobody scans in time, **nothing is linked any more**, even if the old session worked. Wait ten minutes and ask again, or [put the old one back](#put-an-old-session-back).

## Another client has the session

Somewhere a second program uses a copy of the same session: an old machine that still runs, or somebody who got hold of the files. WhatsApp keeps closing one of the two.

**If you know what it is**, stop it. Do not pair again. Istota tries again after 15 minutes, and then twice more, an hour apart.

**If you do not know**, treat the session as stolen:

1. On the phone, under Linked devices, remove the device that Istota uses. **Pairing again does not end the copied session. Only this does.**
2. [Pair again](#pair-again).
3. Find out who could read the machine's files or a copy of them.

If Istota has given up ("WhatsApp stopped retrying"), stop the other client if you can, and then pair again.

## The connection stays closed

The device is still linked, but WhatsApp refuses the connection. **Do not pair again**, since the session is good.

1. Check that the sidecar runs:

   ```bash
   sudo istota-stack compose ps whatsapp-baileys
   ```

   If it does not, run `sudo istota-stack up`.

2. If the log shows 405, WhatsApp does not accept the version of the client. The sidecar looks up the current one by itself and tries again, waiting up to 15 minutes between tries.
3. If the refusals go on, [update Istota](update.md). A newer release may carry a newer client. `sudo istota doctor --only whatsapp.baileys_release` says whether there is one.

The alert closes by itself when the connection is open again.

## The credential cannot be read

1. Look at the file's owner and mode:

   ```bash
   sudo istota-stack exec ls -ln /data/db/whatsapp/whatsapp-baileys-session
   ```

   `creds.json` belongs to user 10001 and has the mode `-rw-------`. If the mode is wrong:

   ```bash
   sudo istota-stack exec chmod 600 /data/db/whatsapp/whatsapp-baileys-session/creds.json
   ```

2. Restart the sidecar:

   ```bash
   sudo istota-stack compose restart whatsapp-baileys
   ```

3. Pair again only if `creds.json` is empty or damaged and `creds.json.bak` beside it cannot be used either. Afterwards, remove the old entry under Linked devices on the phone.

## Put an old session back

Use this when you paired by mistake, or when a pairing ran out of time and the session before it worked. It does not help once WhatsApp has unlinked that session.

1. See what there is. Only an entry marked "session" can be restored:

   ```bash
   sudo istota whatsapp restore-session --list
   ```

2. Stop everything that uses the session. **Two programs on one session damage it**:

   ```bash
   sudo istota-stack compose stop daemon web whatsapp-baileys
   ```

3. Restore the newest one, or name another by the time at the end of its name with `--date 20260101T120000Z`:

   ```bash
   sudo istota-stack compose run --rm --no-deps --entrypoint istota-drop daemon \
       istota whatsapp restore-session
   ```

   If a session is in place now, it asks you to type `unlink`, and moves that one aside too. Nothing is deleted, and both paths are printed. It refuses while the daemon still runs.

4. Start everything again:

   ```bash
   sudo istota-stack up
   ```

If the bot stays silent and the alert says that the device is unlinked, [pair again](#pair-again).

## Remove old sessions

Every session that was moved aside is still a credential for the account, and Istota never deletes one. Remove them when the new one works.

1. List them. The name of each ends in the time it was moved:

   ```bash
   sudo istota-stack exec ls /data/db/whatsapp
   ```

2. **This cannot be undone.** Delete each by its full name, and take care not to name `whatsapp-baileys-session` itself:

   ```bash
   sudo istota-stack exec rm -r /data/db/whatsapp/whatsapp-baileys-session.20260101T120000Z
   ```

3. On the phone, remove linked devices that you do not know or no longer use.

To stop using WhatsApp altogether, cancel a pairing that is still open. Then set `enabled = false` under `[whatsapp]`, take `whatsapp-baileys` out of `COMPOSE_PROFILES`, unlink the device on the phone, and restart. Turning it off leaves the session on the machine. After unlinking, delete that directory too.

## Check that it worked

Send the bot a message from a linked phone. It answers, and `whatsapp.baileys_bridge` in Admin > Health is OK the next time the checks run, within an hour.

## Related

- [The paired session](../../reference/messaging/whatsapp.md#the-paired-session)
- [How to connect WhatsApp by pairing](../connect/connect-whatsapp-by-pairing.md)
- [`istota whatsapp`](../../reference/cli/istota.md#whatsapp)
