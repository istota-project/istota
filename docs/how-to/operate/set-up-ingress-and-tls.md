---
sidebar_label: Set up ingress and TLS
---

# How to set up ingress and TLS

This guide shows you how to make a server install reachable at its own address, directly or through a reverse proxy you run, and how to serve a site of your own beside it.

Setup asks for all of this, so on a new install you may have nothing left to do. [Ingress and TLS](../../reference/stack.md#ingress-and-tls) compares the modes.

## Change how the stack is reached

Go through setup again, and choose the new mode when it asks about the web address:

```bash
sudo istota-stack setup --web --force
```

It writes the whole `config.toml` from its answers, so a setting that setup does not ask about goes back to its default. [Read what that resets](manage-the-stack.md#go-through-setup-again) first.

It changes `host.env`, `.env` and `[site] hostname` together. If you edit them one by one instead and `DOMAIN` and `[site] hostname` differ, the daemon refuses to start.

- **At your own address** (`direct`). Point the DNS name at the machine and open ports 80 and 443. The machine gets a Let's Encrypt certificate and renews it. Until the first one arrives, port 443 does not answer.
- **Behind a proxy** (`proxied`). Follow the next section.
- **Only on this computer** (`local`). The web UI answers on the machine's loopback. To reach it from outside all the same, [give it a public address](reach-a-local-install-from-outside.md).

## Behind a reverse proxy

Everything crosses the hop from the proxy to the stack: passwords, session cookies and the contents of webhooks. Encrypt it, unless nothing else shares that network, and make the proxy check the certificate. An encrypted hop that the proxy does not check stops only someone who listens. Someone who can redirect the traffic would present their own certificate.

1. In setup, choose the proxied address. Give the proxy's address, the private address and port the stack listens on, and the self-signed certificate, which is the default (`TLS_CERT_SOURCE=self-signed`).
2. Copy `/srv/app/istota/certs/fullchain.pem` to the proxy. `provision.sh` prints the certificate's SHA-256 fingerprint each time it runs, to compare.
3. Make the proxy forward to the stack over HTTPS and trust only that certificate:

   - nginx:

     ```nginx
     proxy_pass https://<LISTEN_ADDR>:<LISTEN_PORT>;
     proxy_ssl_verify on;
     proxy_ssl_trusted_certificate /etc/nginx/istota-upstream.pem;
     proxy_ssl_name <DOMAIN>;
     proxy_ssl_server_name on;
     ```

   - Caddy: `reverse_proxy https://<LISTEN_ADDR>:<LISTEN_PORT>` with a `transport http { tls_trust_pool file /etc/caddy/istota-upstream.pem  tls_server_name <DOMAIN> }` block.
   - HAProxy: `server istota <LISTEN_ADDR>:<LISTEN_PORT> ssl verify required ca-file /etc/haproxy/istota-upstream.pem verifyhost <DOMAIN> sni str(<DOMAIN>)`.
   - Traefik: a `serversTransport` with `rootCAs` naming the file and `serverName: <DOMAIN>`, referenced by the service.

4. Let websockets through for the admin browser console, `/istota/api/admin/browsers/console`:

   - nginx: `proxy_http_version 1.1;`, `proxy_set_header Upgrade $http_upgrade;` and `proxy_set_header Connection "upgrade";` in the location that passes `/istota/` on, and `proxy_read_timeout 3600s;`, so that a console with a still picture is not dropped.
   - Apache: `mod_proxy_wstunnel`, or `ProxyPass ... upgrade=websocket` on Apache 2.4.47 and later.
   - Caddy, HAProxy and Traefik do it by default.

5. Allow request bodies as large as the uploads you allow, [100 MB by default](../../reference/stack.md#upload-limits), and pass them on without storing them first (nginx: `proxy_request_buffering off;`). Otherwise the proxy keeps a whole upload before Istota can refuse it. Give `/istota/auth/` and `/istota/public/api/`, which anyone can post to, a limit as small as the stack's own.
6. Keep `/istota/auth/set-password`, `/istota/secret` and `/istota/public/api/` out of the proxy's access log, or leave query strings out of it. Do the same for `/webhooks/location` and `/istota/relics/`, and keep `/istota/calendar/` and `/r/` out altogether, since their token is in the path. Their addresses carry tokens that give access. nginx applies a location's log setting only once it has read the headers, so a malformed request is logged by the server block's `access_log`. Give that one a format without the address.

Istota sends its own `Content-Security-Policy`, `Referrer-Policy` and `X-Content-Type-Options`. Let the proxy pass them on, and do not have it set these itself. A page of another site, such as a dashboard, cannot show Istota in a frame. Link to it instead.

If the proxy verifies against a certificate authority of your own, choose `files` in step 1 and put `fullchain.pem` and `privkey.pem` in `/srv/app/istota/certs/` instead.

### Replace the proxy's certificate

The self-signed certificate is valid for ten years and is never replaced on its own, since a new one breaks the proxy's trust. To make a new one:

1. Delete the old one and make another:

   ```bash
   sudo rm /srv/app/istota/certs/fullchain.pem /srv/app/istota/certs/privkey.pem
   sudo /srv/app/istota/src/host/provision.sh
   ```

2. Copy the new `fullchain.pem` to the proxy and reload it.
3. Restart the stack with `sudo istota-stack down && sudo istota-stack up`.

## Serve your own site at the root

Without this, `/` leads to the web UI. To put a static site there:

```bash
sudo mkdir -p /srv/app/istota/site
sudo cp -r ./my-site/. /srv/app/istota/site/
sudo istota-stack host-env SITE_DIR=/srv/app/istota/site
sudo istota-stack up
```

The app keeps its own paths, such as `/istota/`, `/webhooks/` and `/r/`, the address of a shared relic. A folder with one of those names in the site cannot be reached. The bot cannot write to the site, so it changes only when you copy files. Its browser and page reader do not open the site, because it is at Istota's own address. A file or directory whose name starts with a dot is never served.

The site has the same address as the web UI, so a script on it runs with the web UI's access: it can read and change anything that a visitor who is signed in to Istota can. Put only pages and scripts there that you would trust with your own account, and leave out third-party scripts such as analytics or ads. Host any other site under a name of its own.

If `up` prints a warning and `/` still leads to the web UI, the directory is missing, or it overlaps one that the stack writes. Choose a directory that is not inside, and does not contain, the stack's own.

To go back, take the `SITE_DIR` line out of `/srv/app/istota/host.env` and run `sudo istota-stack up`.

## Check that it worked

1. Open `https://<your hostname>/` from another network and sign in. A failed sign-in with the right password usually means that the hostname differs from `[site] hostname`.
2. Run `sudo istota doctor --only web`. `web.tls` fails while there is no certificate.
3. Behind a proxy, open Admin > Browsers and view a live browser. If the console says it could not connect, the proxy does not forward websockets.

## Related

- [Ingress and TLS](../../reference/stack.md#ingress-and-tls)
- [`host.env` and `.env`](../../reference/environment-variables.md#hostenv-and-env)
