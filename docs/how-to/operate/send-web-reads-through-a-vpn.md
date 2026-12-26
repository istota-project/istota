---
sidebar_label: Send web reads through a VPN
---

# How to send web reads through a VPN

This guide shows you how to have the bot read the websites you list from another country, through a WireGuard VPN. Its browser, page fetches and feeds use the VPN for those sites, or for [every site](#read-every-site-through-it), and you can [leave some of the three out](#choose-what-uses-it). With Mullvad, [a site can have an exit of its own](#give-some-sites-another-exit). Everything else, mail, chat and models included, leaves from the server's own address as before.

You need an account with a VPN provider that offers WireGuard, or a WireGuard server of your own on a public address. Setup has the same questions on its VPN screen, so on a new install you can answer them there.

## Get a WireGuard configuration

1. On your provider's website, create a WireGuard configuration, sometimes called a device or a key. Make one for this server alone. A key works in one place at a time, and two machines that share one take the connection from each other.
2. Download it. You need a single file whose name ends in `.conf`. If you get a zip with a file for each server, unpack it and take any one of them. They hold the same key, and the country you set below decides the server.

The file holds a private key. Keep it to yourself, do not send it to the bot, and delete the file and the zip when the VPN works.

It looks like this:

```ini
[Interface]
PrivateKey = <a line of 44 characters>
Address = 10.64.0.2/32,2001:db8::2/128

[Peer]
PublicKey = <another line of 44 characters>
Endpoint = 192.0.2.10:51820
```

## Turn it on

1. As a web admin, open Admin > Configuration and find the `[vpn]` section.
2. Fill in the settings:

   | Setting | Value |
   | --- | --- |
   | `enabled` | On |
   | `provider` | Your provider's name, such as `mullvad` |
   | `address` | The IPv4 address on the `Address` line, such as `10.64.0.2/32`. Leave out the one with colons |
   | `hosts` | The websites, one per entry, such as `example.com`. Their subdomains are included. `*.pl` is every site under `.pl` |
   | `countries` | The country to leave from, by its English name, such as `Poland` |

3. At the end of the section, set the WireGuard private key to the `PrivateKey` value. Do not take `PublicKey`, which looks the same.
4. If the file has a `PresharedKey` line, set the WireGuard preshared key to its value. If it has none and a preshared key is set from an earlier provider, clear it, or the VPN does not connect.
5. [Review and apply](change-configuration-from-the-web.md). The stack restarts, which takes about half a minute and closes open browser sessions.

**If your provider is not in [the list](../../reference/configuration/core.md#vpn)**, or the server is your own, set `provider` to `custom`, `endpoint` to the file's `Endpoint` and `public_key` to its `PublicKey`, and leave `countries` empty. The endpoint has to be an IP address.

**If your provider is Windscribe**, set `cities` instead of `countries`.

**To do it on the server instead**, put the key in its file and the settings in `config.toml`:

1. Type this, paste the key, press Enter, then Ctrl-D. The key stays out of your shell's history this way:

   ```bash
   sudo tee /srv/app/istota/secrets/istota_vpn_wireguard_private_key >/dev/null
   ```

2. Add the settings to `/srv/app/istota/config/config.toml`:

   ```toml
   [vpn]
   enabled = true
   provider = "mullvad"
   address = "10.64.0.2/32"
   hosts = ["example.com"]
   countries = ["Poland"]
   ```

3. Restart the stack: `sudo istota-stack down && sudo istota-stack up`

## Read every site through it

In Admin > Configuration, turn on `all_sites` in the `[vpn]` section. `hosts` is then ignored. To leave some sites out, list them in `direct_hosts`. Their subdomains are left out too.

This covers what the bot reads from the web: its browser, page fetches and feeds, Tumblr and Are.na included. Mail, chat, models, and the commands a task runs still leave from the server's own address. Expect these differences:

- More sites refuse the bot or show it a CAPTCHA, because many turn away VPN addresses.
- When the VPN goes down, no site can be read at first, except those in `direct_hosts`. If it stays down, [your choice](#choose-what-happens-when-it-stays-down) counts for every site.
- Sites see a visitor from the VPN's country, and may change their language or prices.
- A site that has only an IPv6 address cannot be read.

## Choose what uses it

In Admin > Configuration, set `uses` in the `[vpn]` section to one or more of these:

| Entry | What it is |
| --- | --- |
| `browser` | Pages and PDFs that the bot opens in its browser |
| `web_fetch` | Pages that it reads without the browser |
| `feeds` | RSS and Atom feeds, Tumblr and Are.na |

What you leave out reads every site from the server's own address, the ones in `hosts` included. All three are on when `uses` is not set. With none on, nothing uses the VPN.

If a site or a feed turns the VPN's address away, you can also keep it off the VPN by name, in `direct_hosts`. For Tumblr that is `tumblr.com`, and for Are.na `are.na`.

## Choose what happens when it stays down

In Admin > Configuration, set `when_down` in the `[vpn]` section:

- `direct`, the default, if it matters more that the sites are read. The bot then reads them from the server's own address, which they see.
- `block` if these sites must never see the server's own address. Reads of them then fail until the VPN is back.

[About Istota's security](../../explanation/security.md#the-vpn-for-web-reads) says what each one gives away.

If you do not use Nextcloud Talk, also choose where alerts go. In Settings > Delivery, set "Send alerts to" to somewhere you will see them, such as web chat or email. Without that, the message that the VPN is suspended reaches nobody.

## Check that it works

Open Admin > Connections. The VPN card shows the address, city and country the sites are read from. The first check runs a few minutes after a restart, and Check now runs one at once.

On the server:

```bash
sudo istota-stack vpn status
```

Then ask the bot to open one of the sites. A site can still refuse the address, since some turn away VPN providers or hosting companies. Try another server, as below, or another country.

## Change where it leaves from

To move to another server in the same country:

```bash
sudo istota-stack vpn rotate
```

It prints the old and the new exit. It refuses while the VPN is [suspended](#bring-it-back-after-an-outage). The server is picked at random, so it can be the same one. Run it again for another. A new address can sign the browser out of sites.

To use another country, change `countries` in Admin > Configuration. You can also narrow it with `cities`. This prints your provider's countries and cities, spelled as the settings need them. Some are not what you might expect, such as `UK` and `USA`:

```bash
sudo docker run --rm -v /srv/app/istota/vpn-servers:/gluetun:ro qmcgaw/gluetun:v3.41.3 format-servers -mullvad
```

Put your provider's name in place of `mullvad`. Take a country or city from a row that says `wireguard` in the last column.

## Use only certain servers

Some providers rent part of their servers. To leave only from servers you choose, such as the ones the provider owns:

1. Run the `format-servers` command above. For Mullvad, a check mark in the `Owned` column means that Mullvad owns the server.
2. In Admin > Configuration, put the `Hostname` of each server you want in `relays`, such as `pl-waw-wg-001`. `countries` and `cities` are then ignored.
3. Apply it, then run `sudo istota-stack vpn status`. A `warning:` line names any server the provider does not have.

The VPN never leaves from a server that is not in the list. If none of them connects, it is down, and [your choice](#choose-what-happens-when-it-stays-down) counts.

## Give some sites another exit

By default, all sites leave from the same place. With Mullvad you can name other exits, such as one in Poland for `.pl` sites and one in New York for an American shop.

**This needs `provider = "mullvad"`.** There is one VPN connection, with one key, whatever number of exits you name. Each Mullvad server also runs a proxy that is reached only through that connection, and an exit is a list of those servers. Istota uses this for Mullvad only. With every other provider the VPN keeps its one exit.

1. Choose the servers. Run the `format-servers` command under [Change where it leaves from](#change-where-it-leaves-from), and take the `Hostname` of rows that say `wireguard`, such as `pl-waw-wg-101`. **Give each exit two servers or more.** They are tried in the order you write them, so when one stops answering, reads go on through the next. An exit with one server fails with it.
2. In Admin > Configuration, find `exits` in the `[vpn]` section and give each exit a name of your own:

   ```toml
   [exits]
   warsaw = ["pl-waw-wg-101", "pl-waw-wg-102"]
   new_york = ["us-nyc-wg-301", "us-nyc-wg-302"]
   ```

3. In `host_exits`, say which site uses which exit. A site is written in quotes and includes its subdomains, and the more exact entry wins. `default` is the VPN's own exit:

   ```toml
   [host_exits]
   "*.pl" = "warsaw"
   "example.com" = "new_york"
   "blog.example.com" = "default"
   ```

4. [Review and apply](change-configuration-from-the-web.md).

To do it in `config.toml` instead, write the tables as `[vpn.exits]` and `[vpn.host_exits]`, below the other settings of `[vpn]`, and restart the stack.

These rules decide how a site is read:

- A site in `host_exits` is read through the VPN whether or not it is in `hosts`.
- A site in `direct_hosts` is read directly, also when `host_exits` has it.
- `uses` counts here too. With `feeds` left out, for example, feeds from `.pl` sites are read directly.
- When no server of an exit answers, the read fails. It never leaves from another exit instead.
- While the VPN is suspended, these sites do what [`when_down`](#choose-what-happens-when-it-stays-down) says, like the VPN's other sites.

A read through a server in another part of the world takes longer. The first read through each server every hour can take a second or two more.

**With another provider in `provider`**, Admin > Configuration and `istota apply` refuse a change that leaves `exits` or `host_exits` in place, and setup asks you to remove them first. A `config.toml` edited by hand still loads, but reads of the sites in `host_exits` then fail. Take both tables out before you change the provider.

To check the exits:

```bash
sudo istota-stack vpn status
```

It has a line for each exit with its servers and sites, and a `warning:` line for a server that Mullvad does not have. The command reads nothing through the exits. Check now on the VPN card does, and so does `sudo istota doctor --only runtime.vpn`. Both name the server that answered for each exit.

If the check says that no address was found for an exit's servers, look at the name server that this machine uses. The proxies are under `relays.mullvad.net` and have private addresses in `10.124.0.0/16`, which some name servers leave out of their answers. Allow them there, or use another name server.

## Read one page through an exit

Once `exits` has an entry and `uses` includes `browser`, the bot can open a single page through any exit, whatever `host_exits` says. Ask for it in your own words, such as "open this page through the New York exit". The bot also has a list of the names, and can choose one for a site that differs by country or refuses the server.

The bot uses the `--exit` option of its browser for this:

```bash
istota-skill browse exits
istota-skill browse get "https://example.com" --exit new_york
```

- The page is opened signed out, with none of the cookies in the bot's browser, and is closed after the read. So the bot cannot click or fill in anything there.
- The bot solves a challenge page there as it does on any other read. When that fails, nobody can solve it by hand, because the page is closed.
- **It never reads directly.** A site in `direct_hosts` is read by the exit as well, and while the VPN is suspended the read fails, also with `when_down = "direct"`.

## Turn it off

Set `enabled` to off in Admin > Configuration. All sites are then read from the server's own address. The key and the other settings stay for the next time.

If you stop using the VPN for good, remove the key on the same page, and delete the configuration at your provider.

## If the sites cannot be read

In the first minutes of an outage, reads of the VPN's sites fail, also with `when_down = "direct"`. The machine restarts the VPN by itself, up to three times. If that does not help, it suspends the VPN and sends each admin an alert. In a test where the provider's server stopped answering, that took about eight minutes, three of them before the VPN noticed.

`sudo istota-stack vpn status` shows what is wrong:

| It shows | Do this |
| --- | --- |
| `state:      down since` a time | Wait a few minutes. It is being restarted |
| `state:      suspended since` a time, with a reason | [Bring it back](#bring-it-back-after-an-outage) |
| `container:  none`, with a reason | Correct what the reason names |
| `restarting`, with an error that a country, city or hostname is not valid | Correct it. The error lists the names that are |
| `running, starting` | Wait half a minute and look again |
| `running, unhealthy`, or `exit:       not known` | Check that the key and the address come from the same file, that the provider is the right one, and that no other machine uses the key |
| `held` | The stack is kept off the network. `sudo istota-stack hold off` ends that |

## Bring it back after an outage

A suspended VPN is tried again by itself, first after 5 minutes and later once an hour. If a setting or a key is missing, it waits until you correct that. You get a second message when it is back in use.

To try it at once:

```bash
sudo istota-stack vpn resume
```

If it does not connect, the command prints the last errors, and the table above says what to do about them.

If the sites were read directly in the meantime, the bot's browser can go on for a while without the VPN after it is back: a page can come from its cache, or over a connection that it still has open.

## Related

- [`[vpn]` settings](../../reference/configuration/core.md#vpn)
- [The VPN for web reads](../../reference/cli/istota-stack.md#the-vpn-for-web-reads)
- [Change the configuration from the web](change-configuration-from-the-web.md)
