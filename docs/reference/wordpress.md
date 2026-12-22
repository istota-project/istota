---
sidebar_label: WordPress
---

# WordPress

The `wordpress` skill reads, writes and administers WordPress sites over the site's own REST API, as one WordPress user. It covers posts, pages and custom types, fields of Advanced Custom Fields or Secure Custom Fields (ACF below), terms, media, users, settings, plugins and other REST routes.

## Sites

Each site is a [credential](credentials.md) of the user, with the name `wordpress_<site>`.

| Field | Holds |
|---|---|
| Site | The HTTPS address, with the folder if WordPress is in one |
| Username | The WordPress login |
| Secret | An application password |
| Also used on | In a network with subdomains, the host of each other site |

`--site blog` means `wordpress_blog`. With one such credential it can be left out. The password goes only to the hosts of the credential. A site at a private address needs a `wordpress` grant in [`[private_hosts]`](configuration/core.md#private_hosts). A redirect is not followed.

`istota-skill wordpress sites` lists the sites without reading a password. One task's use of a site counts once against [`vault_fetch_limit_per_task`](configuration/security.md).

## Commands

| Command | |
|---|---|
| `sites` | The sites of the user |
| `describe` | Types, taxonomies, the login's rights, fields. Kept for an hour. `--refresh` asks again |
| `list`, `get` | Posts of any type |
| `create`, `update`, `publish`, `delete` | The same |
| `terms` | `list`, `create` |
| `media` | `list`, `upload`, `update`. A file up to `[wordpress] max_upload_mb` (25) |
| `users` | `list`, `get`, `create`, `update` |
| `settings` | `get`, `update` |
| `plugins` | `list`, `activate`, `deactivate`, `install` from WordPress.org |
| `rest` | Any other route of the site |
| `abilities` | `list`, `run`. WordPress 6.9 and later |
| `options`, `fields`, `network` | With the [connector plugin](#the-connector-plugin) |

The bot runs these itself, as `istota-skill wordpress <command>`. `--help` shows the options of each.

## What asks first

Without `--confirmed` these are refused, and the answer says what would happen, for example `would publish "Weekly update" (post #42) on blog`. The bot is told to add `--confirmed` only after the user agreed. Istota cannot check that it did.

| Action | Asks |
|---|---|
| Create a post, always as draft or pending. Change a draft or a pending post | No |
| Publish, schedule or make private | Yes |
| Change any other post: published, scheduled, private, in the trash, or in a status that a plugin added | Yes |
| Move a draft or a pending post to the trash | No |
| Move any other post to the trash | Yes |
| Delete a post for good | Yes |
| Upload media | No |
| Change the title, caption or alt text of media | Yes |
| Create a term | Yes |
| Create or change a user | Yes |
| Change site settings | Yes |
| Install, activate or deactivate a plugin | Yes |
| `rest` with any method but `GET` | Yes |
| Run an ability that the site does not mark read-only | Yes |
| Write an options page | Yes |
| `fields edit` on a draft or a pending post | Only when rows would be lost, or somebody has the post open |
| `fields edit` on anything else | Yes |

Before a post is deleted, it is read. One that cannot be read is not deleted, and one that is in the trash already is refused unless it is deleted for good. In a scheduled job nobody is there to agree, so its instructions have to stay with what asks for nothing.

## Refused in any case

- Changing field groups, post types and the like through an ability of ACF (`definition_edit_refused`).
- Anything about application passwords, and through `rest` the deletion of users and plugins.
- Updates of WordPress, sites and super admins of a network, search and replace, database import and export. They need WordPress itself.

## How a change is made

- A new item, an upload, a deletion, an installation and a `rest` call are sent once. If the connection breaks after that, the answer is `outcome_unknown`, with a command that looks whether it arrived.
- After a change, the post is read again. The answer names what WordPress left out or changed.
- `update` and `options update` replace a field as a whole. `fields edit` changes single rows and values.
- In a field's value, `{"$upload": "path"}` uploads a file of the user and puts its id there.
- A new user gets a password that nobody knows and no mail. They sign in after "Lost your password?".

## Networks

One credential serves a whole network. `--blog SLUG`, or `--blog HOST` with subdomains, names the site. One that does not exist is refused with `unknown_blog`. `plugins activate --network` is for a network only (`unsupported_on_multisite` when the site refuses it).

## The connector plugin

[Installed by hand](../how-to/connect/connect-wordpress.md#add-options-pages-and-field-editing). It needs WordPress 6.9, has no settings and stores nothing. Only fields in groups with "Show in REST API" can be used.

| Command | Right needed in WordPress |
|---|---|
| `options get`, `options update` | `manage_options`, and that of the page |
| `network sites` | `manage_sites` on the main site |
| `fields get`, `fields edit` | `edit_post` for the post, or that of the options page |

`connector_missing` means that it is not installed or not active, `connector_outdated` that it is older than 0.2.0.

`fields get` gives a token for each field, and with `--path`, such as `blocks/0/items`, a part of it. `fields edit` takes `--set`, `--insert`, `--remove` and `--move` in the order given, needs the token, and sends only what changes. If somebody saved the field in between, it is refused with `stale_value` and nothing is written. Required fields that stay empty are listed in `missing_required`.

## Where it can be used

The credential decides which rooms may use the site, and whether scheduled jobs may. A guest's request and a task nobody asked for in a shared room cannot. A [limited job](sandbox.md#what-each-task-may-reach) needs its owner's approval of `skill:wordpress`. Texts from the site reach the bot marked as untrusted.

## Used by

- [How to connect a WordPress site](../how-to/connect/connect-wordpress.md)
