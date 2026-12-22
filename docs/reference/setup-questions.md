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
| AI service | One of: an Anthropic API key, an OpenRouter API key, or a Claude subscription's token from `claude setup-token`. Under more options: the model, and an optional key used only to list Anthropic's models. |
| Web address | How people reach Istota: only on this computer, at your own web address, or behind a proxy you run. The last asks for the proxy's address, one private address and a port to listen on, and the certificate between the proxy and Istota. |
| Nextcloud | Keep files on this server, or use your Nextcloud. With a Nextcloud: its address, the bot's username and app password, your own Nextcloud username, whether to chat in Talk, and whether the workspace is in the bot's Nextcloud files or on the server. On a Mac, the workspace is the Mac folder. |
| Email and calendar | Optional. For email: the bot's address, password and incoming mail server, and optionally the server's authserv-id, the outgoing server and the sending address. For a calendar, when there is no Nextcloud: a CalDAV address, username and password. |
| Features | Which of Money, Health, Feeds and Briefings are on, and whether the bot can browse the web. All are on to begin with. |
| Review | Every answer. Passwords and keys are shown only as set or not set. |

A Test button checks an API key, the web address, Nextcloud, email and the calendar before anything is saved. A Claude token cannot be tested there; it is first used after setup.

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
| Provider: `anthropic`, `openrouter`, or an id and base URL of your own; model id; API key | `--native-provider`, `--native-provider-kind`, `--native-base-url`, `--native-model` | `native` |
| Claude Code token, or an Anthropic API key | none | `claude_code` |
| Key used only to list Anthropic's models | `--anthropic-model-listing-key-file` | always |
| Email: IMAP and SMTP hosts, IMAP user and password, the bot's address, authserv-id | `--email`, `--imap-host`, `--imap-user`, `--smtp-host`, `--bot-email`, `--authserv-id` | always |
| CalDAV URL, username and password | `--caldav-url`, `--caldav-username` | without Nextcloud |
| GPS location tracking | `--location` | always |
| Money, Health, Feeds, Briefings | `--no-money`, `--no-health`, `--no-feeds`, `--no-briefings` | first run |
| The developer skill, and GitLab and GitHub tokens | `--developer` | always |
| The browser container, the Talk signaling server (with Talk), the WhatsApp sidecar | `--profile` | always |

Credentials have no flag. With `--yes` they are read from the environment under the names the daemon uses, such as `ISTOTA_NEXTCLOUD_APP_PASSWORD`. A `--yes` run leaves the browser container off unless `--profile browser` is given; the interactive question defaults to yes.

`istota setup --help` lists the remaining flags.

## Answers that decide more than one thing

| Answer | Effect |
|---|---|
| `local` ingress, "only on this computer" | Istota answers at `localhost` only, over plain HTTP. A job missed while the machine was off or asleep still runs once, up to 12 hours late. |
| `direct` ingress, "at my own web address" | Needs the name to point at the machine and ports 80 and 443 open. |
| `proxied` ingress | Istota accepts connections from the proxy's address only. |
| A Claude subscription | Claude Code is installed into the image after setup, which takes several minutes. |
| Mail server's authserv-id | Mail that claims a user's address and that the mail server did not verify is held for confirmation. Without it, the From: line is trusted. |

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

## Running it again

`istota-stack setup --web --force` and `istota-stack setup --force` start from the current answers. They keep a credential that is not retyped, and do not change the user, their name, email, time zone or features. They write the whole `config.toml`, so a setting that no question covers returns to its default. The previous files are kept as backups.

## Used by

- [How to install Istota on a server](../how-to/install/install-on-a-server.md)
- [How to install the Mac app](../how-to/install/install-the-mac-app.md)
- [How to install Istota on a Mac from the command line](../how-to/install/install-on-a-mac-from-the-command-line.md)
- [Running setup again](../deployment/running-the-stack.md#running-setup-again)
