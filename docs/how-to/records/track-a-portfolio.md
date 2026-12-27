---
sidebar_label: Track a portfolio
---

# How to track a portfolio

This guide shows you how to keep a history of your investments from the exports of Fidelity. You need no terminal.

Istota shows the numbers of the files that you import. It fetches no prices, knows nothing between two files, and gives no advice.

## Before the first file

When you import, the ticker symbols that Istota does not know are looked up at Yahoo Finance, one by one. That service then sees which ones you hold, and no amounts. If you do not want this, have your operator set `autoclass_lookup = false` under [`[money]`](../../reference/configuration/modules-and-users.md#money) first.

## Import a snapshot

1. At Fidelity, open Positions and choose Download.
2. In Istota, open Money > Portfolio > Import. Leave Source on "Fidelity CSV" and drop the file there.

"Imported" says how many positions there were. If a snapshot of the same day exists with other content, the page asks. Keep both, unless the first was wrong. **Replace deletes the first one for good.** The same file a second time is recognised and left out.

Do this as often as you want a point on the chart, for example each month.

## Sort the accounts and symbols

1. Open Money settings > Portfolio.
2. Under "Portfolio accounts", open the menu of each account and choose Edit. Give it a group, such as the owner, and a type. For one that should not count, choose Exclude in the same menu. It stays stored.
3. Under "Symbol classifications", look at the rows marked "Auto". **They are guesses.** Edit the ones that are wrong. For "Unclassified symbols", choose Add symbol.

A change counts for all past snapshots too.

## Read it

Overview shows the last snapshot. An asterisk at a profit means that some accounts gave no cost, so the sum is only partial. History shows the value over time, and "Compare with previous" in the menu of a snapshot shows what was opened, closed and changed.

The value rises when you pay money in, too. It is not a return.

## Delete a snapshot

In History, choose Delete in the menu of the snapshot. **This cannot be undone.** Keep the CSV files, so that you can import one again. Your group and class settings stay.

## Check that it worked

Overview says "As of" with the date of the file. Its total is what Fidelity shows for that moment. If it is lower, look for an account that is excluded, or that was not in the export.

## Or ask the bot

Send the file in a chat and ask it to import the positions. Or ask:

> What changed in my portfolio since last month?

For the operator: `istota money portfolio -u alice import positions.csv --dry-run` shows what the file holds and stores nothing. Without `--dry-run` it imports, and `duplicate` means that it was there already.

## Related

- [The portfolio, field by field](../../reference/modules/money.md#portfolio)
