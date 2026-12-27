---
sidebar_label: Reach a local install from outside
---

# How to reach a local install from outside

This guide shows you how to give an install that answers only on its own computer a public address, such as `https://istota.example.com`, through a Cloudflare tunnel or through a tunnel or proxy of your own. It applies to the Mac app, to a Mac install from the command line, and to a Linux machine set up as "Only on this computer".

You need it for the iPhone app, for location from a phone, for text messages and WhatsApp through Meta, and to open Istota away from the computer. `http://127.0.0.1:8080`, or the port you chose, goes on working as before, and so does `http://localhost:8080`.

A server that people can already reach needs none of this. Serve it [at its own address or behind a proxy](set-up-ingress-and-tls.md) instead.

## Before you start

- **Anyone on the internet will see your sign-in page.** Check first that you have an email sign-in and a password that is long and used nowhere else. The one-use codes that sign you in to the Mac app work only on this computer. To add an address and a password, with your own user ID in place of `alice` (`istota user list` shows it):

  ```bash
  istota auth add alice --email alice@example.com
  istota auth set-password alice
  ```

- For the Cloudflare way, you need a Cloudflare account and a domain that uses Cloudflare's DNS. The free plan is enough.
- Choose a name one level below the domain, such as `istota.example.com`. Cloudflare's free certificate does not cover `istota.home.example.com`.
- The computer has to be on, awake and connected whenever you want to reach Istota.

The commands on this page are for a Mac. On Linux, put `sudo` in front of `istota-stack` and `istota`. With the Mac app, install the [command-line tools](../install/install-the-mac-app.md#install-the-command-line-tools) if you want to use them.

## Make the tunnel at Cloudflare

To use a tunnel or proxy that you already run, go to [Use your own tunnel or proxy](#use-your-own-tunnel-or-proxy).

Istota runs the tunnel's program itself. You make the tunnel in Cloudflare's dashboard and give Istota its token.

1. In the [Cloudflare dashboard](https://dash.cloudflare.com/), open Networking > Tunnels and choose Create a tunnel. Give it a name.
2. Cloudflare shows a command that installs its program. **Do not run it.** Copy it: the long text at its end is the tunnel's token. Istota takes the whole command or the token alone.
3. Go back to Networking > Tunnels, open the tunnel, and choose Routes > Add route > Published application.
4. Enter the name, such as `istota` with the domain `example.com`, no path, and this Service URL:

   ```
   http://istota:8080
   ```

   Enter it exactly like this, with `http` and `istota`, also when your `localhost` address has another port. The name `istota` exists only inside the tunnel, so a browser cannot open this address. Leave HTTP Host Header, under Additional application settings > HTTP, empty.

**Whoever has the token can run your tunnel**, and can then receive what is sent to your address, passwords included. Treat it like a password. Use one tunnel for one install: with the same token in two places, Cloudflare spreads the requests over both.

Whoever can sign in to your Cloudflare account can do the same, so turn on two-factor authentication there. Leave Bot Fight Mode off for the domain. It can block text messages, WhatsApp and the iPhone app, and Cloudflare's free plan cannot make an exception for one address.

## Turn it on

Turning it on restarts Istota, which interrupts a task that is running.

In the Mac app:

1. Open Settings > Public Address.
2. Enter the name, choose "Cloudflare Tunnel", and paste the token.
3. Choose Turn On….

In a terminal:

1. Run this with your name:

   ```bash
   istota-stack public-address set istota.example.com --tunnel
   ```

2. Paste the token when it asks, and press Enter. What you paste is not shown.

It checks the token's form, downloads Cloudflare's program the first time, starts the tunnel and waits up to a minute for the connection. If it refuses because nobody could sign in from outside, add an email address and a password as above, and run it again.

## Sign in at the new address

1. On a phone, turn wifi off so that it uses mobile data, and open `https://istota.example.com`.
2. Sign in with your email address and password.

Each address has its own sign-in, `127.0.0.1` and `localhost` included. Signing out at one does not sign you out at another.

If people sign in **with Nextcloud**, change the redirect address of the `istota-web` client in Nextcloud, under Administration settings > Security, to this:

```
https://istota.example.com/istota/callback
```

A Nextcloud client has one redirect address, so sign-in with Nextcloud then works at the public address and no longer on this computer's own address. Use an email sign-in there.

## Point your phone and services at it

Istota writes the public address into every link that it makes from now on. What you set up before still has the old one.

| To use | Do this |
|---|---|
| The iPhone app | [Show a new sign-in code](../connect/connect-the-iphone-app.md#sign-in-with-a-code) and scan it, or type the public address in the app |
| Location from the iPhone app | Nothing more. Location tracking has to be [on for the install](../records/track-your-location.md#before-you-start), or the app has no Location page. Turn it on before you connect the phone |
| Location with Overland | [Create a code](../records/track-your-location.md#track-with-another-app) and copy the new address into Overland. An address made before works too, once you replace its `https://localhost:8080` with the public address |
| Text messages | Set `https://istota.example.com/webhooks/sms/twilio`, or the same with `/telnyx`, [at the provider](../connect/connect-sms.md) |
| WhatsApp through Meta | Set `https://istota.example.com/webhooks/whatsapp` as the [callback address](../connect/connect-whatsapp-through-meta.md). A phone [linked by pairing](../connect/connect-whatsapp-by-pairing.md) does not need the public address |
| Istota's calendar feed | In Settings > Connections, choose Reset address and subscribe again. The old address stops |
| Folder shares from other servers | [Turn them on](turn-on-folder-shares.md). Users are then `<user id>@istota.example.com` |
| A Google connection | Add the public "Callback URL" from the [Google Workspace card](../connect/connect-google-workspace.md) to the OAuth client, beside the local one |

## Use your own tunnel or proxy

Your program has to run on the same machine as Istota: on the Mac itself, or on the Linux machine. The local address accepts nothing from the network.

1. Turn it on, and leave out the tunnel:

   ```bash
   istota-stack public-address set istota.example.com --proxy
   ```

   In the Mac app, choose "My own tunnel or proxy" in Settings > Public Address.

2. Set up your program so that it:

   - answers for the name over HTTPS, with a certificate that phones trust,
   - sends the requests on to `http://127.0.0.1:8080`, or your port,
   - passes the `Host` header on unchanged,
   - sends `X-Forwarded-For` with the visitor's address and `X-Forwarded-Proto` with `https`,
   - lets WebSockets through, for the admins' browser console, and does not hold back the chat's stream of events.

This is enough for Caddy, which also gets the certificate, if the name points at this machine and ports 80 and 443 are open to the internet:

```
istota.example.com {
	reverse_proxy 127.0.0.1:8080
}
```

For a Cloudflare tunnel that you run yourself, this is `config.yml`, with your tunnel's ID and credentials file:

```yaml
tunnel: 6ff42ae2-765d-4adf-8112-31c55c1551ef
credentials-file: /home/alice/.cloudflared/6ff42ae2-765d-4adf-8112-31c55c1551ef.json

ingress:
  - hostname: istota.example.com
    service: http://127.0.0.1:8080
  - service: http_status:404
```

Cloudflare's quick tunnels, on `trycloudflare.com`, do not pass streams of events, so chat does not work well through one.

Turn your proxy's access log off for `/webhooks/`, `/istota/calendar/`, `/istota/relics/`, `/r/`, `/istota/auth/set-password`, `/istota/secret` and `/istota/public/api/`. These addresses can carry tokens.

If you change Istota's port later with `istota-stack set-port`, point your program at the new one.

## Decide what Cloudflare may see

**Cloudflare decrypts the traffic.** Its network ends the encryption from your browser and starts another to the tunnel, so Cloudflare can read what passes: passwords, chats and files. If that is not acceptable, use a proxy of your own that has the certificate itself. [About Istota's security](../../explanation/security.md#a-public-name-for-a-local-install) says what else changes.

**Do not put Cloudflare Access, or another login page, in front of the name.** The iPhone app, Overland, calendar apps, phone providers and other servers cannot get past it. If you want Access all the same, it only suits an install that is used from a browser. Give these paths a Bypass policy for everyone: `/webhooks/`, `/r/`, `/istota/calendar/`, `/.well-known/ocm`, `/ocm-provider` and `/ocm/`. The iPhone app would need all of `/istota/`, which leaves nothing for Access to protect. Add `/istota/api/setup/state`, or the check reports Access as a problem.

## Know the limits

- **The Mac has to be awake**, with the app open or the VM running. While it sleeps, the address gives an error. A text or WhatsApp message that comes meanwhile can be lost, depending on how often the provider tries again. Overland and the iPhone app keep location points until they can send them.
- **Cloudflare refuses requests over 100 MB** on its Free and Pro plans. Istota's own limit for an attachment is [25 MB unless changed](../../reference/stack.md#upload-limits).
- **Cloudflare ends a request that is silent for 125 seconds.** The stream that keeps an open chat up to date sends a short signal every 20 seconds. One that is ended all the same connects again by itself and catches up.
- The network has to allow outgoing connections to Cloudflare on port 7844.

## Check that it worked

```bash
istota-stack public-address
```

The last line says whether the address reached this install from outside. The Mac app shows the same in Settings > Public Address. In the web UI, Admin > Connections has the last check on the Public address card, and `istota doctor --only web` has it as `web.public_address`. The check runs from your own network, so the phone on mobile data is the better proof.

| It says | What to do |
|---|---|
| the name has no DNS record | Add the published application to the tunnel, as in [step 3](#make-the-tunnel-at-cloudflare). For your own proxy, add the DNS record. A new record can take some minutes |
| the name could not be looked up from here | The computer is offline, or its DNS does not answer |
| no secure connection could be made | The name is more than one level below the domain, or the certificate is not ready yet |
| on this network the name leads to a private address | Your router or DNS server answers the name itself, often through a wildcard record for the domain. Visitors from outside are not affected. To use the name at home, make an exception for it there |
| Cloudflare has the name and no connected tunnel for it | The tunnel is stopped, or its token is that of another tunnel or was rotated at Cloudflare. The `tunnel:` line says more: `Invalid tunnel secret` means the token no longer works. If it stays at "connecting", [replace the token](#replace-the-token) |
| the front could not reach Istota | At Cloudflare, correct the Service URL to `http://istota:8080`: `http` and not `https`, and `istota` and not `localhost`, which would be the tunnel's own container. For your own proxy, check the port |
| the front sends requests on under another name | At Cloudflare, edit the route and clear HTTP Host Header under Additional application settings > HTTP, or have your proxy pass `Host` on unchanged |
| the proxy in front does not say who visits | Have your proxy set `X-Forwarded-For` to the visitor's address, or add it at the end. Until then Istota cannot limit sign-in attempts per address |
| Cloudflare Access is in front | Remove the Access application for this name |
| Cloudflare refused the request | A firewall or bot setting of the domain blocks it. Look in the domain's security events |
| the address redirects | Remove the redirect rule for this name |
| Istota's web app is not answering yet | It is starting. Try again in some minutes |
| something answers, and not Istota | The name belongs to another site or tunnel, or the route has a path |
| it was refused, or did not answer in time | Istota may be starting or busy. Try again in some minutes, then restart it. With a proxy at home, your router may not let you reach your own public address from inside. Try the phone on mobile data |
| the tunnel has no token | Run `set` with `--tunnel` again and paste the token. A [restored install](back-up-and-restore-a-mac-install.md) needs this, since backups leave the token out |

## Replace the token

If the token may have been seen by someone else:

1. In the Cloudflare dashboard, open the tunnel and choose Rotate token on its Overview tab. Select "Also disconnect existing replicas", then confirm. Without it, a program already connected with the old token stays connected until it restarts.
2. Give Istota the new one. In the Mac app, choose Replace Token… in Settings > Public Address. In a terminal, run the same command as before and paste it:

   ```bash
   istota-stack public-address set istota.example.com --tunnel
   ```

The public address does not answer between the two steps. Istota keeps running, and `127.0.0.1` works throughout.

## Turn it off

1. On each phone, open App settings in the Istota app and choose Disconnect, and stop Overland. A phone that still has the address goes on sending its sign-in, your location and queued notes to that name. For a phone that you do not have at hand, press Revoke beside it in Settings > Devices, and Remove beside it in [Location settings](../records/track-your-location.md#stop-or-remove-a-device).
2. In the Mac app, choose Turn Off… in Settings > Public Address. In a terminal:

   ```bash
   istota-stack public-address off --forget-token
   ```

   Without `--forget-token` the token is kept, and turning the address on again does not ask for it.

3. In the Cloudflare dashboard, delete the tunnel and the DNS record for the name. For a proxy of your own, take the name out of it.
4. Remove the address from the other services in the [table above](#point-your-phone-and-services-at-it).

## Related

- [`istota-stack public-address`](../../reference/cli/istota-stack.md#the-public-address)
- [About Istota's security](../../explanation/security.md)
- [How to set up ingress and TLS](set-up-ingress-and-tls.md)
