---
sidebar_label: "Money: transactions"
---

# Money: transactions

How a bank's transactions get into the [ledgers](money.md): the files that can be imported, the rules that sort them, splits, the review queue and Monarch Money. The pages are Money > Transactions, with Import and Review beside the list, and Money settings.

An imported transaction is stored once. It is classified once, and then booked in every ledger that takes it, each time with that ledger's accounts.

## Files that can be imported

| File | How it is read |
|---|---|
| Fidelity Full View | The CSV export from its Spending page. Read as it is |
| Standard CSV | The [columns below](#the-standard-csv). Read as it is |
| OFX, QFX | Read by code. The account is suggested from the bank's name and the last four digits of its number |
| Another CSV or TSV, and the first sheet of an XLSX | Read with a layout, which says which column holds what. A model writes the layout the first time a header is seen, from the header and a sample of rows. Code then reads the amounts and dates. The layout is saved when you continue, and the next file with that header needs no model |
| PDF with a text layer | Read by a model, page by page. A row is kept only when its amount is printed on that page. The opening and closing balance are checked against the rows when the file has them |

A scanned PDF is refused. What is sent to the model provider, and how the operator turns that off, is in [`[money]`](../configuration/modules-and-users.md#money). The command line and the bot's own import command call no model: they take the first three, and a CSV or XLSX whose layout is saved. The bot can read any other statement in chat and write a standard CSV from it.

### The standard CSV

UTF-8, with commas, and a header in the first line. The names of the columns may be in any case and any order.

| Column | Required | Content |
|---|---|---|
| `date` | yes | `YYYY-MM-DD` |
| `amount` | yes | A decimal with a point, at most two places, no thousands separator and no currency sign. **Negative is money that leaves the account**, such as a card purchase. Positive is money that arrives, such as a deposit, a refund or a payment to the card |
| `description` | yes | The text of the statement, on one line |
| `account` | yes | The name of the account. Another spelling makes another account |
| `payee` | no | The shop's name. Empty is the description |
| `category` | no | The statement's own category |
| `subcategory` | no | Its subcategory |
| `type` | no | Its type, such as `debit` or `check` |
| `notes` | no | A note |
| `currency` | no | An ISO code, such as `PLN`. Empty is the import account's currency, or `USD`. A symbol is refused |
| `reference` | no | The statement's number for the row |
| `posted_date` | no | `YYYY-MM-DD` |

```csv
date,amount,description,account,payee
2026-11-03,-4.50,EXAMPLE COFFEE 123,Example Card 4821,Example Coffee
2026-11-05,-1210.00,"EXAMPLE FURNITURE, INC",Example Card 4821,
2026-11-20,250.00,PAYMENT THANK YOU,Example Card 4821,
```

Any other column is ignored, and the preview names it. A row that cannot be read is listed with its line and column and left out, and the others are imported. A file whose first row has another date or amount format is refused as a whole.

## The preview

| Count | Meaning |
|---|---|
| New | Will be stored and booked |
| Already imported | Stored before. Left out |
| Before start date | Dated before the account's "Starts on". Left out |
| Possible duplicates | Stored, and booked only after you decide |
| Unmapped accounts | Accounts that no ledger account is set for yet |
| Parse errors | Rows that could not be read. Left out |

Two equal purchases on one day in one file are two transactions. A possible duplicate has the account and the amount of a stored transaction within three days, or of one from another source that books to the same account in the ledger.

## Import accounts

An import account connects the name an account has in a file, or at Monarch, to an account in each ledger. Money settings > Ledgers > Import accounts lists them.

| Field | Effect |
|---|---|
| Source, Source account | Which name it stands for |
| Account in a ledger | What the other side of each entry is booked to |
| Starts on, Ends on | Rows before the start, and on or after the end, are not imported |
| Replaces | Ends another import account on this one's start date, so that one card is not imported twice from two sources |
| Currency | For a standard CSV account: every row must be in it. Another is refused |
| Tag every row | Writes a rule that adds the tags |
| Import this account's rows | Off: its rows are left out |

Two sources that map to one account over the same dates give the notice "Overlapping sources". It is a notice only, and the transactions may be there twice.

## What a ledger takes

| Setting on the ledger's page | Effect |
|---|---|
| Takes | Everything, only transactions with one tag, or nothing. With nothing set, the first ledger takes everything |
| Default contra account | The other side when the import account names none for this ledger |
| Hold classifier tags | On unless changed. A transaction that comes into this ledger only by a tag which the model proposed waits for your Accept |
| Books from | Rows dated before it are not booked here. Recent ones wait in Review, and older ones are left out. What is booked already stays |

An account that the ledger allows only some currencies for, in its `open` line, holds a row in another one. It waits in Review under "Held for a ledger", which names the account and the currency.

## Rules

Every import uses one list of rules. Money settings > Transactions holds them. A rule has conditions, which must all match, and actions.

| Condition | Compares | How |
|---|---|---|
| `description` | The text of the statement | `exact`, `iexact` (any case), `contains`, `starts_with` |
| `payee` | The shop's name in the source | The same |
| `category` | The source's category | The same |
| `subcategory` | The source's subcategory | The same |
| `type` | The source's type | `exact`, `iexact` |
| `account` | The source's account | As for `description` |
| `notes` | The source's note | The same |
| `tag` | The source's tags | The same |
| `amount` | The size, without the sign | `eq`, `gt`, `gte`, `lt`, `lte`, `between` |
| `direction` | Which way the money goes | `is`, with `debit` or `credit` |
| `ledger_account` | The account it books against in the ledger that takes everything | As for `description` |

| Action | Effect |
|---|---|
| `rename` | Sets the payee |
| `category` | Sets the category |
| `tags` | Adds tags |
| `notes` | Sets the text of the entry |
| `skip` | Books it nowhere, or not in one ledger |
| `book` | Books to an exact account, in one ledger or all. It wins over the category |
| `split` | [Splits](#splits) the amount |

The rule with the lower priority goes first. It is 100 unless changed, from 0 to 9999. For each of payee, category, note, split, and each ledger's accounts, the first rule that matches decides. Tags add up from all rules that match. A `skip` everywhere ends it.

**A rule is firm or a suggestion.** What a firm rule sets is final. The classifier may replace what a suggestion set. The rules that come with Istota match only on the source's category, and all are suggestions. A split is always firm.

A changed rule holds for the next import. It does not change what is booked, unless you [apply it](../../how-to/records/categorise-transactions-with-rules.md#change-what-is-already-booked).

### Categories and tags

A category has a name, an optional group, a kind (`expense`, `income` or `transfer`), and an account, which can differ for each ledger. Without a category, a transaction goes to `Expenses:Uncategorized` when money leaves and to `Income:Uncategorized` when it arrives, with the source's category as a last part if it has one. A category of Monarch has a kind of its own, which counts before the direction. A refund in an expense category is then a negative expense, and one in a transfer category goes to `Equity:Transfers:Uncategorized`.

**Money that arrives on a card or a loan is booked as income too, until a rule or you say that it is a transfer.** A card payment is such a case.

A category or tag that a rule uses cannot be deleted, only archived. A renamed tag is renamed in the rules and in the entries that the import wrote. Entries that you edited by hand keep the old name.

### The classifier

With `[money] classifier` on, a model then looks at each transaction that no rule of yours settled. It proposes a category, tags and a payee, only where no firm rule set one. It learns from the transactions that you classified. The list of what is sent is in [`[money]`](../configuration/modules-and-users.md#money). With it off, an import is complete with the rules alone.

## Splits

| Rule | |
|---|---|
| Parts | 2 to 10 |
| Size | A percentage of the whole, a fixed amount, or the rest. Exactly one part is the rest |
| Rounding | A percentage is rounded down to the cent, and the rest takes the difference |
| Each part may have | A category, tags, and ledgers to stay out of. Else it is as the transaction |

A ledger books the parts it takes, as one entry. An entry for less than the whole carries the full amount as `full-amount`. A part that comes to 0.00 is dropped.

A split whose fixed amounts are larger than the transaction does not fit. You cannot save one. When a rule makes one, or Monarch changes the amount later, the transaction waits under "Split does not fit", and its entries stay as they were.

Only imported transactions can be split, not ones typed into the ledger or booked by the older Monarch sync.

## The review queue

Money > Transactions > Review lists what needs a look. The names in the second column are those of the command line.

| Heading | Flag | Why |
|---|---|---|
| Possible duplicates, Replaced by Monarch | `possible_duplicate` | It is close to a stored one, or Monarch gave a transaction a new number. Not booked until you decide |
| Unmapped account | `unmapped_account` | Its account has no ledger account. Not booked |
| Split does not fit | `split_unfit` | See above |
| Changed in Monarch | `source_changed` | Monarch changed one that you had classified or edited |
| Missing from Monarch | `source_missing` | Two syncs in a row did not find it. It stays until you remove it |
| Held for a ledger | `held` | A ledger waits: for a tag of the classifier, a date before "Books from", or a currency |
| Classifier unsure | `model_unsure` | The model was not confident |
| Uncategorized | `uncategorized` | Nothing gave it a category. It is booked |
| Classified by the classifier | `model` | The model changed it. It is booked |
| Edited in the ledger | `diverged` | Its entry was changed or deleted by hand |

A transaction that you classify is yours from then on. Rules, the classifier and Monarch leave it alone.

| Action | Undone with |
|---|---|
| Accept | It only confirms, and books what was held. Change it with Change category… |
| Change category… | Reset to rules, which sorts it again by the rules |
| Reset the ledger entry | Nothing. **Your edit in the ledger is lost** |
| Discard, it is a duplicate; Remove it everywhere | Its entries leave the ledgers, and it stays stored without being booked. The page no longer lists it. Ask the bot to reset that transaction to the rules, and it is sorted and booked again |
| Leave out of a ledger | Book into, for that ledger |

## Monarch Money

The bot reads Monarch and writes nothing back to it. A sync runs once a day at 8:00 in your time zone, and reads the last 30 days again each time.

| In Monarch | In Istota |
|---|---|
| A new transaction | Stored, classified and booked. One on an account that is not mapped waits in Review |
| A changed one | Its entries change too, unless you classified it, edited the entry, or the older sync booked it. Then it waits in Review |
| A deleted one | Waits in Review after two syncs. Nothing is removed by itself |
| A pending one | Left out until it is posted |
| A split one | The whole shows as missing, and the parts as new. Remove the whole |

A sync that the bot runs lists the transactions it stored or booked again, each with its account and where it stands in each ledger: 50 at most, with a count of the rest. The older sync below has no such list. The bot reads all of an import or a sync, 50 rows at a time, or up to 500 with `--limit`, with:

```bash
istota-skill money import-batch show BATCH --rows --offset 50
```

A sync cannot be undone as an import can, since the next one would store the same transactions again.

**The older sync.** Installs that synced Monarch before the store existed use profiles, which each write to one ledger. They keep working. [Moving Monarch into the store](../../how-to/records/sync-with-monarch.md#move-an-older-install-to-the-store) is one way, and there is no switch back.

The sign-in is two cookies of Monarch, held as a [credential](../credentials.md#services-a-user-connects). When Monarch no longer accepts them, the sync fails and Money settings, Connections says "Reconnect needed" until you sign in again.

## Undoing an import

An import of a file can be undone, on the web or by asking the bot. It takes its entries out of every ledger and its rows out of the store. These stay, and are listed:

- transactions you classified yourself
- transactions whose entry you changed or deleted by hand
- transactions booked in a ledger whose file is gone

An `open` line that the import wrote goes with it once nothing uses the account. The rules, categories, import accounts and saved layout stay. An undo that was cut short is finished by undoing again.

## The Transactions page

The page opens on all years, newest first. Select a year to see only that one.

Without an account selected, the page lists income and expenses. An entry that only moves money between your own accounts is hidden until "Show transfers in Transactions" is on, for each ledger. With it on, such an entry is one row. Reports and the tax estimate do not use this setting.

Edit transaction, on an imported one, changes its classification in every ledger. Edit ledger entry… changes one entry by hand, and the import then leaves it alone.

## Used by

- [How to import bank transactions](../../how-to/records/import-bank-transactions.md)
- [How to categorise transactions with rules](../../how-to/records/categorise-transactions-with-rules.md)
- [How to sync with Monarch](../../how-to/records/sync-with-monarch.md)
