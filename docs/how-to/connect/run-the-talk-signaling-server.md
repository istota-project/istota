---
sidebar_label: Run the Talk signaling server
---

# How to run the Talk signaling server

This guide shows you how to have Nextcloud push Talk messages to Istota, instead of Istota asking for them. Messages arrive sooner, and Nextcloud gets fewer requests. It is worth the extra container when the bot is in more than a handful of rooms.

## Before you start

- Istota already works in Talk without it.
- You can run `occ` on the Nextcloud server.
- The stack's address, such as `https://istota.example.com`, is reachable from browsers and from the Nextcloud server itself.
- Everyone who uses Talk on that Nextcloud is affected. Registering a signaling server changes how calls are set up for all of them. Media stays peer to peer and calls keep working, but it is a shared service, so tell its owner.
- Only one Istota should use it. A second one, such as a test install, gets every event too. Point it at a test Nextcloud.

If you already have a signaling server that Talk uses, go straight to [step 4](#set-it-up).

## Set it up

Keep the order. If Istota is told to use the server before Talk knows it, the daemon does not start, and neither does the web UI.

1. Make a secret, and add these lines to `/srv/app/istota/.env`. The second is your Nextcloud's address. If browsers and the stack use different ones, give both, separated by a comma:

   ```bash
   ISTOTA_TALK_SIGNALING_SECRET=<the output of: openssl rand -hex 32>
   ISTOTA_TALK_SIGNALING_BACKEND_URLS=https://cloud.example.com
   ```

   Add `signaling` to the `COMPOSE_PROFILES` line in the same file. Then start it:

   ```bash
   sudo istota-stack up
   ```

   Without a secret of your own, the server makes a random one that Talk does not know.

2. From the Nextcloud server, check that it answers:

   ```bash
   curl -s https://istota.example.com/standalone-signaling/api/v1/welcome
   ```

   The answer has `"nextcloud-spreed-signaling":"Welcome"` in it. Do not test with `curl -I`, which gets a 404.

3. On the Nextcloud server, register it with the same secret:

   ```bash
   occ talk:signaling:add https://istota.example.com/standalone-signaling/ <secret> --verify
   ```

   `--verify` makes Nextcloud check the server's certificate. It does not test the connection. If the address changes later, run the command again.

4. In `/srv/app/istota/config/config.toml`:

   ```toml
   [talk.signaling]
   enabled = true
   url = "http://signaling:8080"
   ```

   This is the way from the daemon to the server inside the stack. For a server of your own elsewhere, leave `url` out, and the daemon uses the address Talk has.

5. Restart:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   ```

The bot now shows as present in its rooms at all times. It is not in a call, and never joins one.

## If the daemon does not start

Talk does not have the server yet. The daemon then refuses to start, rather than go back to asking without telling you. Set `enabled = false` and restart to get the bot back, and repeat step 3. `occ talk:signaling:list` shows what Talk has.

A message posted by the bot in the first seconds of a start can fail while the signaling server is still coming up. Later ones are tried again.

## Check that it worked

Run `sudo istota doctor --only talk.signaling`, which has no `FAIL` line when the server is registered and answers. Then write to the bot in Talk.

## Related

- [`[talk.signaling]` settings](../../reference/configuration/messaging.md#talksignaling)
- [Nextcloud Talk](../../reference/messaging/talk.md)
