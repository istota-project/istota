---
sidebar_label: "Money: taxes"
---

# Money: taxes

Money > Taxes estimates the quarterly payment of a person in the United States who is self-employed: federal income tax, self-employment tax and the income tax of one state. No other country is covered.

**It is an estimate. It is no tax advice, no tax return and no payment, and Istota sends nothing to any tax authority.** Check each figure with the IRS and your state before you pay.

## What it reads

| Figure | From |
|---|---|
| Your self-employment income | The one ledger that is set to "Use for tax calculations", and in it only the accounts that you tick. With no ledger or no account, it is 0 and the page says so |
| Your wages, withholding, estimated payments made | You type them on the page. They are kept, and nothing updates them |
| Your spouse's wages, withholding and self-employment income | You type them. Counted on a joint return only |
| Last year's tax and adjusted gross income | You type them in Money settings > Taxes |
| Filing status, tax year, state | Money settings > Taxes. **Unless changed: married filing jointly, 2026, no state** |
| Tax rates | Tables that come with Istota. No rate is fetched. You can override each |

The ledger is read in US dollars. Income in another currency is converted at each entry's own day. Without a rate the estimate stops with an error and names the currency.

Money that is booked nowhere is not in the estimate, such as an invoice that was only [marked paid](money-invoicing.md#payments) on the page. Accounts with entries this year that are not counted are named on the page.

## What it covers

| Filing status | Name in the command |
|---|---|
| Single | `single` |
| Married filing jointly | `mfj` |
| Married filing separately | `mfs` |
| Head of household | `hoh` |

Married filing jointly adds the spouse's figures. The other three leave them out. Kentucky, Michigan and Pennsylvania have no rates of their own for a head of household, and the single ones are used.

| Included | |
|---|---|
| Federal income tax | On wages and self-employment income, less the standard deduction |
| Self-employment tax | For each spouse on their own income, with the limit for Social Security shared with their wages |
| Additional Medicare tax | 0.9% above the limit for the filing status |
| State income tax | For [some states](#states) |
| Qualified business income deduction | **Off, and there is no switch for it on the page.** The operator turns it on with `istota money tax set --enable-qbi-deduction`. While it is off, the estimate can be too high for a business with a profit |

| Not included |
|---|
| Interest, dividends, capital gains, rent, pensions and every other kind of income |
| Local and city income taxes |
| Tax credits, the alternative minimum tax, and exemptions that phase out |
| The deductions from 2025 on for tips, overtime and seniors, and the charitable deduction without itemizing |
| Itemized deductions |
| Whether you qualify as head of household |
| Rules for separate returns: when one spouse itemizes, lost credits, Social Security benefits, community property |
| Special state rules, credits and deductions |

## Tax years

| Figures | Years in the tables |
|---|---|
| Federal | 2025, 2026 |
| California | 2025 |
| Every other state below | 2026 |

For any other year the page takes the nearest one before it, or the first one there is, and warns: "No 2027 figures are bundled. Showing 2026 figures instead". **The estimate is then wrong wherever the law changed.** For California that is so for 2026. It also warns when the figures were last checked before the tax year began. Each set names its source and the day it was checked.

## States

| State | Tax is figured on | Share of this year's tax | Share of last year's tax |
|---|---|---|---|
| `CA` | Federal adjusted gross income | 90% | 100%, or 110% |
| `CO` | Federal taxable income | 70% | 100%, or 110% |
| `GA` | Federal adjusted gross income | 70% | 100% |
| `IA` | Federal taxable income | 90% | 100%, or 110% |
| `IL` | Federal adjusted gross income | 90% | 100% |
| `IN` | Federal adjusted gross income | 90% | 100%, or 110% |
| `KY` | Federal adjusted gross income | 90% | 100%, or 110% |
| `LA` | Federal adjusted gross income | 90% | 100% |
| `MI` | Federal adjusted gross income | 90% | 100%, or 110% |
| `NC` | Federal adjusted gross income | 90% | 100% |
| `PA` | Gross pay and self-employment income | 90% | 100% |

The two shares are for the [payment required in the year](#the-payment). It is 110% when last year's adjusted gross income was over 150,000 dollars, or 75,000 for married filing separately. California, Iowa and Kentucky measure it on the state's own figure. In California last year's tax cannot be used at all when this year's income is 1,000,000 dollars or more, or 500,000 for married filing separately.

| Another state | What the page shows |
|---|---|
| One without an income tax: `AK`, `FL`, `NV`, `NH`, `SD`, `TN`, `TX`, `WA`, `WY` | Federal only, and that the state has none |
| Any other | Federal only, until you enter the state's brackets in the settings |

A state's due dates, its smallest amount for which payments are due, and its conditions on last year's tax are not checked. Iowa's dates, for example, are not the federal ones.

## How the year is projected

Your income of the finished months is multiplied up to twelve. After five months the figure is times 12/5. The month that is still running is shown on its own line and is not in the estimate. January is an exception: it counts as a whole month from its first day, so a January estimate is rough.

| Payment | Due, federal | Counts at most the income of |
|---|---|---|
| Q1 | 15 April | January to March |
| Q2 | 15 June | January to May |
| Q3 | 15 September | January to August |
| Q4 | 15 January | The whole year |

The page picks the payment by today's date in your time zone. A date moved by a weekend or a holiday is not taken into account.

**A loss is multiplied up as well.** A loss of 6,000 dollars after three months counts as 24,000 for the year. If the business recovers, the tax of the year is higher than the estimate, and the payments shown can be too low. The page warns while this is so.

**Uneven income is not figured period by period.** The estimate has one income figure, the year so far, and takes it as even over the year. So each payment comes out as the regular equal one. If you earned most of it early and expect less, the annualized income method of Form 2210 can allow a lower payment than the page shows. Istota does not work that out.

Wages are projected in the same way, up to the number of months you give as "W-2 employment months".

## The payment

| Line | Is |
|---|---|
| Required annual payment | The smaller of 90% of this year's tax and 100% of last year's, or 110% above the income limit. A state uses its own shares |
| Due this quarter | What of it should be paid by this date, less withholding and what you paid already |
| Still required this year | The rest of it for the year. Paid on time, it avoids the federal underpayment penalty **if the figures are right** |
| Projected balance at filing | The whole tax less what is paid. This can still be due with the return when the line above is 0 |

Without last year's tax, the 90% count alone. With it and without last year's adjusted gross income, 110% is assumed. Where 90% of this year is the basis, the payment rises with the projection.

Withholding counts as paid in equal parts on each date. Payments are 25% for each date. For California they are 30%, 40%, 0% and 30%.

## Used by

- [How to estimate taxes](../../how-to/records/estimate-taxes.md)
