---
sidebar_label: Send an invoice
---

# How to send an invoice

This guide shows you how to set up who invoices whom, log work, make an invoice from it, and cancel one. You need no terminal. For an invoice with Polish tax content, do this first and then go on to [Polish invoices](issue-polish-invoices.md).

**Istota makes the PDF. It does not send it to your client.** You do that, or you ask the bot to mail it.

## Set up once

Open Money settings > Invoicing. On a phone, "Settings sections" opens the list of pages.

1. Choose Add entity. That is you, or your company: name, address and email, "Payment instructions" that are printed on the invoice, the currency, and the "Bank account" in your ledger, such as `Assets:Bank:Checking`.
2. Choose Add service. Give it a type, a rate, and an income account that is in your ledger, such as `Income:Consulting`.
3. Choose Add client: a key in lowercase, the name and address as they should be printed, the terms in days, and the entity. Leave Schedule on demand. The other choice issues invoices [without asking you](schedule-invoices.md).

Both ledger accounts must exist before a payment can be booked. Ask the bot to open them if they do not.

**A key cannot be changed later.** The other fields can, and a change holds only for new invoices. The entity's bank account is an exception: a payment is booked to the one set on the day you record it.

## Log the work

Open Business > Work and choose Add entry. Give the date, client, service and hours. Or tell the bot:

> Log three hours of design for Acme today, homepage.

## Issue the invoice

1. For one entry, choose Generate invoice in its menu. For all, open Business > Invoices and choose Generate invoices. Choose the client and the month.

   **It bills all work up to the end of that month that has not been billed, not only that month's.** Without a month it takes all there is.

2. Choose Preview. Check client, entries and total. Nothing is written yet. If work is missing, it is on an invoice already, or its service was deleted. If something is wrong, cancel and correct the entry.
3. Choose "Issue 1 invoice". The number is now used, and the invoice cannot be edited.
4. In the menu of the invoice, choose Preview to look at the PDF, or Download PDF.

For something without logged work, choose New manual invoice and type the lines. It has no preview. **Create invoice issues it at once.**

## Send it

Attach the PDF to a mail to your client. Or ask the bot:

> Mail invoice INV-000001 to billing@example.com, with a short note.

Look at the draft before it goes. Whether the mail waits for your approval depends on [your setting for outgoing mail](../../reference/messaging/email.md).

Istota does not know that an invoice was sent or read.

## Record the payment

When the money is there, [match it](match-payments-to-invoices.md) if your bank transactions are imported. If they are not, ask the bot:

> Invoice INV-000001 was paid on 1 December. Book it.

That books the income, if "Post income to ledger on payment" is on for the client. **If you have more than one ledger, name it**, or the first one is used, and the tax estimate may miss the income. Mark paid in the menu books nothing: it only changes the status.

## Cancel or correct an invoice

An issued invoice is not edited. You void it, correct the work, and issue a new one.

1. If the bot booked a payment for it, take that entry out of the ledger first. **Voiding leaves it there, and the income would be counted twice.** Ask the bot to find the entry "Payment for INV-000001".
2. In the menu of the invoice, choose "Void invoice…". Read "Work this releases". Give a reason. For a paid one, tick "This invoice was paid. Void anyway".
3. Correct the work entry, and issue a new invoice as above. If the client has a monthly schedule, do it the same day, since [the next morning's run](schedule-invoices.md#if-none-was-made) may bill the released work. It gets the next number.
4. Tell your client. They still have the first one, and nobody informs them.

**A void cannot be undone.** The invoice stays in the list as Voided, with its number, and its PDF gets `-VOID` at the end of the name.

If only the payment was wrong, do not void. Choose Mark pending. It too leaves a booked payment in the ledger.

## Ask the bot

The bot can log work, issue, void and book payments. **There is no approval step for any of these.** Say "show me the preview first" when you want one.

## For the operator: the command line

```bash
istota money work -u alice add --date 2026-11-10 --client acme --service design --qty 3
istota money invoice -u alice generate --period 2026-11 --client acme --dry-run
istota money invoice -u alice generate --period 2026-11 --client acme
istota money invoice -u alice paid INV-000001 --date 2026-12-01 --ledger business
```

Write the options out in full. `--dry-run` prints the preview. If `paid` answers "Ledger validation failed; payment not recorded", an account is missing in the ledger. Open it and run the command again.

## Check that it worked

Business > Invoices lists the invoice as outstanding, with the total of the preview, and its entries in Business > Work show the number. After a booked payment it is paid, and the amount is under Income in Money > Reports > Income statement.

## Related

- [Numbers, states and payments](../../reference/modules/money-invoicing.md)
- [How to schedule invoices](schedule-invoices.md)
- [How to match payments to invoices](match-payments-to-invoices.md)
