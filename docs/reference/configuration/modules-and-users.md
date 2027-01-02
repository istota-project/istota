---
sidebar_label: Modules and users
---

# Module and user settings

Settings of the modules (money, location, health, feeds) for the whole install, and the table that seeds a user. What a user sets for themselves in a module is stored in that module's database and is not in this file. [`config.toml`](index.md) lists every table.

Every module is on for every user. `disabled_modules` in [`[users.<id>]`](#usersid) turns one off.

## `[location]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Accept location points from phones |
| `accuracy_threshold_m` | `100.0` | A point less accurate than this many metres is stored and shown on the map, and is not used for places, visits, location sharing or the time zone |
| `visit_exit_minutes` | `5.0` | Minutes away from a place before a visit ends |
| `reconcile_enabled` | `true` | Work out past visits again from the stored points |
| `reconcile_lookback_hours` | `6.0` | How much of the past one such pass covers |
| `reconcile_buffer_minutes` | `10.0` | The newest minutes that it leaves alone, so that a visit in progress is not rewritten |
| `reconcile_grace_minutes` | `10.0` | Minutes at no known place before it ends a visit. A gap without points does not end one |
| `reconcile_min_pings` | `3` | Fewest points in a visit it finds |
| `reconcile_min_dwell_sec` | `60` | Shortest visit it finds, in seconds |
| `webhooks_port` | `8765` | Not read by anything. The web app serves the webhooks |

How long points and looked-up addresses are kept is `location_ping_retention_days` in [`[scheduler]`](scheduler.md#retention). The map's background is [`[web.map]`](core.md#webmap).

## `[health]`

| Setting | Default | Description |
|---|---|---|
| `max_document_bytes` | `26214400` | Largest health upload (25 MiB): stored documents, lab reports, and imports of visits, vaccinations and lab results. `0` is unlimited |

## `[feeds]`

This table has no settings. A feed on a private, loopback or reserved address is a `feeds` grant in [`[private_hosts]`](core.md#private_hosts). See [feeds](../modules/feeds.md).

## `[money]`

See [money](../modules/money.md). Ledgers are the `*.beancount` files at the top of `money/ledgers/` in the user's bot folder. Monarch's sign-in is a [credential](../credentials.md) of the user, with the keys `session_id` and `csrftoken`. The user signs in under Money settings, Connections, which stores both. Where Monarch blocks a sign-in from the server, take them from a browser that is signed in to Monarch, where they are the cookies of `https://api.monarch.com`. **They are as good as the password for the Monarch account.**

```bash
istota secret ensure --user alice --service monarch --key session_id --value …
istota secret ensure --user alice --service monarch --key csrftoken --value …
```

| Setting | Default | Description |
|---|---|---|
| `classifier` | `true` | Have a model refine the category, tags and payee of imported transactions that no rule of the user's settled. It sends each one's description, amount, date, source category and account label, with the user's category and tag names and up to 30 earlier examples, to the provider chat uses. It sends no account numbers or ledger account names. Off: rules alone classify, and nothing is sent |
| `classifier_model` | `"classifier"` | Alias or model for that |
| `classifier_timeout_seconds` | `60.0` | Seconds one call may take |
| `classifier_max_rows` | `400` | Transactions sent in one run. The rest wait for the next |
| `statement_conversion` | `true` | Have a model convert a statement that no parser or saved layout reads. For a CSV or TSV it sends the first 20 lines and up to 30 sample rows, each cell cut to 80 characters; the answer describes the columns, and code reads the rows. For a PDF it sends the text of every page, with every description, amount, balance and printed account number, and keeps only rows whose amounts are printed on their page. Off: only standard CSV, OFX and files with a saved layout convert, and nothing is sent |
| `statement_model` | `"general"` | Alias or model for that |
| `statement_timeout_seconds` | `120.0` | Seconds one call may take |
| `statement_max_pages` | `30` | Longest PDF statement accepted, in pages |
| `autoclass_lookup` | `true` | Look up a newly imported stock symbol at a third-party quote service. The request shows that service which symbol you hold, and does not go through the task sandbox's allowlist. Off: the symbol is classified from its description alone |
| `fx_sources` | `["ECB", "NBP"]` | Where the daily money job gets exchange rates, [below](#exchange-rates). An unknown name is dropped. Empty turns every request off, also when an invoice is issued |

### Exchange rates

| Source | Rates | Address |
|---|---|---|
| `"ECB"` | The European Central Bank's reference rates per euro, in one file | `www.ecb.europa.eu` |
| `"NBP"` | The National Bank of Poland's table A mid rates in PLN. The request names a currency and dates | `api.nbp.pl` |

Rates are fetched for a user whose ledger holds, or imports, a currency other than its operating currency. The daemon fetches them, outside the task sandbox's allowlist. With both sources, a user's ledgers take the ECB's rates, or NBP's when one converts into złoty or holds a currency that only NBP has (UAH, CLP, XDR). For an entity with jurisdiction `PL`, NBP's rates are fetched each day for the currencies its clients are billed in, while `"NBP"` is named. Issuing its invoice in another currency asks NBP for a rate that is not stored. **Without `"NBP"` nothing is requested, and such an invoice is refused unless its rate is already stored.** Rates are stored as published, as `price` directives in `fx-prices.beancount` beside the ledgers, which each ledger includes.

## `[users.<id>]`

A user, by id. `istota setup` writes one for the first admin. The table seeds a user who is not in the database yet. After that the database wins, except for `resources` and `vault_path`, and a change here has no effect. [How to manage users](../../how-to/operate/manage-users.md) says how to change them.

| Setting | Default | Description |
|---|---|---|
| `display_name` | the user id | Name used in prompts |
| `full_name` | `""` | The name on [mail written as the user](../messaging/email.md#what-a-recipient-sees), and used nowhere else. Empty is `display_name` |
| `email_addresses` | `[]` | The user's own addresses. Mail from them is the user's. If empty, the address of the user's Nextcloud account [may be saved](../messaging/email.md#which-user-a-mail-belongs-to) when the user is added to the database |
| `sms_phone_number` | `""` | The user's phone, in E.164 form. A message from it can start tasks as this user |
| `timezone` | `""` | Time zone name. Empty is read as UTC |
| `timezone_follow_location` | `false` | Change the time zone when the user travels, by their location |
| `log_channel` | `""` | Talk room for detailed logs of tasks |
| `alerts_channel` | `""` | Talk room for confirmations and security alerts |
| `default_destination` | `"talk"` | Where results go when nothing else says: `talk`, `email`, `sms`, `ntfy`, `web`, `surface:channel`, or several with commas |
| `routing` | `{}` | The same per purpose: `reply`, `alert`, `log`, `briefing`, `notification` |
| `max_foreground_workers` | `0` | Interactive tasks at once. `0` follows `[scheduler]` |
| `max_background_workers` | `0` | Background tasks at once. `0` follows `[scheduler]` |
| `disabled_skills` | `[]` | Skills switched off for this user |
| `disabled_modules` | `[]` | Modules switched off for this user |
| `trusted_email_senders` | `[]` | Address patterns. Their mail runs without asking, and mail to them is sent without approval unless the approval policy is `all` ([what trusting a sender means](../messaging/email.md#the-trusted-list)) |
| `quiet_email_senders` | `[]` | Address patterns. Their mail is filed and starts no task |
| `outbound_approval` | `""` | The user's [approval policy](messaging.md#approval-policies). Empty follows `[email] outbound_approval_default` |
| `answer_unknown_senders` | `""` | `on` or `off`. Empty follows `[email] answer_unknown_senders_default` |
| `correspondent_user_md` | `""` | `on` or `off`: whether `USER.md` is loaded when Istota answers somebody else's mail. Empty is on, unless the user answers unknown senders. For an [account nobody reads](../messaging/email.md#accounts-nobody-reads), empty is always on |
| `mail_model` | `""` | The [model for the user's mail](../messaging/email.md#the-model-for-mail), as `model` or `model:effort`. Empty is the model of the install |
| `correspondent_scopes` | `[]` | More skills that such a mail may reach, or `web` for the web tools. An invalid entry fails the load ([what someone else's mail can reach](../messaging/email.md#what-somebody-elses-mail-can-reach)) |
| `answers_to` | `""` | For an account nobody signs in to: who receives what it reports and may answer for it, `user:<user id>` or `group:<group id>`. Ignored for an admin. An invalid entry is ignored with a warning |
| `answers_to_room` | `""` | With a group in `answers_to`: the token of one of that group's own rooms, for notes about the account's mail |
| `send_from_own_address` | `false` | With `answers_to`: what the bot writes to others for the account leaves from [the account's own address](../messaging/email.md#what-a-recipient-sees), in its name. Needs `catchall_domain` and `send_as` under `[email]`, and has no effect without them |
| `external_turn_display` | `"collapsed"` | How a mail from outside shows in web chat: `full`, `collapsed` or `hidden` |
| `briefing_email_html` | `true` | Send briefings by mail as HTML as well as text |
| `show_nav_unread_badges` | `false` | Mark sections with unread items in the web app's navigation and on its dashboard |
| `chat_read_on_view` | `true` | Count messages seen in the All, Unread and Starred views as read |
| `push_chat_alerts` | `"alerts"` | What a chat message does on the user's phone: `alerts` pushes it, `badge` only counts it, `off` does neither |
| `push_preview` | `true` | Show the text of a message in the push |
| `push_inbox_categories` | `{}` | Notification categories, each `true` or `false` |
| `resources` | `[]` | Folders outside the workspace, as `[[users.<id>.resources]]` tables with `type`, `path`, `name` and `permissions` (`"read"` unless given). They are merged with the stored ones, and a stored one with the same type and path wins |
| `vault_path` | `""` | Retired. An old credential file, read once to import it |

`default_briefings` is retired and ignored with a warning. `[[users.<id>.briefings]]` is read once to import old personal briefings.

## Used by

- [How to manage users](../../how-to/operate/manage-users.md)
- [Money](../modules/money.md), [location](../modules/location.md) and [health](../modules/health.md)
