---
sidebar_label: Sync with Monarch
---

# How to sync with Monarch

This guide shows you how to have your transactions from Monarch Money come into your ledger every day. You need a Monarch account and no terminal. The last part is for an install that synced Monarch before.

Istota only reads from Monarch. Nothing you change in Istota goes back.

## Sign in

1. Open Money and choose Money settings, the cog at the top. The page is Connections. On a phone, "Settings sections" opens the list of the other pages.
2. Under "Monarch Money", enter the email and password of your Monarch account. If the account uses an authenticator app, enter its current code under "MFA code". Your password is used once and is not stored. What is stored, encrypted, is the session that Monarch returns.
3. Choose "Sign in". If Monarch sends a code to your mail, enter it under "MFA code" and choose "Sign in" again.

"Connected" beside the name means that it worked.

Monarch can block a sign-in that comes from a server. The page says so if it happens. The person who runs the server can then [store a session from a browser](../../reference/configuration/modules-and-users.md#money).

## Start the first sync

It runs by itself at 8:00 in your time zone. To have it now, ask the bot:

> Sync Monarch.

It fetches the last 30 days.

On a new install every account waits first, and nothing is booked. Open Money > Transactions > Review. Under "Unmapped account" there is a card for each one:

1. Choose the account in your ledger that this Monarch account is. **Set "Starts on" if older transactions of it are in your ledger already**, by a file or by hand. Else they are booked twice.
2. Choose Save mapping. The waiting transactions are booked now.
3. For an account that you do not want, choose "Don't import this account".

Then sort them, as after [any import](import-bank-transactions.md#check-the-result).

## When something changes in Monarch

| You see in Review | Do this |
|---|---|
| Changed in Monarch | You had sorted or edited this one, so it was not changed here. Compare the old and new values, and accept it or change it |
| Missing from Monarch | It was deleted or split there. "Remove it everywhere" takes it out of your ledgers. "Keep it" leaves it |
| Replaced by Monarch | Monarch gave it a new number. "Use the new one" is right in most cases. Choose "Keep both" for two real purchases |

Pending transactions come only when the bank has posted them.

**A sync cannot be undone.** To stop one account, switch it off in Money settings > Ledgers > Import accounts. What is booked stays.

## Stop the sync

Open Money settings > Connections, and choose Clear at `session_id` and at `csrftoken`. Your ledger keeps everything. In Monarch, sign out the other sessions as well.

## Move an older install to the store

This is for you if Monarch profiles are listed in Money settings > Ledgers. Your sync works as it is. The move brings the review queue, splits and one set of rules for all ledgers.

**There is no way back from the switch.** Have [a backup](../operate/back-up-the-stack.md) of this day first, of the database and of the ledgers.

1. In Money settings > Ledgers, under Monarch, choose "Move Monarch into the store…". Each step says Done or To do.
2. "Convert your Monarch categories": choose Review and convert. Check the account beside each category, and choose Convert. Nothing is written if a ledger would book something differently. The operator can still put these rules back, with `istota money categories convert-monarch -u alice --revert`, as long as nobody has changed one of them since.
3. Give each Monarch account its account in the ledger. Take the suggestions only after you have read them.
4. Pick a ledger for the rules, if that step is there.
5. Under Switch, choose the start date and the ledger that takes everything. Read what the page says it will do: which routes, which rules it deletes, and which entries come out of a ledger. Then choose "Switch to the store".

If it says that a pass did not finish, the switch still holds. The next sync finishes it.

The operator can then fetch older months:

```bash
istota money monarch switch-to-store -u alice --dry-run
istota money monarch backfill -u alice --since 2026-01-01
```

The first shows the same plan as the page, and what still fails. `backfill` books into your ledgers without a preview and has no undo. It first copies each ledger it writes to `money/ledgers/backups/`. A copied file brings back the ledger only, and not the records of the store. If the command stops, run it again, and it goes on where it was.

## Check that it worked

Money > Transactions > Import lists the syncs under Recent imports, with a time and a count. The newest is from today. Compare an account in Money > Reports > Balance sheet with Monarch. If no sync appears after 8:00, look at Money settings, Connections. "Reconnect needed" means that Monarch no longer accepts the session: sign in again there. If it says "Connected", ask the bot to check the Monarch connection.

## Related

- [What a sync does](../../reference/modules/money-transactions.md#monarch-money)
- [How to categorise transactions with rules](categorise-transactions-with-rules.md)
