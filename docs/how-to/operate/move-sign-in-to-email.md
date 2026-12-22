---
sidebar_label: Move sign-in to email
---

# How to move sign-in from Nextcloud to email

This guide shows you how to let users sign in to the web UI with their email address, and how to turn the Nextcloud login off once everyone can.

It changes the sign-in only. Files, Talk and calendars stay in Nextcloud until you move them. To move the files, see [how to move to a local workspace](../install/move-to-a-local-workspace.md).

A new install without Nextcloud has email sign-in from the start.

## Before you start

- `[site] hostname` in `config.toml` is the address people use.
- The bot can send mail. Sign-in codes and password resets go out by mail. Without it, you hand out links yourself.

## Move everyone over

1. Turn both on. In `/srv/app/istota/config/config.toml`:

   ```toml
   [web]
   auth = ["nextcloud", "email"]
   ```

   Then restart with `sudo istota-stack down && sudo istota-stack up`.

2. Give each user an email identity, starting with yourself:

   ```bash
   sudo istota auth add alice --email alice@example.com --print-link
   ```

   Open the link, or send it to the user, to set a password. Set one for the first admin, so that a mail failure cannot lock you out.

3. Check that nobody is missing:

   ```bash
   sudo istota auth list
   ```

   Every user needs an identity that is not disabled, and has to have signed in once with a password or a code.

4. Turn the Nextcloud login off, and restart:

   ```toml
   [web]
   auth = ["email"]
   ```

   Sessions that began with a Nextcloud login end now. A user without an identity cannot sign in.

If you are locked out, `sudo istota auth reset <user> --print-link` prints a password link on the server.

Do not use `auth = ["none"]`. The stack's web UI refuses to start with it.

## Check that it worked

Sign out, and sign in with your email address. Then run `sudo istota doctor --only web.auth`.

## Related

- [Email login](../../features/web-interface.md#email-login)
- [How to set up ingress and TLS](set-up-ingress-and-tls.md)
