---
sidebar_label: Schedule invoices
---

# How to schedule invoices

This guide shows you how to have a client's invoice made each month by itself, and what to look at when it was. You need no terminal. The client, a service and an entity have to be [set up](send-an-invoice.md#set-up-once) already.

**On the day, the invoice is issued without asking you.** It takes a number, and it cannot be edited. It is not sent. The PDF waits for you.

## Turn it on

1. Open Money settings > Invoicing and edit the client.
2. Set Schedule to monthly, and give the Schedule day. In a month that has no such day, it is the last day.
3. Under Advanced, look at "Reminder days". With 3, you get a reminder three days before, with the amount that is waiting. Set it to 0 for none.
4. Set "Days until overdue": how long after the due date you want to be told that nobody paid.
5. Save.

**All unbilled work of the client goes on it**, also from earlier months. So look at Business > Work now, and bill or remove what should not be on the next one. Work that you log after the day waits for the next month. **That is so also when there was nothing to bill on the day:** the month is then closed, and the next month's invoice bills everything since the last one. If you do not want to wait, issue one by hand.

If the schedule day of this month has passed and no daily run has looked at the client since, the next one does. It issues an invoice if there is unbilled work, and closes the month if there is none. That can be tomorrow at 8:00. Choose a day that is still to come if you do not want this.

You can move the schedule day later in a month that was closed with nothing to bill. If the new day is after the one on which the month was closed, it counts, and work logged by then is billed on it. If it has passed too, the next daily run bills the work.

## Each month

1. When the reminder comes, open Business > Work and complete the entries. This is the last chance to correct them.
2. After the day, the bell lists each invoice that was made. Open it, look at the PDF, and [send it](send-an-invoice.md#send-it).

An invoice that you made by hand for this client in the same month counts as this month's. The schedule then does nothing until the next, also when you void that invoice.

## If none was made

| What you see | Reason, and what to do |
|---|---|
| A notice that generation failed | It names the reason. If nothing was issued for the client, the next day tries again once you have corrected it. If a part was issued, make the rest by hand |
| No notice at all | There was no unbilled work on the day, so the next month's invoice bills what you log after it. Or the client had an invoice this month already. Or a work entry has a service that no longer exists: Business > Work marks it, and the morning after you correct it, it is billed |
| The day passed and nothing runs any month | Ask your operator to look at the jobs of the money module |

A wrong one is [voided](send-an-invoice.md#cancel-or-correct-an-invoice). **The schedule does not make another in the month of the voided one**, whether it made that one or you did. Correct the work and issue the new invoice by hand. If you do not, the next month's invoice bills it.

## Turn it off

Set Schedule back to on demand. Invoices that exist stay as they are.

## Check that it worked

The operator can see today what would happen, with nothing written and nothing fetched from Monarch:

```bash
istota money run-scheduled -u alice --dry-run --skip-monarch
```

"No scheduled invoices due" with `clients_checked` of 1 or more means that the schedule is set, and its day is not here or this month is done. Otherwise it lists the invoices. Without a terminal, wait for the reminder. It comes also when there is no work yet, and says so.

## Related

- [The monthly schedule](../../reference/modules/money-invoicing.md#monthly-schedule)
- [How to send an invoice](send-an-invoice.md)
