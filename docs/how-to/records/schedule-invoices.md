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

**All unbilled work of the client goes on it**, also from earlier months. So look at Business > Work now, and bill or remove what should not be on the next one. Work that you log after an invoice was issued waits for the next month. **If there was nothing to bill on the day, the schedule stays open:** the first morning after you log work, that work is billed at 8:00.

If the schedule day of this month has passed and the client got no invoice this month, the next daily run issues one. That can be tomorrow at 8:00. Choose a day that is still to come if you do not want this.

## Each month

1. When the reminder comes, open Business > Work and complete the entries. This is the last chance to correct them.
2. After the day, the bell lists each invoice that was made. Open it, look at the PDF, and [send it](send-an-invoice.md#send-it).

An invoice that you made by hand for this client in the same month counts as this month's. The schedule then does nothing until the next, as long as that invoice is not voided.

## If none was made

| What you see | Reason, and what to do |
|---|---|
| A notice that generation failed | It names the reason. If nothing was issued for the client, the next day tries again once you have corrected it. If a part was issued, make the rest by hand |
| No notice at all | There was no unbilled work, and the next work you log is billed the morning after. Or the client had an invoice this month already |
| The day passed and nothing runs any month | Ask your operator to look at the jobs of the money module |

A wrong one is [voided](send-an-invoice.md#cancel-or-correct-an-invoice). **When you void one that the schedule made, it does not make another in that month.** Make it by hand.

**When you void one that you made by hand, the next morning's run bills all released work, corrected or not.** Correct it and issue the new invoice on the same day, or set Schedule to on demand first.

## Turn it off

Set Schedule back to on demand. Invoices that exist stay as they are.

## Check that it worked

The operator can see today what would happen, with nothing written and nothing fetched from Monarch:

```bash
istota money run-scheduled -u alice --dry-run --skip-monarch
```

"No scheduled invoices due" with `clients_checked` of 1 or more means that the schedule is set and its day is not here. Otherwise it lists the invoices. Without a terminal, wait for the reminder. It comes also when there is no work yet, and says so.

## Related

- [The monthly schedule](../../reference/modules/money-invoicing.md#monthly-schedule)
- [How to send an invoice](send-an-invoice.md)
