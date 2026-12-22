---
sidebar_label: Issue Polish invoices
---

# How to issue Polish invoices

This guide shows you how to set up an entity under Polish tax rules, issue its invoices, and get the revenue register for your accountant. It is for a business in Poland. Know how to [send an ordinary invoice](send-an-invoice.md) first. You need no terminal.

**Istota makes a PDF and keeps a record. It sends nothing to KSeF and files nothing with the tax office.** Find out whether your invoices have to go through KSeF. If they do, you have to enter them there yourself, and this guide does not replace that. Have your accountant look at the first invoice of each kind.

## Set up the entity

1. Open Money settings > Invoicing and edit the entity, or add one.
2. Set "Tax jurisdiction" to Poland. "Polish tax details" opens.
3. Enter the NIP. For clients in other EU countries, enter your VAT-UE number as well.
4. Choose the VAT status: "Exempt (art. 113)" or "VAT registered". **This decides whether VAT is on your invoices.** Take what you are registered as, not what would be cheaper.
5. If you are exempt, check the exemption basis that is printed. If the business began in the course of a year, enter "Business start". The limit of that year is reduced by it.
6. If you are registered, check the VAT account, and see to it that it exists in your ledger. Without it a payment cannot be booked.
7. Enter IBAN and SWIFT.
8. Under "Invoice numbers", set a pattern such as `FV/{seq}/{yyyy}`. If you already issued invoices this year in another program, **give the new series a text of its own**, such as `FV/A/{seq}/{yyyy}`. It starts at 1, and Istota does not know your other numbers.
9. Save.

## Set up clients and services

On each client, enter the country, the NIP or tax ID, the currency, and the invoice language. For a business in another EU country, enter its VAT number. Switch "Business client" off for a private person.

Leave "VAT treatment" on Automatic, unless your accountant told you another. For a private person abroad there is no automatic one, and you have to choose.

On each service, enter the unit, the PKWiU, your ryczałt rate if you pay that tax, and the VAT rate. Without a rate, a registered entity charges 23%.

## Issue

Choose Generate invoices in Business > Invoices, and then Preview. Read it with care, since an issued invoice cannot be edited:

- "Not issued" beside a client gives the reason, such as a missing NIP. Correct it and preview again. The others can be issued meanwhile.
- A total with VAT is what the client pays.
- A warning about the exemption limit has the sum of the year with these invoices.

For an invoice in another currency, the preview may say that its NBP rate is not stored yet. Issuing fetches it. If that fails, the invoice is not issued and no number is used, so try again later. "Not issued" for a missing rate in the preview means that [your operator took the NBP out](../../reference/configuration/modules-and-users.md#exchange-rates). The reason then says what they have to change.

Then open the PDF and check the tax numbers, the date of the sale, the annotation for reverse charge or the exemption, and the rate for another currency. Send it yourself.

A manual invoice has fields for unit, PKWiU, ryczałt rate and VAT rate on each line. **It is issued without a preview.**

## A correction

There is no correcting invoice (faktura korygująca) in Istota. A void marks the record here and changes nothing for a client who has the invoice. Ask your accountant which document you need, and make it outside Istota.

## Near the exemption limit

From 80% of the limit, the bell warns after each invoice. The invoice that would go over it is refused. **The sum has only the invoices in Istota**, so add what you sold otherwise. When you have to register for VAT, do that with the tax office, and then set the VAT status here.

## The revenue register

1. Open Business > Revenue register and choose the entity and the year.
2. Look first at the rows with "check". Their line has no ryczałt rate, or there is no exchange rate. Set the ryczałt rate on the service for the next invoices. An issued invoice keeps its own, so note the right one for your accountant.
3. Choose CSV.

The file has the columns of JPK_EWP and is not a JPK file. It cannot be filed as it is.

The operator can print the same. This also fetches a missing rate, unless the NBP is taken out:

```bash
istota money revenue-register -u alice --entity studio --year 2026 --format table
istota money revenue-register -u alice --entity studio --year 2026 --format csv
```

## Check that it worked

The invoice is in Business > Invoices with a number of your pattern, and in the register with its amount in złoty in the column of the right rate.

## Related

- [What is on a Polish invoice, and what is refused](../../reference/modules/money-invoicing.md#polish-invoices)
- [How to send an invoice](send-an-invoice.md)
