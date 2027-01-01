---
sidebar_label: Money
---

# Money

The money module keeps a user's accounts. It is on unless the operator or the user switches it off with `disabled_modules`. This page has the ledgers, the currencies, the portfolio and where it all is. The rest is on pages of its own:

| Page | Holds |
|---|---|
| [Transactions](money-transactions.md) | Imports, rules, splits, the review queue, Monarch |
| [Invoicing](money-invoicing.md) | Work, invoices, payments, Polish invoices |
| [Taxes](money-tax.md) | The US quarterly estimate |

The same data is on the Money pages, in chat with the bot, and in [`istota money`](../cli/istota.md#money) for the operator.

## Ledgers

A ledger is a Beancount file at the top of `money/ledgers/` in the user's bot folder, one `.beancount` file for each. `fx-prices.beancount` there is the file of exchange rates and not a ledger. A new user gets one ledger, `main`, in USD, with a small chart of accounts.

Money settings > Ledgers lists them. A ledger's name opens its page, where Save changes at the top saves all of it.

| What you can do | Rule |
|---|---|
| Add a ledger | With a name, a title, a currency (USD when blank) and an empty or a starter chart. The name cannot be changed afterwards |
| Move up, Move down | The first one is the default everywhere |
| Archive, Unarchive | It leaves the menus and "Use for tax calculations" is turned off. Its file stays. Refused while something uses it: imported transactions booked or held in it, a Monarch profile, payment detection, or when it is the only one |
| Delete | Not offered. The file can be deleted in the workspace like any other, **and nothing asks first** |
| Use for tax calculations | One ledger at most. [The estimate](money-tax.md#what-it-reads) reads that one |

### What a ledger may not contain

A ledger can be written by the bot, and is read outside the sandbox. So one that could run code or read other files is refused, with the reason:

- a plugin that is not Beancount's own
- the options `insert_pythonpath` and `documents`
- a configuration of `check_average_cost`, `check_commodity`, `commodity_attr` or `pedantic` that is not a plain value
- an `include` of a file outside the ledger's folder

A query takes `SELECT`, `BALANCES`, `JOURNAL` and `PRINT`.

### Renaming an account

The name of an account is in the ledger, and in the settings, rules, categories and import records as well. Changing it in the file alone makes the next import fail or book things twice. `rename-account` changes all of them together. Ask the bot, or use [the command](../cli/istota.md#ledgers-and-transactions). Both can show the counts first with `--dry-run`.

| Case | What happens |
|---|---|
| Subaccounts | Renamed too |
| The ledger would no longer be valid | The files are put back and nothing is changed |
| Another kind of account, such as an asset into an expense | Refused |
| The new name is in use | Refused without `--merge`. **After a merge the two cannot be told apart** |
| A setting for all ledgers names it, and another ledger still uses it | Refused without `--all-ledgers` |
| Patterns of the tax settings | Listed, and left for you to change |

## Currencies

A transaction has one currency, and its entry is booked in it. Nothing is converted at import, and no rate is written into an entry.

### Exchange rates

| | |
|---|---|
| Sources | The European Central Bank and the National Bank of Poland, as published. [`[money] fx_sources`](../configuration/modules-and-users.md#exchange-rates) names them |
| Which one a user's ledgers use | The ECB's, or the NBP's when a ledger is in złoty or holds a currency that only the NBP has |
| When | Once a day at 8:00 in the user's time zone, for the currencies that the ledgers hold and in which a Polish entity bills its clients |
| How far back | To the oldest entry in a foreign currency, at most 366 days |
| A rate that is stored | Never changed, also when the source corrects it later |
| A failed fetch | A notice in the bell. The next run tries those days again |
| A Polish invoice in another currency | Fetches the NBP's rate when it is issued, if it is not stored and `fx_sources` names the NBP |

The rates are written into `fx-prices.beancount`, and each ledger that needs them includes it. For two currencies that the source has no direct rate for, a rate is worked out from one table. When the source changes, converted totals can move slightly.

### Which day's rate

| Figure | Rate |
|---|---|
| Income and expenses in a report | Of each entry's own day, or the last one before it |
| Balances | Of the end of the year, or of today for the current year and for all years |
| Shares and funds | None. They count at what they cost, never at the market price |
| Income in the tax estimate | Of each entry's own day |
| A Polish invoice | [The last working day before](money-invoicing.md#the-exchange-rate) |

The reports in Money > Reports cover all years until you select one. They add up in the ledger's operating currency. **An amount without a rate is left out of the converted column and of the totals.** The note under the report lists it. In a ledger that sets no operating currency, only the currency that most accounts hold is counted, and the note lists the rest. The tax estimate gives an error instead and names the currency.

"Currency translation (unrealized)" on the balance sheet is what foreign balances have gained or lost since they were booked. It is worked out for the page and never booked. Gains and losses from an exchange are not booked either.

## Portfolio

Money > Portfolio shows what investments were on a day. It is apart from the ledgers and never writes to them. It gives no advice, and follows no market: **quantities, prices and values are those of the file you imported.**

| | |
|---|---|
| Files | Fidelity's Portfolio Positions export, or a history file of fina. At most 25 MiB on the web |
| Snapshot | One file is one snapshot, with the date that the file states. Without one it is the time of the import, marked as estimated |
| The same file again | Not stored a second time |
| Another file of the same day | The page asks: Replace, Keep both or Cancel |
| Deleting a snapshot | **Cannot be undone.** Import the file again |
| Unrealized P&L | From the cost basis in the file. An asterisk means that some accounts have none |

Accounts appear with the first import. Money settings > Portfolio gives each a group and a type, and can exclude it, which hides it from every chart and total and deletes nothing.

Each symbol has an asset class, a sub-class and a geography. The bundled list comes first. A new symbol is looked up at Yahoo Finance, unless `[money] autoclass_lookup` is off, and then judged by its description. **The lookup shows that service which symbol you hold.** What it sets is marked "auto" and never replaces your own choice. A changed class changes all past charts too.

## Where the data is

| What | Where | In the daily database backup |
|---|---|---|
| Ledgers, and the file of rates | The workspace, `money/ledgers/` | No |
| Invoice PDFs | The workspace, `money/invoices/generated/` | No |
| Imported transactions, rules, work, invoice records, tax settings, portfolio | `money.db` of the user, on the server's own disk | Yes. The last seven are kept unless changed |

The workspace is backed up with the rest of your files, by whatever backs those up. [Back up the stack](../../how-to/operate/back-up-the-stack.md) has both halves. Restore them from the same day. A ledger and a database of different days no longer match.

`istota money work export` and the download on Business > Work and Business > Invoices write the work log and the invoices. The CSV has one row for each work entry. The JSON has every invoice too, with voided ones.

## Who can read it

| Who asks | Reach |
|---|---|
| You | All of it, also in a shared room. **What the bot answers there, everybody in the room can read** |
| You, by SMS | None, unless you allow it, since [a text message can be forged](../messaging/sms.md) |
| Another member of a shared room | Their own money and not yours |
| A guest | None |
| Somebody who writes a mail that the bot answers for you | None, unless you allow it |

This holds where the [sandbox](../sandbox.md) runs. The bot does most changes without asking: there is no approval step for a booking, a rule, a classification or an invoice. Its instructions tell it to show you a preview before it imports a file, undoes an import, applies a rule or deletes a snapshot.

## Experimental commands

`money lots` and `money wash-sales` need the flags `money_tax` and `money_wash_sales`. See [experimental features](../experimental-features.md).

## Used by

- [How to track a portfolio](../../how-to/records/track-a-portfolio.md)
- [How to import bank transactions](../../how-to/records/import-bank-transactions.md)
- [About money](../../explanation/money.md)
