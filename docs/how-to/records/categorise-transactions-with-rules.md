---
sidebar_label: Categorise transactions with rules
---

# How to categorise transactions with rules

This guide shows you how to sort an imported transaction, and how to make a rule so that the next one is sorted without you. It covers splitting a charge as well. You need no terminal.

## Sort one transaction

1. Open Money > Transactions > Review. On a phone, Review is the icon with the number.
2. On a transaction, choose Change category…
3. In "Classify transaction", choose the category. Change the payee, tags or notes if you like.
4. Look at "Entries after saving". It shows the entry each ledger gets. Then choose Save.

It is yours from now on: no rule, no model and no sync changes it. To give it back, choose Reset to rules.

For one that is not in Review, open the menu of its row in the list of transactions and choose Edit transaction. That is there for imported ones. "Edit ledger entry…" changes only the text in the ledger, and is the only way for one that you typed yourself.

## Make a rule from it

1. In the same dialog, choose "Save and make a rule…". The editor opens with a rule that fits this transaction.
2. Look at the conditions under When. "Description contains EXAMPLE COFFEE" fits every branch. A long text with a number in it fits only this one receipt.
3. Look at the live preview below. It counts the matches among your newest 500 transactions. **If it lists something that does not belong there, make the condition longer or add another one.** All conditions must match.
4. Leave "Suggestion only" off, so that the rule has the last word. With it on, the model may change the category later.
5. Choose Save rule.

For a rule from nothing, open Money settings > Transactions and choose Add rule. "Test a transaction" there shows what a made-up one would get, and why. It stores nothing.

## Change what is already booked

A new or changed rule works on the next import. After you save it, "Apply the rule to imported transactions" offers to run it over the old ones.

1. Read the list. It shows each change, and which ledgers it moves.
2. Leave "Also add its tags to…" off, unless you want the tags on transactions that you sorted by hand. The rest of those is left alone in any case.
3. Choose "Apply to" with the number, or Not now.

**There is no undo for this.** Deleting the rule afterwards does not change the transactions back. To correct it, delete or change the rule first. Then use Reset to rules on each transaction, or ask the bot to reset them. If the list was very long, make the rule narrower instead of applying it.

## Decide which rule wins

If a transaction gets the wrong category in spite of your rule, another rule came first. The lower number under Priority goes first, and all start at 100. Open "Rule settings" in your rule and give it a lower one.

Under "Add ledger effect" there is also "Don’t import", for one ledger or all. **A rule that leaves out too much is easy to miss**, since nothing appears in Review. Test it first.

## Split a transaction

For a receipt with several things on it, or a bill that is half business:

1. Open Change category… and choose Split.
2. Give each part a percentage or an amount, and a category. The last part is the rest.
3. For a bill that is part business, choose "Business share" and the percentage. It is there when the ledger for your taxes takes transactions with a tag. That ledger then books only its share.
4. Check "Entries after saving", and save.

Remove split books the whole again. A rule can split as well. If a later charge is too small for its fixed amounts, it waits in Review under "Split does not fit".

## Ask the bot

> Put everything from Example Coffee under Food › Coffee from now on, and show me which old ones that would change.

**The bot can write a rule, or sort a transaction, without asking you first.** For old transactions it is told to show you the changes before it applies them. Your rules are in Money settings > Transactions, and the ones that came with Istota are among them.

## For the operator: the command line

```bash
istota money rules add -u alice --source "" \
    --when "description:contains:EXAMPLE COFFEE" --then "category:Food › Coffee"
istota money rules preview -u alice --source "" --when "description:contains:EXAMPLE COFFEE"
istota money rules test -u alice --ledger main --source "" --description "EXAMPLE COFFEE 9" --amount -5.00
```

`add` answers `created rule id=` and the number. `preview` counts what matches in all stored transactions. The command cannot apply a rule to old transactions, so use the web page or the bot.

## Check that it worked

Money settings > Transactions lists the rule. "Recent imports" there shows, after the next Monarch sync, what was matched and what fell through. After a file import, look at Review: what is left under Uncategorized is what your rules missed.

## Related

- [Rules, splits and the review queue](../../reference/modules/money-transactions.md#rules)
- [How to import bank transactions](import-bank-transactions.md)
