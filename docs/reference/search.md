---
sidebar_label: Search
---

# Search

The search dialog of the web app: what it covers and how it matches. The bot's own search with `!search` is a [chat command](commands.md) and works in another way.

It opens with the magnifier in the bar, with Cmd+K or Ctrl+K, or with `/` outside a text field.

## Sources

| Source | Content | A result opens |
|---|---|---|
| Chats | Messages in rooms you are in, also other people's and those in rooms you [archived](web-chat.md#archived-rooms) | The room at the message |
| Rooms | Their names | The room |
| Memory | `USER.md`, memory files, rooms' notes and playbooks | The file, or the room |
| Facts | What the bot holds to be true now | Nothing. The fact is in the result |
| Relics | Titles, and the names the bot gave them. Those that somebody shared with you too, by the title of the version you get. Not what a relic shows or what is saved in it | The relic |
| Briefings | Subjects and texts of past ones | The briefing |
| Feeds | Titles, authors and texts | The entry |
| Health | Your documents, lab reports and values, visits, diagnoses, immunizations and medications. Not the general explanations | The record |
| Location | Names, categories and notes of saved places | The place on the map |
| Transactions | Payees and notes of income and expenses in your default ledger. Transfers only when the ledger [shows them](modules/money-transactions.md#the-transactions-page) | The transactions of that account and year |

Relics are there unless they are [turned off](configuration/core.md#relics), and the sources from Briefings down when you use that module. Transactions are searched only when you ask for them.

A result from a room you archived is marked "archived", in Chats, in Rooms, and in Memory for the room's notes.

Not searched: files of the workspace and their names, rooms the bot is no longer in, email threads that are not in your list of rooms, and [incognito rooms](web-chat.md#incognito-rooms).

## Matching

| Source | How a word matches |
|---|---|
| Chats, Feeds | From the beginning of a word. Phrases in quotes |
| Memory | From the beginning of a word. Words in quotes are searched one by one |
| Transactions | As the filter on the Transactions page: anywhere in the payee or description, or `#tag` |
| Others | Anywhere in the text |

- All words have to match. If nothing does, all sources but Transactions show partial matches and say so.
- Chats, Feeds and Memory ignore common accents: `cafe` finds `café`. Location and Relics do too, also for letters such as `ł` and `ß`. The others do not, and tell `É` from `é`.
- Text in Chinese, Japanese or Korean without spaces counts as one word in Chats, Feeds and Memory.
- In Location, a place whose name matches comes before one that matches by category or note, and the exact name first.
- A transaction with several lines can appear more than once.
- Meaning is not compared, only text.

## Limits

| | |
|---|---|
| Query | 2 to 200 characters, 8 words |
| Results | 5 from each source, 20 at a time from a chosen one |
| Time | 1.5 or 2 seconds for each source, 8 for Transactions. One that fails shows "Couldn't search", and the others still answer |
| Jump to a message | At most 2,000 messages back |
| Recent searches | 8, in this browser, for each user of it. Only those whose result you opened |

There are no settings. Results are what you may read at that moment: whoever leaves a room no longer finds its messages.

## Used by

- [How to search messages and records](../how-to/chat/search.md)
