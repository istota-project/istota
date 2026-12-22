---
sidebar_label: Contacts
---

# Contacts

The `contacts` skill looks up and changes the contacts of the user who asked, in Nextcloud and Google together. Every result names its source and address book. Somebody who is in both appears twice.

## Sources

| Source | `--source` | What is used | Can be changed |
|---|---|---|---|
| Nextcloud | `nextcloud` | Address books that the user owns and shared with the bot's account. Not those of other users, the bot's own, or the system's | With a read and write share |
| Google Contacts | `google` | The connected account | With Contacts at read and write |
| Google's Other contacts | `google-other` | People Google collected by itself | No |

Other CardDAV servers cannot be connected. The user ID in Istota must be the owner's Nextcloud user name.

## Commands

```bash
istota-skill contacts books
istota-skill contacts search "Alice" [--limit 20] [--source nextcloud]
istota-skill contacts show ID
istota-skill contacts create --book BOOK --name "Alice Example" --email alice@example.com:work
istota-skill contacts update ID --etag ETAG --add-phone "+1 202 555 0100:cell"
istota-skill contacts delete ID --etag ETAG
```

The bot runs these itself. Book keys, ids and etags come from an earlier answer. Google's books are `google` and `google-other`. An id begins with `nc:`, `google:` or `google-other:`.

| Option | For |
|---|---|
| `--limit` | `search`. 20 by default, at most 100 |
| `--name`, `--given`, `--family`, `--nickname`, `--org`, `--title`, `--birthday`, `--note` | `create`, `update`. A birthday is `YYYY-MM-DD`, or `--birthday=--01-15` without the year |
| `--email`, `--phone` | `create`. Can be repeated. The kind follows a colon: `:home`, `:work`, `:cell` |
| `--add-email`, `--remove-email`, `--add-phone`, `--remove-phone` | `update` |
| `--clear-org`, `--clear-title`, `--clear-birthday`, `--clear-note` | `update` |

`update` leaves every field that it does not name as it was. Neither `update` nor `delete` asks for a confirmation. The bot is told to ask first for a deletion, and for a change to a contact that the user made.

With `--etag`, a contact that was changed since it was read is not written (`changed_since_read`). For a deletion in Google there is a short gap between the check and the deletion in which a change is lost.

## Search limits

| | Nextcloud | Google |
|---|---|---|
| Matches | Any part of a field. Digits of a phone number from four digits on | The beginning of words. No parts of a phone number |
| Results | Up to the limit | At most 30 from each source |
| Large books | Above 5,000 contacts or 20 MiB the server searches, and may miss numbers written differently. The book is named in `truncated_books` | |
| Time | | About five seconds longer |

Contacts that cannot be read are left out and counted in `skipped_cards`.

## Reasons

An answer can have `partial: true` and a list of `errors`. It then covers only the other sources.

| Reason | Meaning |
|---|---|
| `no_contact_source` | No address book is shared and Google is not connected for contacts |
| `not_found` | No such contact, or a book that the user has not shared |
| `read_only` | The book cannot be changed |
| `changed_since_read` | Somebody changed the contact. Read it again |
| `google_token_invalid`, `google_scope_insufficient` | Reconnect Google |
| `google_api_disabled` | The operator has to enable the People API |
| `lookup_limit` | An Other contact was not among the first 10,000 |
| `unreachable`, `response_too_large` | The server |

## Where it can be used

The user's own messages reach the contacts, in shared rooms too, where everyone sees the answer. A guest's request and a task nobody asked for in a shared room do not.

Istota keeps no copy of the address books. What a task read is in its record and its answer.

## Used by

- [How to connect your contacts](../how-to/connect/connect-contacts.md)
