---
sidebar_label: Match payments to invoices
---

# How to match payments to invoices

This guide shows you how to mark an invoice paid by the money that came in, by hand or automatically. Your bank transactions have to come into Istota, by [a file](import-bank-transactions.md) or [Monarch](sync-with-monarch.md). You need no terminal.

Use this and not "book the payment" for such an account. The import has booked the income already. **Booking the payment as well counts it twice.**

## Match one by hand

1. Open Business > Invoices. In the menu of the open invoice, choose "Match payment…".
2. The list has the money that came into the entity's bank account since the issue date. The nearest amount is first. Look for the notes "May already have paid" and "Amount differs from the invoice total".
3. Choose Mark paid beside the right one.

The invoice is paid as of the day of that payment, with the badge "linked". Nothing is added to the ledger.

You can start from the other side too: in Money > Transactions, open the menu of the payment and choose "Mark as payment for…".

If the payment is not there, look at three things: whether it was imported, whether the entity's "Bank account" is the account it was booked to, and whether it is dated before the invoice. If the bank took a fee, the amount differs and the page refuses it. The operator can allow a difference:

```bash
istota money invoice -u alice match INV-000001
istota money invoice -u alice match INV-000001 TRANSACTION_ID --tolerance 15
```

The first lists the payments with their ids. The second links one.

One payment for two invoices, or two for one, cannot be matched. Choose Mark paid for those. It only changes the status, which is right here, since the import booked the money.

## Let Istota match them

1. Open Money settings > Invoicing and edit the entity.
2. Switch on "Automatically detect invoice payments".
3. Choose the ledger, and the income account that the payments of your clients are booked to. A payment with another category is not looked at, so make [a rule](categorise-transactions-with-rules.md) for it.
4. Save.

It looks at once, after every sync, and after each new invoice. **It marks an invoice paid without asking** when the amount and the currency fit exactly one open invoice. The badge is then "synced". If a client pays the same amount each month, check now and then that the right month was marked.

## Payments to review

What fits more than one invoice waits at the top of Business > Invoices, under "Payments to review". Choose Settle with the right number, or "Not an invoice payment".

An invoice with Polish VAT also waits there. In the ledger, move the VAT from the income account to the VAT account first. Then settle it.

## Undo a match

In the menu of the invoice, choose Mark pending. The payment is free to be linked to another one. The automatic match leaves it alone from then on. The entry in the ledger stays, since it is the real payment.

## Check that it worked

The invoice is paid and has the badge. Opened, it says "Paid by" with the date and the payer. The outstanding sum at the top is smaller by that amount, and in the income statement the money is there once.

## Related

- [What the detection compares](../../reference/modules/money-invoicing.md#automatic-detection)
- [How to send an invoice](send-an-invoice.md)
