---
sidebar_label: Money
---

# About money

Istota keeps accounts in text files that you own, and beside them a database with everything that is not a booking. This page explains why there are two, what happens to a transaction between the bank and the ledger, and how far you can trust the figures at the end.

## A ledger is a file

Your accounts are Beancount files in your workspace. Beancount is a program of its own with its own format, in which each entry says where money came from and where it went, and the two sides cancel out. A coffee is minus five on the card and plus five under food.

You can open the file in an editor, keep it in version control, and read it with other tools. If you stop using Istota, you still have your books. The price is that anybody who can write in the folder can change the books: you, the bot, and whoever you share the folder with.

You can have several. A common pair is one ledger for the household and one for a business. They are apart, and one transaction may be in both.

## Between the bank and the ledger

A bank statement does not say what you need. It has a text such as "EXAMPLE MKT 0042" and one amount. It does not know whether that was groceries, whether half was for the business, or that the same payment comes again in next week's file.

So a transaction does not go straight into a ledger. It is first kept in a store, with what the bank said, unchanged. Istota adds what it means: a shop, a category, tags, perhaps a split. Only then an entry is written into each ledger that takes it, in that ledger's own accounts.

This is why several things work:

- The same file twice does no harm, since the store knows the transaction.
- A corrected category changes the entries in all ledgers at once.
- An import can be taken back, since it is known which entries it wrote.
- Half a phone bill can be in the business ledger and the whole in the household one.

What you type into the ledger yourself, or change there by hand, is outside of this. Istota leaves an entry alone once you edited it. It then cannot correct it for you either.

## Who decides the category

Three can: a rule, the model, and you.

A rule is certain and simple. The same shop gets the same category each time, for free, and nothing leaves the server. The model handles what no rule knows. It sees the text and the amount of the transaction at the provider you use, and it can be wrong. What it changes is listed for you to look at, and what it is unsure of waits.

You have the last word. A transaction that you sorted is not touched again by the other two, and the model takes it as an example for the next one. So the work gets less over time. If one shop is wrong each time, a rule is better than correcting it again.

## Money that only moves

The usual mistake in imported accounts is to count money twice that only moved. You pay the card from the checking account. The bank's file says that money left, and the card's file says that money came in. Neither says that it is the same.

Istota does not guess here. Until you or a rule say that it is a transfer, the two are an expense and an income. The sum is right and both columns are too large. It is worth a rule at the start.

The same holds for invoices. When the client's payment comes in by an import, the income is booked. Recording the payment of the invoice as a booking would add it again. That is why matching a payment to an invoice changes only the invoice.

## Several currencies

An entry keeps the currency in which it happened. Fifty euros stay fifty euros, and no dollar amount is written beside them. For a report, Istota converts when you look: income and expenses at the rate of their day, balances at the rate of the balance's day.

So a report can add currencies up without changing the books. It also means that the balance sheet has a line for the change of rates, an amount that nobody ever paid. And if a rate is missing, the amount is left out and named, since a wrong rate would look like a right one.

A Polish invoice in another currency is different. The rate on it is fixed at issue, because the document has to keep it.

## What the figures are for

The books are as good as what came in. An account that is not imported is not there. A month that was never opened in Review is full of "Uncategorized".

The tax estimate stands on top of that, with one more step of guessing: it takes your year so far and stretches it. It is there to tell you whether to put aside two thousand or eight. It leaves out much that a return has, and says what. Do not send its figure to anybody without checking.

The portfolio stands apart. It shows what your broker's file said on a day. It does not follow prices and is not tied to the books, where a fund counts at what you paid.

## What the bot may do

The bot can do nearly everything in this module without asking you. That fits a ledger, in which most things can be corrected, and it does not fit everything. A void of an invoice cannot be undone, nor can a rule applied to a thousand old transactions, nor a deleted snapshot. The bot is told to show you a rule's effect and a snapshot first, and an instruction is not a lock. For a void it is not even told. If it matters, do it on the page, where you see the preview yourself. The money module makes no payments and files nothing, whatever the bot is told. Paying in a shop is [another matter](../how-to/connect/let-istota-buy-things.md).

## Related

- [Money: ledgers, currencies and where the data is](../reference/modules/money.md)
- [How to import bank transactions](../how-to/records/import-bank-transactions.md)
- [How to estimate taxes](../how-to/records/estimate-taxes.md)
