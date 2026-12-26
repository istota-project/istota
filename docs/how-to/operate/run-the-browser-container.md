---
sidebar_label: Run the browser container
---

# How to run the browser container

This guide shows you how to turn on web browsing for the bot, let it reach an internal site, sign it in to a site on a user's behalf, and clear what it remembers.

## Turn it on

Setup asks whether the bot can browse the web. To turn it on later:

1. Add `browser` to `COMPOSE_PROFILES` in `/srv/app/istota/.env`.
2. In `/srv/app/istota/config/config.toml`, set `enabled = true` under `[browser]`, and `api_url = "http://istota-browser:9223"`.
3. Build it and start it, with the release you run now:

   ```bash
   sudo istota-stack update vX.Y.Z
   sudo /srv/app/istota/src/host/provision.sh
   sudo istota-stack down && sudo istota-stack up
   ```

   If `.env` has `ISTOTA_TAG_UNSIGNED=1`, add `--unsigned` to `update` and use the name in `ISTOTA_TAG`, such as `main-<commit>`.

Or run `sudo istota-stack setup --web --force`, which does all of it. It writes the whole configuration from its answers, so [read what that resets](manage-the-stack.md#go-through-setup-again) first.

If the machine is short of memory, set `BROWSER_MAX_INSTANCES=1` in `.env` and run `sudo istota-stack up`. Then only one user's Chrome runs at a time.

## Let it reach an internal site

The browser reaches public addresses only. Add each internal host by its name to `config.toml`, or to `private_hosts` under General in Admin > Configuration:

```toml
[private_hosts]
"wiki.example.internal" = ["browser"]
```

For every site below one domain, use a [wildcard](../../reference/configuration/core.md#wildcards) and add the IPv4 address of each server they are on. The firewall opens only those addresses:

```toml
[private_hosts]
"*.lab.example.com" = ["browser"]
"10.0.0.5" = ["browser"]
```

If the host is in the table already, add `"browser"` to its list. A second line for the same host is an error. Then restart the stack, unless you made the change on the Configuration page, which does it for you.

The site has to run on another machine than Istota: the browser cannot reach services on its own host. Istota's own address is refused too, and no grant opens it. If the address of a site listed by name changes, the browser finds it again within five minutes. An address you listed yourself has to be changed by hand. If it still cannot, look for a name that did not resolve in `journalctl -u istota-browser-grants`.

## Sign in to a site for a user

When a site needs a person, for a code or a puzzle, sign in on the bot's own screen:

1. As a web admin, open Admin > Browsers and choose View on the user's live browser. If there is none, have the user ask the bot to open the site first.
2. Confirm with your password or a code sent to you.
3. Sign in. The login is kept for that user only, and the bot's later tasks for that user have it.

The console closes after an hour. Do not give console links to users.

**If the web UI is down**, use the display server directly:

1. Print the password:

   ```bash
   sudo cat /srv/app/istota/secrets/istota_browser_vnc_password
   ```

2. Open a tunnel from your computer, and leave it open: `ssh -L 6080:127.0.0.1:6080 <server>`
3. Open `https://127.0.0.1:6080/instances.html`, choose the user, and give the password. The browser warns about the certificate, which is made again at each start.

Do not publish port 6080. Its first page lists user names to anyone who can reach it.

On a Mac, run the first command inside `istota-stack shell`. The Mac forwards port 6080, so it needs no tunnel.

## Clear what it remembers

Ask the bot, as the user, to forget a site's logins, or all of them. The commands it uses are:

```bash
istota-skill browse state                                  # profile size and cookie domains
istota-skill browse forget --origin https://example.com    # one site's cookies and storage
istota-skill browse forget --all                           # every site's
istota-skill browse forget --all --profile                 # the whole profile, with its history
```

The user's browser sessions have to be closed first. Forgetting one site can sign the user out of others under the same domain. If `state` shows `null` for the domains, that user's browser is not running.

Removing a user does not delete their profile. `istota user remove` moves it aside on the browser's volume and prints the path.

## Replace the API token

`istota doctor` reports `browser.api_token` when the daemon and the browser have different tokens. Empty the file, and let the stack make a new one:

```bash
sudo truncate -s 0 /srv/app/istota/secrets/istota_browser_api_token
sudo istota-stack up
sudo istota-stack down && sudo istota-stack up
```

If you start the containers without `istota-stack`, put a random value in that file yourself.

## If it stops answering

The machine checks the container every minute and restarts it when it is stuck, so wait a few minutes first. Then:

```bash
sudo istota-stack compose ps browser               # healthy or unhealthy
sudo tail /var/log/istota/browser-health.log       # what the watchdog did
```

After too many restarts in half an hour, the watchdog gives up and alerts. Find the cause in `sudo istota-stack compose logs --tail 100 browser`, then let it work again with `sudo rm /var/lib/istota/browser-watchdog/crashloop_tripped`.

If `ps` lists no browser, run `sudo istota doctor --only runtime.egress_rules`. When it fails, the unit that writes the browser's firewall rules did not start, and the stack runs without the browser. `systemctl status istota-devbox-egress` says why. Correct that, then run `sudo istota-stack up`.

## Check that it worked

`sudo istota doctor --only browser` shows no failure. Then ask the bot to open a page and describe it.

## Related

- [The browser container](../../reference/stack.md#the-browser-container)
- [`[private_hosts]`](../../reference/configuration/core.md#private_hosts)
