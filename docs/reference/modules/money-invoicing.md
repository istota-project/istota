---
sidebar_label: "Money: invoicing"
---

# Money: invoicing

Work that you log, the invoices made from it, and the payments. The pages are Business > Work, Business > Invoices and, for an entity under Polish tax rules, Business > Revenue register. Companies, clients and services are under Money settings > Invoicing.

**Istota sends no invoice to a client.** It makes a PDF, and you send it.

## Entities, clients and services

| | What it is | What a new invoice takes from it |
|---|---|---|
| Entity | A company or a person that invoices | Name, address, logo, payment details, bank account, currency, number pattern, tax rules |
| Client | Who is billed | Name, address, terms, currency, schedule, language |
| Service | What is billed | Its type (hours, days, flat rate, or an amount), rate, income account |

A key cannot be changed after it is created. A client's key is in lowercase. An entity cannot be deleted while a client, a work entry or an open invoice uses it, and a service not while a work entry does.

## Work entries

An entry has a date, a client, a service, a quantity or amount, and optionally a discount, a description and an entity. "Invoice separately" gives it an invoice of its own.

An entry that is on an open or paid invoice is locked, and cannot be on a second one. An entry on a voided invoice can be changed and billed again, and cannot be removed.

## Invoices

| Status | On the page | Meaning |
|---|---|---|
| `open` | outstanding | Issued and not paid |
| `paid` | paid, with the date | Marked paid. "synced" means that a payment was found for it, and "linked" that you chose one |
| `voided` | Voided | Not valid any more. It stays in the list and is left out of the outstanding sum |

The currency is the client's, else the entity's, else the default of the invoicing settings.

There are no drafts. Issuing makes the PDF, takes a number and writes the record in one step. If the record cannot be written, the PDF is deleted again.

These are fixed when the invoice is issued: number, entity, total, currency, lines, how the income is split over accounts, and for a Polish invoice its tax content. A later change of a rate, a client or an entity does not change them. **There is no edit of an issued invoice.** Void it and issue another.

### What is billed

| Way | Bills |
|---|---|
| Generate invoices | All unbilled work up to the end of the month you choose, earlier months too. Without a month, all of it |
| Generate invoice, on an entry | That entry |
| The client's monthly schedule | All unbilled work of that client |
| New manual invoice | The lines you type |

One client's work for one entity goes on one invoice, except for what is set to be billed apart. An entry whose service was deleted is skipped.

### Numbers

Numbers run on from the highest one ever used. A voided number is not used again, so it leaves no gap in the record. A preview takes no number.

Without a pattern, invoices are `INV-000001` and on, in one series for all entities. A pattern gives an entity its own:

| In the pattern | Is |
|---|---|
| `{seq}` or `{seq:4}` | The number, the second with zeros in front. Needed once |
| `{yyyy}` | The year of issue. The numbers start again each year |
| `{mm}` | The month. Only with `{yyyy}`, and the numbers start again each month |
| Other text | Letters, digits and `/ _ . -` |

Two entities cannot have the same pattern, and one that could give out a number that is taken is refused.

### Voiding

| What | After a void |
|---|---|
| The record | Stays, with total, date, reason and the invoices that replace it |
| The work | Free to be billed again |
| The PDF | Renamed with `-VOID` at the end. The command can delete it with `--delete-pdf` |
| The client | Hears nothing. Tell them yourself |
| A payment that `invoice paid` booked | Taken out of the ledger with the mark, [with exceptions](#payments) |

**A void cannot be undone.** A paid invoice needs a second tick, or `--force`.

## Monthly schedule

With Schedule set to monthly, the daily run at 8:00 issues the client's invoice on the schedule day, or on the last day of a shorter month. **It asks nobody first.** It does nothing in a month in which that client already got an invoice, also one that you made by hand or have voided since. The work that a void released waits for an invoice you make by hand, or for the next month. If there was nothing to bill on the day, the month is closed too, and the next month's invoice bills all unbilled work since the last one.

A month is closed only by a daily run that looked at the client on or after the day. A run that failed, a day on which the server was off, `--dry-run`, and unbilled work whose service does not exist leave it open, and the next daily run tries again. If a month was closed with nothing to bill and the schedule day is then moved to a day after the closing, the new day counts in the same month.

| Notice in the bell | When |
|---|---|
| Reminder | Once, the client's "Reminder days" before (3 unless changed, 0 is off). It says how much work is waiting |
| Invoices issued | After each run that issued one, with client and total |
| Generation failed | It names the client and the reason. If nothing was issued for that client, the next day tries again. If some was, the rest waits for the next month |
| Overdue | Once for each invoice, when its due date and "Days until overdue" have passed |

The due date is the issue date plus the terms in days. Terms that are a text, and not a number, give no due date and no overdue notice. "Notifications" set to `none` turns the overdue notices off.

## Payments

| How | Marks it paid | Books it in the ledger |
|---|---|---|
| Mark paid, on the page | Yes, with today's date | **No** |
| `invoice paid`, as a command or by asking the bot | Yes, with the date you give | Yes: the bank account gets the total, the income accounts their parts. Not with `--no-post`, and not when "Post income to ledger on payment" is off for the client |
| Match payment… or Mark as payment for… | Yes, with the date of the payment | No. The import booked it already |
| Automatic detection | The same | The same |

Income is booked when an invoice is paid and not when it is issued. An invoice that is only marked paid on the page is therefore missing from the reports and the tax estimate, unless the payment is in the ledger from an import.

It books in your first ledger, unless `--ledger` names another. The bank account is the entity's present one, also for an older invoice.

`invoice paid` is refused when the ledger has no `open` line for the bank account or an income account. It then changes nothing. Without an income account on the service, that is `Income:` and the service's name.

Mark pending, `invoice unpaid` and a forced void also take out of the ledger what `invoice paid` booked. The answer says what was done. **The entry stays, and the answer names it, when:**

- it was edited, split or tagged after it was booked
- the ledger does not check without it, for example because of a balance assertion
- it is dated in an earlier year and was not booked today, since that year may be filed
- a reversal of it is in the ledger, or it settles another invoice too
- it is not certain that `invoice paid` wrote it, which can happen with an invoice paid on an older release
- the ledger is not there or cannot be read. `invoice paid` is then refused too, until it is back or you use `--no-post`

`invoice paid` does not book a payment twice. If its earlier entry still stands, the invoice is linked to that one, or refused if its total is a different one by now. If there is an entry that may be this payment, the command is refused and lists it. With `--no-post` it then marks the invoice paid and books nothing.

### Automatic detection

It is off until you turn it on for an entity. It compares money that arrived with the open invoices:

- the same amount to the cent, in the invoice's currency
- into the entity's bank account, and booked to the income account you chose, in the ledger you chose
- dated on or after the issue date
- exactly one open invoice fits
- not decided by you before

Each invoice that you marked paid by hand takes one such payment out of the search, so that a fixed monthly amount does not pay the next month's invoice.

If more than one fits, the payment waits under "Payments to review". An invoice with VAT on it also waits there, since the import booked the whole amount as income. Move the VAT to its account in the ledger, then settle it.

A partial payment, and one payment for several invoices, are not supported. A payment that is a cent off is not found either, for example after a bank fee. Linking by hand needs the exact amount too. Only the command's `--tolerance` allows a difference.

## Polish invoices

An entity with "Tax jurisdiction" set to Poland issues invoices with Polish tax content. With United States or None the invoice has no tax content at all, and no sales tax is worked out.

**Nothing is sent to KSeF or to any other authority, and no tax return is filed.** The result is a PDF and a record in Istota. Whether you have to issue the invoice through KSeF, and what else you have to file, is for you to find out. So is whether the treatment is right for the sale: Istota applies the rules below to what you entered.

### What it asks for

| On | Fields |
|---|---|
| The entity | NIP, VAT-UE number, VAT status (`exempt_subjective` or `registered` in the command), exemption basis (`art. 113 ust. 1 ustawy o VAT` unless changed), business start, VAT account (`Liabilities:VAT:Payable` unless changed), IBAN, SWIFT |
| The client | Country, tax ID, VAT number, whether it is a business, currency, VAT treatment, invoice language (`en`, `pl`, `pl-en`) |
| The service, or the line of a manual invoice | Unit, PKWiU, ryczałt rate, VAT rate (23% unless changed) |

The check digit of a NIP is checked. No number is looked up in a register.

### VAT treatment

| Code | Used for |
|---|---|
| `23`, `8`, `5` | A buyer in Poland, from an entity that is VAT registered, at the service's rate |
| `0_KR` | The same, for a service at 0% |
| `zw` | A buyer in Poland, from an exempt entity |
| `np_II` | A business in another EU country, with reverse charge. Both VAT numbers are needed |
| `np_I` | A business outside the EU, with reverse charge |

The first that fits counts. A treatment set on the client comes before all of them. For a consumer abroad there is no automatic one, and the invoice is refused until you set one.

The date of the sale is the calendar month or months that the work is in, up to the issue date, or one day when all of it is on one day.

### The exchange rate

An invoice in another currency carries the rate of the National Bank of Poland, with the number of its table. It is that of the last working day before the issue date, or before the end of the sale if that is earlier. The rate is fetched at issue if it is not stored, unless the operator [took the NBP out](../configuration/modules-and-users.md#exchange-rates). Without one, the invoice is not issued and no number is used.

### What is refused

| Code | Reason |
|---|---|
| `seller_tax_id_missing` | The entity has no NIP |
| `buyer_tax_id_missing` | The client is a Polish business without one |
| `seller_vat_id_missing` | The entity has no VAT-UE number, for a business in the EU |
| `buyer_vat_id_missing` | That client has no VAT number |
| `buyer_country_missing` | The client has no country |
| `vat_status_missing` | The entity has no VAT status |
| `consumer_abroad` | See above |
| `advance_invoice` | The work is dated after the issue date. Advance invoices are not supported |
| `fx_rate_unavailable` | There is no NBP rate: fetching it failed, the NBP does not list the currency in table A, or the operator took the NBP out and the rate is not stored |
| `vat_charged_not_registered` | The client is set to a rate with VAT, and the entity is not registered |
| `exempt_limit_exceeded` | The invoice would take an exempt entity over the year's limit |

One refused client does not stop the others. The preview lists the refusals. It fetches nothing. An invoice whose rate is not stored yet is counted, with a line that issuing fetches the rate.

### VAT in the ledger

An invoice with VAT has its total with VAT. When it is paid with `invoice paid`, the bank gets the whole, the income accounts the net, and the VAT account the VAT. The VAT is booked in the invoice's currency. The amount in złoty is on the invoice. Open the VAT account in the ledger first.

### The exemption limit

For an exempt entity, the sales to Poland in a year are added up in złoty and compared with a limit: 240,000 zł for 2026 and for 2027. In the year of the "Business start" it is reduced by the days before it. A later year takes the latest one that Istota has, and the page says so.

From 80% there is a warning in the preview and a notice in the bell. Over 100%, the invoice is refused. **Only invoices in Istota count.** Sales that you invoiced elsewhere are not in the sum.

### The revenue register

Business > Revenue register lists the revenue for the flat-rate tax (ryczałt), of all years or of the one you select. It is made from the invoices that are not voided. Each year is numbered from 1. With all years, the VAT exemption above the list is that of the current year.

- The date is the earliest of the end of the sale, the issue date and the payment.
- Another currency is converted at the NBP's rate of the last working day before that date.
- A line without a ryczałt rate is marked "check".

The page uses only rates that are stored, and only one that is certainly the last before the date. A row without one has no amount in złoty and says so. The command fetches it, unless the operator took the NBP out.

The CSV has the columns of a JPK_EWP file in their order. **It is a table for you or your accountant, and not a JPK file that can be filed.**

## Older installs

Work that an older release kept in `invoices/work/{year}.toml` is moved into the database at the first use. The files stay beside it as `{year}.toml.migrated`. If a file cannot be read cleanly, nothing is moved, and every page and command answers `work log migration blocked` with the reason. The operator then runs `istota money work backfill-ids -u USER`, checks with `istota money work migrate -u USER --dry-run`, and runs it without `--dry-run`.

The renamed files matter when `money.db` is restored from a backup that is older than the move. The database then does not know of it, and the import refuses rather than start empty. Rename each `{year}.toml.migrated` back to `{year}.toml` and run `istota money work migrate` again.

An invoice that was voided before the move has no record, and its number is a gap. `istota money invoice record-void` writes one from the details you give.

## Used by

- [How to send an invoice](../../how-to/records/send-an-invoice.md)
- [How to schedule invoices](../../how-to/records/schedule-invoices.md)
- [How to match payments to invoices](../../how-to/records/match-payments-to-invoices.md)
- [How to issue Polish invoices](../../how-to/records/issue-polish-invoices.md)
