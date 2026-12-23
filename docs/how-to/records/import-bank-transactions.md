---
sidebar_label: Import bank transactions
---

# How to import bank transactions

This guide shows you how to get a statement of your bank or card into your ledger, check it, and take it out again if it was wrong. You need a file from your bank and no terminal. For Monarch Money, see [syncing with Monarch](sync-with-monarch.md) instead.

## Get the file

Download it from your bank. A CSV, OFX, QFX or XLSX file is better than a PDF. **A scan or a photo of a statement cannot be read.**

A Fidelity Full View export, a standard CSV, an OFX file and a QFX file are read on the server. For any other file, a part goes to the model provider your install uses: the first lines and a sample of rows of a CSV or XLSX, or **the whole text of a PDF**, with names, amounts and account numbers. To avoid that, save the statement as a [standard CSV](../../reference/modules/money-transactions.md#the-standard-csv) in a spreadsheet and import that.

After the import, the descriptions and amounts that no rule of yours sorts go to the model provider too, unless [your operator switched that off](../../reference/configuration/modules-and-users.md#money).

## Import on the web

1. Open Money > Transactions and choose Import. On a phone it is the upload icon at the top of the list.
2. Drop the file under Statement file, or pick it.
3. If "Check the statement" appears, the file had to be converted. Look at three things before you choose Continue:

   - Period, Outflows and Inflows agree with your statement. If money in and money out are the wrong way round, tick "Amounts are reversed".
   - There is no warning "Balances do not reconcile" and no "rows were left out". With one of them, transactions may be missing. Compare the rows with the statement, or cancel and use another file.
   - "Account name" is the account the statement is for. Use the same name each month.

4. If "Map the new account" appears, choose the account in your ledger that this bank account or card is, such as `Assets:Bank:Checking` or `Liabilities:CreditCard`. **Set "Starts on" when transactions from before are already in your ledger some other way**, or they are booked twice. If this file takes over from a Monarch account, choose that one under Replaces. Then choose Save mapping.
5. Look at the preview. "Already imported" are left out, so a file that overlaps the last one does no harm. "Possible duplicates" are not booked until you decide. "Parse errors" are rows that could not be read, and they will be missing.
6. Choose the button that says Import and how many transactions.

"Imported" shows what was stored. If it says "A ledger refused its entries", choose Retry booking. If it says so again, the reason beside it is a problem in the ledger file. Ask the bot to check the ledger.

If you leave the page before the last step, the file waits for a day under "Waiting to be imported" on the Import page, with the time it is kept until. Continue opens the preview again. Discard removes it, and nothing from it was booked.

## Or ask the bot

Send the file in a chat and say what it is:

> Import this statement of my Example Card. Show me the preview first.

The bot is told to show the preview and wait for your yes. **This is an instruction to it and not a lock**, so look at Recent imports on the Import page afterwards. The bot can also read a PDF that you send, and write a standard CSV from it. Compare the number of rows and the total with the paper.

## Check the result

1. Open Review. Its button shows how many transactions wait.
2. Decide the possible duplicates first: Discard, it is a duplicate, or Book it.
3. **Look for payments to your card, and for transfers.** Money that arrives on a card is booked as income until you say that it is a transfer. Give such a transaction the category Transfers. A transfer between two accounts that you both import is in the ledger from both sides. With the category Transfers on both, the two cancel out.
4. Compare the balance of the account in Money > Reports > Balance sheet with the bank's. A new ledger starts from zero, so it differs by what was on the account before the first import. Ask the bot to add an opening balance for that day.

What you do with the other transactions, and how to have it done for you, is in [categorising with rules](categorise-transactions-with-rules.md).

## Undo it

On the Import page, open the menu of the import under Recent imports and choose Undo import. From chat, ask the bot to undo it.

It removes the entries from every ledger and the transactions from the store. **Those that you sorted or changed by hand stay**, and the page names them. The account you mapped, new rules and a saved layout stay too.

A mistake in the mapping, such as the wrong ledger account, is best corrected this way: undo, change the account under Money settings > Ledgers > Import accounts, and import the file again.

## For the operator: the command line

```bash
istota money import-file -u alice statement.csv
istota money import-file -u alice statement.csv --map "Example Card 4821=Liabilities:CreditCard" --yes
```

The first prints a preview and stores nothing. The second imports. An account that is not mapped stops the import, and nothing is written. The command calls no model: it refuses a file that needs one. It has no undo, so use the web page.

`inserted` in the answer is what was stored. The last line says `created`, or `noop` when all of it was there already.

## Related

- [Files, columns and the review queue](../../reference/modules/money-transactions.md)
- [How to categorise transactions with rules](categorise-transactions-with-rules.md)
- [About money](../../explanation/money.md)
