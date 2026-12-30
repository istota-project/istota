---
sidebar_label: Set up sign-in
---

# How to set up sign-in

This guide shows you how to choose how people sign in to the web app: with an email address, with their Nextcloud account, or both. It is for the operator of an install on a server.

A new install has email sign-in, unless you chose otherwise in setup. If you want to replace Nextcloud sign-in, follow [how to move sign-in to email](move-sign-in-to-email.md), which has an order that locks nobody out.

## Before you start

- People reach the web app at its hostname over HTTPS, as in [how to set up ingress and TLS](set-up-ingress-and-tls.md). The browser does not keep a sign-in over plain HTTP.
- `[site] hostname` in `config.toml` is that hostname.
- **Keep a terminal open on the server** until you have signed in again. The commands in it work when no sign-in does.

## Let people sign in with email

1. In `/srv/app/istota/config/config.toml`, name the method. Keep `"nextcloud"` in the list if people use it now; whoever signed in with a method that you remove is signed out.

   ```toml
   [web]
   auth = ["nextcloud", "email"]
   ```

2. Restart:

   ```bash
   sudo istota-stack down && sudo istota-stack up
   ```

3. Attach an address to the first admin's account, and open the link that is printed to set a password. Whoever gets an address is signed out everywhere, also from Nextcloud sign-in, and signs in again. Do this even if you want to use codes, so that you can sign in when mail fails.

   ```bash
   sudo istota auth add alice --email alice@example.com --print-link
   ```

   **Whoever has the link can set the password.** It works for seven days.

4. Do the same for the others, here or in Admin > Users under Edit settings, which asks for your own password or a mailed code. [How to manage users](manage-users.md) has both.

A user with an address can sign in with a password, or with a six-digit code that is mailed to them. Codes, invitations and "Forgot password?" need [the bot's mail](../connect/set-up-the-bot-mailbox.md) to be set up.

## Ask for a code in a new browser

A password can be guessed, reused or phished. To ask for an emailed code after it in every browser that the user has not signed in from:

1. Check that mail arrives: sign in once with "Email code".
2. Set this in `config.toml`, then run `sudo istota-stack down` and `sudo istota-stack up`:

   ```toml
   [web]
   auth_new_browser_code = true
   ```

If mail stops arriving, print the code on the server, [as below](#help-somebody-whose-mail-does-not-arrive). If you turn mail off, the password alone is enough again. Nextcloud sign-in is not affected, since Nextcloud has a second factor of its own to turn on.

## Let people sign in with Nextcloud

**Whoever has a user ID on that Nextcloud gets the Istota account with the same ID.** Istota compares nothing else, not even the email address, and upper and lower case count as the same. So use only a Nextcloud whose admins you trust and where people cannot choose an ID themselves. If Istota has users already, compare the IDs that this command lists with the accounts there before you go on:

```bash
sudo istota user list
```

If an ID belongs to somebody else there, do not turn Nextcloud sign-in on. That person would get the other's chats, files and credentials.

No extra Nextcloud app is needed.

1. In Nextcloud, as an admin, open Administration settings > Security and find OAuth 2.0 clients. Add one with the name `istota-web` and this redirect URI, with your hostname. It has to match exactly. A client has one redirect URI, so an install that answers [on its own computer and at a public address](reach-a-local-install-from-outside.md#sign-in-at-the-new-address) has this sign-in at one of them. On an install at `localhost:<port>` the URI is `http://localhost:<port>/istota/callback`, and a browser at `127.0.0.1` goes to `localhost` for this sign-in and stays there. To have it at `127.0.0.1`, register that address instead and set it as [`oauth2_redirect_uri`](../../reference/configuration/core.md#web).

   ```
   https://istota.example.com/istota/callback
   ```

2. Copy the client identifier and the secret.

3. Store the secret on the server. Write this to a file `credentials.json` that only you can read:

   ```json
   {"secrets": {"istota_web_oauth2_client_secret": "the secret"}}
   ```

   ```bash
   sudo istota-stack put-files < credentials.json
   rm credentials.json
   ```

   It exits 2 when it stored something, which is a success.

4. In `config.toml`, name the method and the client. Keep `"email"` in the list if people use it now.

   ```toml
   [web]
   auth = ["nextcloud", "email"]
   oauth2_provider = "https://cloud.example.com"
   oauth2_client_id = "the client identifier"
   ```

   If the server reaches Nextcloud at another address than browsers do, set `oauth2_token_endpoint` and `oauth2_userinfo_endpoint` [too](../../reference/configuration/core.md#web).

5. Restart with `sudo istota-stack down && sudo istota-stack up`.

6. Add every person as a user of Istota, with their Nextcloud user ID as the ID. A Nextcloud account alone is not enough: the sign-in ends with a message that they are not set up here.

## Help somebody whose mail does not arrive

Print a password link, and give it to them directly. It works for one hour:

```bash
sudo istota auth reset alice --print-link
```

Or, if they have the page for the emailed code open:

```bash
sudo istota auth sign-in-code alice
```

It prints a code and when the sign-in was asked for. **Ask the user when they asked for the code, and compare the times before you read out the code.** Anyone can ask in their name, and the code signs in the browser that asked.

This also helps when the page refuses every code. After 20 wrong ones for an address within a day it takes no more, whoever typed them. A browser that the user has signed in from before is counted apart, so they can also use that one.

An admin who asked for a mailed code in the Admin pages, and does not get it, prints one with `sudo istota auth step-up-code alice`.

## See who signed in

Each result of a sign-in leaves a line in the log, with the method, the result, the client's address and the user. The user is `-` when the attempt matched nobody. What was typed is never logged.

```bash
sudo istota-stack logs --since 24h | grep sign_in
```

The address is `-` unless [`trusted_proxy_hops`](../../reference/configuration/core.md#web) is set. Users are told about a [sign-in from a new browser](../../reference/web-interface.md#signing-in).

## Check that it worked

Sign in from a private window with each method. Then:

```bash
sudo istota doctor --only web.auth
```

| Check | What a result other than OK means |
|---|---|
| `web.auth.methods` | `[web] auth` names no method. Nobody can sign in |
| `web.auth.session_secret` | The key that signs the sessions is missing |
| `web.auth.site_hostname` | The hostname is missing. Links in mails cannot be made |
| `web.auth.mail` | Mail is off. Only passwords work, you hand out links, and `auth_new_browser_code` has no effect |
| `web.auth.identities` | With email as the only method, somebody has no address or is disabled. Or mail is off and somebody has no password. Or an address belongs to no user. `sudo istota auth list` shows which |
| `web.auth.admins` | Several people can sign in and [no admin is named](manage-users.md#choose-who-is-an-admin) |
| `web.auth.proxy_ip` | Password attempts are not limited by client address, only by email address. Set [`trusted_proxy_hops`](../../reference/configuration/core.md#web) if nobody can get around your proxy, else leave it |

Most of these are skipped while email sign-in is off.

## Related

- [Sign-in methods](../../reference/configuration/core.md#sign-in-methods)
- [How to move sign-in to email](move-sign-in-to-email.md)
- [How to manage users](manage-users.md)
