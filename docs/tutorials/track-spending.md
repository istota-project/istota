# Track a month of spending

We will take one month of bank transactions into Istota, have one shop sorted by a rule, and read what the month cost. The month is invented and small, so you can check every figure.

You need a finished install, your sign-in, and a Money page that you have not used yet. If you have your own transactions there, the figures in the report are higher than ours. Allow about twenty minutes.

## Save the statement

Banks let you download your transactions as a file. This is ours, for March 2026. An amount below zero is money that left the account.

```csv
date,amount,description,account
2026-03-02,-900.00,ELM COURT RENT,Everyday account
2026-03-03,-60.00,PUDDLEWICK GROCER,Everyday account
2026-03-06,2400.00,QUILLFEATHER STUDIO SALARY,Everyday account
2026-03-10,-40.00,PUDDLEWICK GROCER,Everyday account
2026-03-12,-75.00,HUMBLEWATT ELECTRICITY,Everyday account
2026-03-14,-20.00,KETTLE AND NEWT CAFE,Everyday account
2026-03-17,-55.00,PUDDLEWICK GROCER,Everyday account
2026-03-20,-30.00,NEWTPAGE BOOKS,Everyday account
2026-03-24,-45.00,PUDDLEWICK GROCER,Everyday account
2026-03-27,-25.00,TRAM TICKETS,Everyday account
```

1. Copy the whole block, with the first line.
2. Paste it into an empty document in a plain text editor, such as Notepad on Windows. In TextEdit on a Mac, first choose Format, Make Plain Text.
3. Save it as `march.csv` in a place you can find again.

You have a file with eleven lines: one line of headings and ten transactions.

## Make a rule for one shop

Four of the lines are from the same shop, Puddlewick Grocer. A rule tells Istota what they are, now and in every later month.

1. Choose **Money** in the menu bar, then the cog titled **Money settings**.
2. Choose **Transactions** in the list at the side. The card **Rules** already has many rules that came with Istota.
3. Choose **Add rule**. A form with the title **New transaction rule** opens.
4. Under "When a transaction matches", in the row **Description**, leave **Contains** and write `puddlewick` beside it.
5. Under "Then", go to the field **Category**. It says "No category". Delete that text, type `groceries` and choose **Food › Groceries**.
6. Choose **Save rule**.

Your rule is at the top of the list. It reads "Description contains puddlewick", followed by "Food › Groceries".

## Give Istota the statement

1. Choose **Transactions** in the menu bar of Money, then **Import**. The page **Import transactions** opens.
2. Drop `march.csv` on the card **Statement file**, or pick it there.

The card **Map the new account** appears. It has our "Everyday account" with "10 rows". Istota has not seen this account before, and asks where it belongs in your books.

3. In the field **Account in main**, write `Assets:Checking`. This is the checking account that a new [ledger](../reference/modules/money.md) starts with.
4. Choose **Save mapping**.

The card **Preview** now lists the transactions. Check it before you go on:

- **New** is 10.
- The four Puddlewick rows say "Food › Groceries", with the badge **rule**.
- The other six have the badge **uncategorized**.

Nothing is in your books yet.

## Import it

Choose **Import 10 transactions**.

The card **Imported** begins with "10 imported". The number "to review" beside it counts the rows that no rule sorted.

A line under it may say that the classifier is at work. This is the model, which finds categories for those six rows. It does not touch the four that your rule decided. You do not have to wait for it.

## Read the month

1. Choose **Reports** in the menu bar of Money, then **Income statement**.
2. Choose **2026** in the list of years at the top.

These figures are on the page:

| Line | Amount |
|---|---|
| Income | 2,400.00 USD |
| Expenses | 1,250.00 USD |
| Net income | 1,150.00 USD |
| Groceries, under Expenses and Food | 200.00 USD |

The 200 are the four Puddlewick rows: 60, 40, 55 and 45. The month cost 1,250 of the 2,400 that came in, and 1,150 is left. Your browser may write the numbers with other separators.

The other lines depend on the categories that the model chose for the six rows, so they can differ from one reader to the next. The three totals stay the same, unless the model took one of the six for a transfer between accounts of your own. If Groceries is above 200, the model put another of the six there, and those rows are listed when you choose the line.

## Import the same file again

Next month's download often holds some of this month's days again. Let us see what happens then.

1. Choose **Transactions**, then **Import**, and give it `march.csv` once more.

A message says that this file was imported before. The preview shows **New** at 0 and **Already imported** at 10, and "No new transactions in this file." The button to import is off, because there is nothing to do.

2. Choose **Cancel**.

Open the income statement for 2026 again. Expenses are still 1,250.00 USD. Nothing was counted twice.

## What you have now

You have a month of transactions in a ledger, a report of it, and a rule that sorts the same shop in every statement to come.

To undo what we did:

- **The transactions:** on the Import page, under **Recent imports**, open the menu of `march.csv` and choose **Undo import**. The report is empty again.
- **The rule:** in Money settings, Transactions, choose **Delete** in the menu of the rule.
- **The account:** in Money settings, Ledgers, under **Import accounts**, choose **Delete** in the menu of "Everyday account".

From here:

- [How to import bank transactions](../how-to/records/import-bank-transactions.md), with a file from your own bank
- [How to categorise transactions with rules](../how-to/records/categorise-transactions-with-rules.md)
- [Have Istota write a script that collects data](script-that-collects.md), the first of three longer lessons
