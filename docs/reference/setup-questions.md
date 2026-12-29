---
sidebar_label: Setup questions
---

# Setup questions

`istota-stack setup` writes an install's first configuration. It runs in the browser (`--web`) or in the terminal. Both check the answers with the same rules and write the same files for the same answers. The terminal asks more questions.

## In the browser

The screens, in order:

| Screen | What it asks |
|---|---|
| Welcome | The assistant's name (Istota by default), your name, your email, your time zone, and a username, suggested from your email. |
| Your account | The password you sign in with, twice. A re-run leaves this screen out. |
| AI service | One of: an Anthropic API key, an OpenRouter API key, or a Claude subscription's token from `claude setup-token`. Under more options: an optional key used only to list Anthropic's models. |
| Models | The main model, and a model for each of `fast`, `general` and `smart`, which use the main model unless you name another. Each shows the price the service lists, where it lists one. With a Claude subscription there is nothing to choose. |
| Web address | How people reach Istota: only on this computer, at your own web address, or behind a proxy you run. The last asks for the proxy's address, one private address and a port to listen on, and the certificate between the proxy and Istota. A Mac is not asked: the page shows the address on this Mac. |
| Nextcloud | Keep files on this server, or use your Nextcloud. With a Nextcloud: its address, the bot's username and app password, your own Nextcloud username, whether to chat in Talk, and whether the workspace is in the bot's Nextcloud files or on the server. On a Mac, the workspace is the Mac folder. |
| Email and calendar | Optional. For email: who hosts the mailbox, with what to set up there, then the bot's address, password and incoming mail server and port, and optionally the server's authserv-id, the outgoing server and port and the sending address. For a calendar, when there is no Nextcloud: a CalDAV address, username and password. |
| Features | Which of Money, Health, Feeds and Briefings are on, whether the bot can browse the web, and the model for [voice messages](transcription.md): one of the two built-in ones, another file, or off. All are on to begin with. |
| VPN | Optional, and off to begin with. Your provider, or another WireGuard server; its WireGuard file; what uses the VPN, of the browser, page fetches and feeds; the websites to read through the [VPN](configuration/core.md#vpn), or every website and the ones to leave out; what those reads do if the VPN stays down; and the country it leaves from, or the city with Windscribe. Under more options: a city, and exact servers. Another WireGuard server is asked for its address, port and public key instead of a country. |
| Review | Every answer. Passwords and keys are shown only as set or not set. |

The main model starts as `deepseek/deepseek-v4.1-flash-1214` with OpenRouter, and as the newest Claude Sonnet with an Anthropic key. The service can change its prices, and the setup goes on without them when it cannot fetch them. [Models](models.md) says what uses which.

A Test button checks an API key, the web address, Nextcloud, email and the calendar before anything is saved. A Claude token cannot be tested there; it is first used after setup. The VPN cannot be tested either: after setup, **Admin > Connections** shows whether it works.

The browser reads the WireGuard file on your own computer and fills in the address and the keys from it. Only those values are sent to the server, and the file is not. You can also type them. With a named provider the server in the file is not used, because the country decides the server. A provider's zip has to be unpacked first, and one of its files chosen.

The browser does not ask about WhatsApp, the Talk signaling server, the developer skill, devboxes, signing in with Nextcloud, a model endpoint of your own, the folder the workspace has in the bot's Nextcloud files, or sharing bot folders back to users. Those are set in `config.toml` or with the terminal setup.

## In the terminal

The questions, in order. Each has a flag, so that `--yes` can run without a terminal.

| Question | Flag | Asked |
|---|---|---|
| Bot name | `--bot-name` | always |
| First admin's user id | `--user` | first run |
| Display name | `--display-name` | first run |
| Time zone, as an IANA name | `--timezone` | first run |
| Email address of the first admin | `--user-email` | first run |
| Public hostname | `--hostname` | always |
| Ingress: `direct`, `proxied` or `local` | `--ingress` | always |
| Upstream proxy address, address to listen on, port | `--upstream-proxy`, `--listen-addr`, `--listen-port` | `proxied` |
| Certificate: `self-signed`, `files` or `none` for `proxied`; `acme` or `files` for `direct` | `--tls-cert-source` | `proxied`, `direct` |
| Connect to a Nextcloud, and its URL from the stack | `--nextcloud-url` | not with a Mac folder |
| Its URL as browsers reach it | `--nextcloud-public-url` | with Nextcloud |
| The bot's Nextcloud user, and its app password | `--nextcloud-user` | with Nextcloud |
| Workspace: `mount` or `local` | `--workspace` | with Nextcloud |
| Folder in the bot's files that holds the workspace | `--nextcloud-dav-prefix` | with `mount` |
| Share each user's bot folder back to them | `--no-nextcloud-auto-share` | with `mount` |
| Use Talk | `--no-talk` | with Nextcloud |
| OAuth2 client id and secret for signing in with Nextcloud | `--oauth-client-id` | with Nextcloud |
| Model backend: `claude_code` or `native` | `--brain` | always |
| Provider: `anthropic`, `openrouter`, or an id and base URL of your own; API key | `--native-provider`, `--native-provider-kind`, `--native-base-url` | `native` |
| Main model. A provider of your own has no default, so it must be named | `--native-model` | `native` |
| One model for everything, or a model for each of `fast`, `general` and `smart` | `--native-model-fast`, `--native-model-general`, `--native-model-smart` | `native` |
| Claude Code token, or an Anthropic API key | none | `claude_code` |
| Key used only to list Anthropic's models | `--anthropic-model-listing-key-file` | always |
| Email | `--email` | always |
| Who hosts the mailbox: `self_hosted`, `purelymail`, `migadu`, `fastmail`, `google_workspace`, `gmail` or `other`. Fills in the servers it knows and lists what to set up there | `--email-provider` | with email |
| IMAP and SMTP hosts and ports, IMAP user and password, the bot's address, authserv-id | `--imap-host`, `--imap-port`, `--imap-user`, `--smtp-host`, `--smtp-port`, `--bot-email`, `--authserv-id` | with email |
| CalDAV URL, username and password | `--caldav-url`, `--caldav-username` | without Nextcloud |
| GPS location tracking | `--location` | always |
| Money, Health, Feeds, Briefings | `--no-money`, `--no-health`, `--no-feeds`, `--no-briefings` | first run |
| The developer skill. Each user [connects their Git account](../how-to/connect/connect-a-git-account.md) in the web app | `--developer` | always |
| Speech model: `cohere-2b`, `cohere-nano`, a file on Hugging Face, or `off`. The first run suggests `cohere-nano` on a machine with less than 6 GB of memory, and `cohere-2b` otherwise. `--yes` takes that | `--speech-model` | always |
| The browser container, the Talk signaling server (with Talk), the WhatsApp sidecar | `--profile` | always |
| Read websites through a [VPN](configuration/core.md#vpn). No, unless it is on already | `--vpn-provider` turns it on, `--no-vpn` off | always |
| Provider, or `custom` for another WireGuard server; the IPv4 address in its WireGuard file | `--vpn-provider`, `--vpn-address` | with the VPN |
| The server's address and port, and its public key | `--vpn-endpoint`, `--vpn-public-key` | `custom` |
| What uses it: `browser`, `web_fetch`, `feeds`, or `all` or `none` | `--vpn-use` | with the VPN |
| Websites to read through it, or `all` | `--vpn-host` | with the VPN |
| Websites to read directly anyway | `--vpn-direct-host` | with `all` |
| What those reads do if the VPN stays down: `direct`, the default, or `block`. See [`when_down`](configuration/core.md#vpn) | `--vpn-when-down` | with the VPN |
| Country it leaves from. With `windscribe`, the city | `--vpn-country`, `--vpn-city` | with a named provider |
| Exact servers, instead of a country | `--vpn-relay` | no |
| The WireGuard private key, and the preshared key if there is one | none | with the VPN |

Credentials have no flag. With `--yes` they are read from the environment under the names the daemon uses, such as `ISTOTA_NEXTCLOUD_APP_PASSWORD`. A `--yes` run leaves the browser container off unless `--profile browser` is given; the interactive question defaults to yes.

`--vpn-use`, `--vpn-host`, `--vpn-direct-host`, `--vpn-country`, `--vpn-city` and `--vpn-relay` can be given more than once. A new country replaces the city and the servers chosen before it, and `--vpn-country any` removes the limit. The VPN's keys come from `ISTOTA_VPN_WIREGUARD_PRIVATE_KEY` and `ISTOTA_VPN_WIREGUARD_PRESHARED_KEY`. A `--yes` run refuses a VPN that could not start. In the interactive setup, a VPN without its key is left off and its other settings are saved.

`istota setup --help` lists the remaining flags.

## Answers that decide more than one thing

| Answer | Effect |
|---|---|
| `local` ingress, "only on this computer" | Istota answers at `127.0.0.1` and `localhost` only, over plain HTTP, until you [give it a public address](../how-to/operate/reach-a-local-install-from-outside.md). Setup does not ask for one, and keeps one that is there. A job missed while the machine was off or asleep still runs once, up to 12 hours late. |
| `direct` ingress, "at my own web address" | Needs the name to point at the machine and ports 80 and 443 open. |
| `proxied` ingress | Istota accepts connections from the proxy's address only. |
| A Claude subscription | Claude Code is installed into the image after setup, which takes several minutes. |
| The mail provider | Fills in the servers, ports and authserv-id known for it. What Istota connects to is what the fields say after that. |
| Mail server's authserv-id | Mail that claims a user's address runs when the mail server verified it, and is held for confirmation otherwise. Without the authserv-id, all of it is held. On an install that already reads mail, setup changes this only when an authserv-id is entered or removed, and says what applies. |

## The bot's address

On an install with a public name, both setups suggest an address at that name. They ask the machine's own DNS resolver for its MX records first, for at most four seconds.

| What DNS says about the name | What setup does |
|---|---|
| No MX record | Suggests `istota@<name>`, with the bot's name before the @. You then add the provider's MX record. |
| The MX is the chosen provider's | Suggests it. |
| The MX is another provider's | Suggests nothing, and names the server. |
| An MX, with `self_hosted` or `other` chosen | Shows the server and asks whether it is the one the bot will use. |
| A null MX, which says that the name takes no mail | Suggests it, and says that the record has to be replaced. |
| The name is a CNAME, or the install is behind a Cloudflare tunnel | Suggests `istota@mail.<name>`, because DNS allows no MX beside a CNAME. For a tunnel DNS is not asked. |
| The lookup failed | Suggests nothing, and says that it could not check. |

Any other address can be entered. Setup then checks where mail for its domain goes, and warns when that is not the chosen provider. It never stops you. An install that has an address is offered no other, `gmail` gets no suggestion, and neither does an install without a public name.

## What it writes

On the machine, under `/srv/app/istota`:

| Path | Content |
|---|---|
| `config/config.toml` | The settings. Nothing regenerates it afterwards. |
| `config/admins` | The first admin's id. An existing file is never changed. |
| `secrets/<name>` | One file per credential, readable only by the daemon's user (uid 10001). Empty when unused. |
| `data/.secret_key` | The master key. An existing one is never replaced. |
| `.env`, `host.env` | The stack's and the machine's own settings. |
| `rclone.conf` | The Nextcloud mount, when the workspace is in Nextcloud. |

## A browser setup, from start to finish

`istota-stack setup --web` makes a one-use code and a self-signed certificate that is valid for two days. It prints an address and the certificate's SHA-256 fingerprint, and serves the page on port 443:

```
https://203.0.113.5/istota/setup#code=7KQ2M-X9D4F-H3T8W-QP6ZA
```

| | |
|---|---|
| Certificate | The browser warns about it. Compare its fingerprint with the printed one before you go on. |
| Code | It is in the part of the address that a browser does not send to a server. The first browser to use it gets the only session. |
| See it again | `istota-stack setup-code`, while a setup is running. |
| Start over | Stop it with Ctrl-C, `istota-stack setup-cancel` or `systemctl stop istota-setup`, and run it again for a new code. |
| It stops by itself | After an hour without a request, or fifty wrong codes. Until the code is entered, the hour runs from the start, and opening the page does not extend it. |
| Behind a provider's NAT | The printed address is the private one. Use the public one with the same code. |
| `--local` | Plain HTTP on `127.0.0.1`, without a certificate. The port is `LOCAL_FORWARD_PORT` in `host.env`, or 8080. The page then answers only at `localhost`, `127.0.0.1` or `[::1]`. |
| `ISTOTA_SETUP_PUBLISH` | Another address and port than 443, such as `0.0.0.0:8443`. |
| On a new server | `istota-setup.service` runs it. `install.sh --server` and `host/cloud-init.yaml` start it, and `journalctl -u istota-setup` has the address. It is skipped once `config.toml` exists. |

Finish writes the settings, the credentials and your sign-in. The machine then builds what the answers need, sets itself up and starts the stack. This takes minutes when the browser or Claude Code has to be built. If Finish fails partway, the output names the files it left.

The terminal setup stops after it has written the files. `istota-stack check-image || istota-stack update <tag>`, then `/srv/app/istota/src/host/provision.sh`, then `systemctl enable --now istota-stack` do the rest.

Without `--force`, both refuse when a `config.toml` exists.

## Running it again

`istota-stack setup --web --force` and `istota-stack setup --force` start from the current answers, and write the same files back if you change nothing.

| | |
|---|---|
| Credentials | One that is not retyped is kept, unless the server it belongs to changes: a new Nextcloud address drops the app password, a new IMAP server the email password, and a new CalDAV address the calendar password. Another VPN provider drops the VPN's keys, address and servers. |
| The VPN | Its settings and keys are kept, on or off. Setup does not ask about `owned_only`, `exits` and `host_exits` in [`[vpn]`](configuration/core.md#vpn), and keeps them. While `exits` or `host_exits` is set, it takes no provider but `mullvad`. Another provider drops `owned_only`. |
| Mail | [Catch-all mode](configuration/messaging.md#email), how it sends, and the settings under `[email.alias]` are kept. Setup does not ask about them. A bot address at another domain, or email turned off, turns catch-all mode off, and setup says so. |
| Signing in with Nextcloud | A new Nextcloud address turns it off. The terminal setup can turn it on again. |
| Not changed | The user, their name, email, time zone and features. The browser shows them and has no password screen. |
| Set back to the default | Every setting in `config.toml` that no question covers. A browser run keeps the ones listed under [In the browser](#in-the-browser) that it does not ask about. |
| Backups | `config/config.toml.bak.<time>`, and `.env`, `host.env` and `rclone.conf` in `/srv/app/istota/backups/setup-<time>/`. The newest ten of each are kept. |
| Refused | A `[brain] kind` other than `claude_code` or `native`, and a `COMPOSE_PROFILES` entry setup does not know. In the browser also a `config.toml` that cannot be read, and an install without exactly one user who is both in `config/admins` and in a `[users.<id>]` block. |

A browser run stops the stack and the browser's watchdog while the page is open. If it does not finish, whether by Ctrl-C, `setup-cancel`, the idle hour or a failure, the previous files are put back and the stack is started on them. After Finish has installed the new files there is no way back of that kind: if a build fails then, the stack stays stopped, and the message names the `istota-stack update <tag>` that builds it again.

On an install at its own web address, browsers have been told to insist on a valid certificate for a year. The page then uses the Let's Encrypt certificate. Without one, only the IP address is printed.

## Used by

- [How to install Istota on a server](../how-to/install/install-on-a-server.md)
- [How to install the Mac app](../how-to/install/install-the-mac-app.md)
- [How to install Istota on a Mac from the command line](../how-to/install/install-on-a-mac-from-the-command-line.md)
- [How to manage the stack](../how-to/operate/manage-the-stack.md#go-through-setup-again)
