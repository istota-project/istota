---
sidebar_label: config.toml
---

# `config.toml`

The one configuration file of an install, in TOML. This page says where it is, how it is read, and which page describes each table. `config/config.example.toml` in the repository has every setting with its default and a comment. [About configuration](../../explanation/configuration.md) explains what belongs in this file and what is stored in the database.

## Where the file is

The first of these is used:

1. The path given with `-c PATH`
2. The path in `ISTOTA_CONFIG_PATH`. A path that does not exist is passed over
3. `config/config.toml` in the working directory
4. `~/src/config/config.toml`
5. `~/.config/istota/config.toml`
6. `/etc/istota/config.toml`

Without any of them, every setting has its default.

On the stack the file is `/srv/app/istota/config/config.toml` on the VM. The containers see it, read-only, as `/data/config/config.toml`. `istota setup` writes it once. After that it is changed on the [Configuration page](../../how-to/operate/change-configuration-from-the-web.md) of the web app, with `istota-stack apply PLAN`, or by [going through setup again](../../how-to/operate/manage-the-stack.md#go-through-setup-again), which resets every setting that setup does not ask about.

## How it is read

```toml
bot_name = "Istota"
db_path = "data/istota.db"

[nextcloud]
url = "https://nextcloud.example.com"
username = "istota"

[talk]
enabled = true

[scheduler]
poll_interval = 5
```

- The file is [TOML 1.1](https://toml.io/en/v1.1.0). On the stack, write it in TOML 1.0, because `istota-stack` reads the file with the VM's Python, which may know no more. With a comma before a closing brace, an inline table over several lines, or `\e` and `\x` in a string, `istota-stack up` names the line in a warning and starts the containers without the file's `[vpn]`, `[private_hosts]` and `[site]`. What Istota writes itself is TOML 1.0.
- A setting that is not in the file has its default. An empty table changes nothing.
- An unknown key is ignored with a warning, and so is a retired one.
- A value of the wrong type, and most values out of range, are refused with a warning and the default kept. Some are moved to the nearest allowed value instead.
- A few mistakes stop the file from loading, so that nothing starts: a contradiction, or a security setting that cannot be read. The entry of each such setting says so.
- An environment variable that overrides a setting wins over the file. [Environment variables](../environment-variables.md) lists them.
- A change takes effect when the services restart.

`istota apply` and the Configuration page refuse a change with a value that the load would discard. `istota apply -f PLAN --check` reports the problems of a plan without changing anything.

## Credentials

A credential of the install itself may be in this file. On the stack each is a file under `/srv/app/istota/secrets/` instead, which wins over the value here ([credential files](../stack.md#credential-files)). Credentials of a user are never in this file. They are stored encrypted in the database ([credentials](../credentials.md)).

## The admins file

Admins are listed in a file of their own, one user id per line. A line that starts with `#` is a comment.

| Install | Path |
|---|---|
| The stack | `/srv/app/istota/config/admins` on the VM, `/data/config/admins` in the containers. `istota setup` creates it with the first admin |
| Elsewhere | The path in `ISTOTA_ADMINS_FILE`, or `/etc/istota/admins` |

When the file is missing or empty, the only user of an install is an admin. With two or more users nobody is, and `istota doctor` fails `security.admins`. The admin pages of the web app are closed to everyone until the file names someone.

The file is read when Istota starts. On the stack it is changed on the [Configuration page](../config-editor.md) or [on the machine](../../how-to/operate/manage-users.md#from-the-machine).

### What an admin can do

| | An admin | Another user |
|---|---|---|
| Web app | The Admin pages too | Their own pages |
| Skills | `tasks` and `assignment` too | Not these |
| `developer`, `gitea` and `code_review` skills | Yes, where the install has them on | With the permission `develop` |
| Mail to the bot's address that [belongs to nobody](../messaging/email.md#which-user-a-mail-belongs-to) | Can read it | Cannot |
| Subtasks | A task can start others | Dropped |
| `CRON.md` and `HEARTBEAT.md` | Shell commands, and checks of a web address too | [Refused](../sandbox.md#checks-only-admins-may-schedule) |
| Brain and provider of a room or job | Can choose from what the operator allows | Cannot |
| Tasks of others | Can look at, stop and retry them by number | Only their own |
| Files in Nextcloud, through the skill | Any path of the bot's account, and its trash | Their own folder |
| Repositories, and [Git accounts](../../how-to/connect/connect-a-git-account.md), where the developer skill is on | Their own | Their own, with the permission `develop` |

No task of either kind can open a database, and an admin's task does not see another user's folder in its sandbox.

## Tables

| Page | Tables |
|---|---|
| [Core](core.md) | [Top-level settings](core.md#top-level-settings), [`[logging]`](core.md#logging), [`[site]`](core.md#site), [`[web]`](core.md#web), [`[web.chat]`](core.md#webchat), [`[web.map]`](core.md#webmap), [`[web.workspace]`](core.md#webworkspace), [`[i18n]`](core.md#i18n), [`[relics]`](core.md#relics), [`[private_hosts]`](core.md#private_hosts), [`[browser]`](core.md#browser), [`[vpn]`](core.md#vpn), [`[caldav]`](core.md#caldav), [`[experimental]`](core.md#experimental) |
| [Messaging](messaging.md) | [`[talk]`](messaging.md#talk), [`[talk.signaling]`](messaging.md#talksignaling), [`[email]`](messaging.md#email), [`[email.alias]`](messaging.md#emailalias), [`[mail_accounts]`](messaging.md#mail_accounts), [`[sms]`](messaging.md#sms), [`[sms.twilio]`](messaging.md#smstwilio), [`[sms.telnyx]`](messaging.md#smstelnyx), [`[whatsapp]`](messaging.md#whatsapp), [`[whatsapp.cloud]`](messaging.md#whatsappcloud), [`[whatsapp.cloud.proactive_template]`](messaging.md#whatsappcloudproactive_template), [`[whatsapp.baileys]`](messaging.md#whatsappbaileys), [`[conversation]`](messaging.md#conversation), [`[speech_gate]`](messaging.md#speech_gate), [`[speech_gate.ack_reactions]`](messaging.md#speech_gateack_reactions), [`[push]`](messaging.md#push), [`[secret_links]`](messaging.md#secret_links) |
| [Scheduler](scheduler.md) | [`[scheduler]`](scheduler.md#scheduler), [`[assignments]`](scheduler.md#assignments), [`[traffic]`](scheduler.md#traffic), [`[briefings]`](scheduler.md#briefings), [`[[briefings.shared_blocks]]`](scheduler.md#briefingsshared_blocks), [`[[default_briefings]]`](scheduler.md#default_briefings) |
| [Security](security.md) | [`[security]`](security.md#security), [`[security.skill_proxy_timeouts]`](security.md#securityskill_proxy_timeouts), [`[security.network]`](security.md#securitynetwork), [`[security.outbound]`](security.md#securityoutbound), [`[security.credential_broker]`](security.md#securitycredential_broker) |
| [Models and brain](models-and-brain.md) | [`[brain]`](models-and-brain.md#brain), [`[brain.source_type_overrides]`](models-and-brain.md#brainsource_type_overrides), [`[brain.claude_code]`](models-and-brain.md#brainclaude_code), [`[brain.native]`](models-and-brain.md#brainnative), [`[brain.native.web_fetch]`](models-and-brain.md#brainnativeweb_fetch), [`[brain.native.session_log]`](models-and-brain.md#brainnativesession_log), [`[models]`](models-and-brain.md#models), [`[models.aliases]`](models-and-brain.md#modelsaliases), [`[models.overrides]`](models-and-brain.md#modelsoverrides), [`[providers.<id>]`](models-and-brain.md#providersid) |
| [Memory and skills](memory-and-skills.md) | [`[sleep_cycle]`](memory-and-skills.md#sleep_cycle), [`[channel_sleep_cycle]`](memory-and-skills.md#channel_sleep_cycle), [`[memory_search]`](memory-and-skills.md#memory_search), [`[transcription]`](memory-and-skills.md#transcription), [`[playbooks]`](memory-and-skills.md#playbooks) |
| [Integrations](integrations.md) | [`[nextcloud]`](integrations.md#nextcloud), [`[nextcloud.sharing]`](integrations.md#nextcloudsharing), [`[google_workspace]`](integrations.md#google_workspace), [`[sharing]`](integrations.md#sharing), [`[sharing.ocm]`](integrations.md#sharingocm), [`[wordpress]`](integrations.md#wordpress), [`[servarr]`](integrations.md#servarr), [`[servarr.apps.<app>]`](integrations.md#servarrappsapp), [`[servarr.defaults.<app>]`](integrations.md#servarrdefaultsapp), [`[developer]`](integrations.md#developer), [`[developer.review]`](integrations.md#developerreview), [`[developer.container]`](integrations.md#developercontainer), [`[devbox]`](integrations.md#devbox) |
| [Modules and users](modules-and-users.md) | [`[location]`](modules-and-users.md#location), [`[health]`](modules-and-users.md#health), [`[feeds]`](modules-and-users.md#feeds), [`[money]`](modules-and-users.md#money), [`[users.<id>]`](modules-and-users.md#usersid) |

## Used by

- [How to manage the stack](../../how-to/operate/manage-the-stack.md)
- [How to change the configuration from the web](../../how-to/operate/change-configuration-from-the-web.md)
- [How to keep the settings in a file](../../how-to/operate/apply-and-snapshot-settings.md)
