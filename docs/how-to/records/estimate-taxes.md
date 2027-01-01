---
sidebar_label: Estimate taxes
---

# How to estimate taxes

This guide shows you how to get an estimate of the next quarterly tax payment of a self-employed person in the United States. No other country is covered. You need a ledger with your income and expenses, last year's return, and no terminal.

**It is an estimate and no tax advice, and Istota pays and files nothing.** It leaves out credits, investment income, local taxes and more. Read [what it covers](../../reference/modules/money-tax.md#what-it-covers) before you rely on it, and check the amount with the IRS and your state. If something on the list applies to you, the figure can be far off.

## Say who you are

1. Open Money > Taxes. If it says "No tax configuration found", choose Set up taxes. Else open Money settings > Taxes.
2. Set the filing status. **It is "married filing jointly" until you change it**, which makes the tax of a single person too low.
3. Set the tax year and the state. Read the warnings beside the rates. If it says that no figures for your year are bundled, the estimate uses another year's. To type the right brackets and standard deduction, from the authority's own page, choose Edit on the rates card. That saves at once, and Revert brings the bundled figures back. The limit for Social Security changes each year too, and is on the card Payroll rates.
4. Under "Last year's return", enter the total federal tax, the state tax, and the adjusted gross income. Without them the required payment can come out higher than needed.
5. Choose Save changes.

## Say which income counts

1. In Money settings > Ledgers, open the ledger of your business and switch on "Use for tax calculations". Save.
2. Back in Money settings > Taxes, under "Accounts counted as self-employment", tick the income accounts and the expense accounts of the business. Tick "With its subaccounts" where it applies.
3. Read the list "Not counted". A forgotten expense account makes the estimate too high, and a forgotten income account too low.
4. Save.

An account that you add later is not counted by itself. The page tells you when it has entries.

## Fill in the rest

On Money > Taxes, under Inputs, enter for you, and for your spouse on a joint return:

- wages and withholding of this year so far, from the last pay slip
- "Social Security wages", if box 3 differs from box 1
- "W-2 employment months", if the job does not last all year
- your spouse's own self-employment income after expenses
- under Payments, the estimated payments already made for this tax year

The figures are saved as you type. **They stay as they are until you change them**, so enter new ones before each payment. The ledger is read again each time.

## Read the answer

"Total due this quarter" is what the estimate asks for by the next date. The dates are 15 April, 15 June, 15 September and 15 January, and are moved by weekends and holidays, which the page does not show. Your state's may differ.

Before you pay, look at these:

| If | Then |
|---|---|
| The page warns of a loss that is multiplied up | The year is estimated from a bad start. If you expect it to recover, pay more |
| Most of your income came early this year | The page assumes that it goes on. A lower payment may be allowed by the annualized method of Form 2210, which it does not work out. Ask a tax adviser |
| The basis is this year's tax | The amount rises when your income does. Look again before each date |
| "Projected balance at filing" is much higher than "Still required this year" | You may owe the rest with your return. Put it aside |
| It says that a currency has no rate | Nothing was estimated. Ask the bot to fetch exchange rates |

"Where these rates come from" names the source and date of the tables.

## Pay, and note it

Pay on the site of the IRS and of your state. Then add the amount to "Federal estimated paid" and "State estimated paid". **Without this, the next estimate asks for the same money again.**

If you also book the payment in the ledger, do not tick its account as an expense of the business.

## For the operator: the command line

The command changes the settings. It prints no estimate.

```bash
istota money tax set -u alice --filing-status single --tax-year 2026 --state IL
istota money tax set -u alice --enable-qbi-deduction
istota money tax accounts -u alice
```

The second turns on the deduction for qualified business income, which has no switch on the page. Turn it on only if the user qualifies. The third lists which accounts count.

The bot can read and change which accounts count. It cannot give you the estimate itself, so use the page.

## Check that it worked

The page names your ledger beside "SE income", and the amount is the net profit of the counted accounts in the finished months. The status and the year under the inputs are yours. No notice says that income or a state is not counted.

## Related

- [What the estimate reads, covers and leaves out](../../reference/modules/money-tax.md)
- [How to import bank transactions](import-bank-transactions.md)
