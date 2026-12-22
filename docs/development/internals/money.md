# Money

This page covers the code of the money module, `src/istota/money/`. The user-facing behaviour is in [Money](../../reference/modules/money.md), [transactions](../../reference/modules/money-transactions.md), [invoicing](../../reference/modules/money-invoicing.md) and [taxes](../../reference/modules/money-tax.md). Those pages carry no source paths. `tests/test_docs_inventories.py` holds some of their tables to the code.

## Surfaces

The same operations are on the web (`money/routes.py`), in the operator's command (`cli_money.py`, which dispatches the older verbs to the Click commands of `money/cli.py`) and in the skill (`skills/money/`, in process through `CliRunner`). Each verb with a web twin calls the function that its route calls: `intake_ops.py` for imports and review, `config_store.py` for settings. `skills/money/skill.md` has the skill's verbs, and is the one place to describe them.

## Reading a ledger

Ledgers are read outside the sandbox, by the web process, the skill and the scheduler, while a task can write the folder. `core/bean_guard.py` therefore refuses a ledger that could run code or read past its folder: a plugin other than Beancount's own by exact name, `insert_pythonpath`, `documents`, a non-literal config for the four plugins that evaluate one, and an include outside the folder. No pickle cache is read or written. Load a ledger only through `bean_guard`.

`core/ledger_reader.py` answers a page's queries from one parse and keeps the answers in memory, with the size, mtime and ctime of every file that was opened. No writer clears that cache. A ledger with a wildcard `include` is read afresh each time.

## The transaction store

`core/intake.py` stages a file, previews it, commits it and books it. A Monarch sync skips the staging and shares the planner. `sync_bookings` is the one function that writes entries, so a reclassification, a renamed tag and an undo all go through it. The store takes a connection and plain data; `intake_ops.py` loads the user's config, holds the import lock and queues the classifier.

An entry that Istota wrote has an `id:` in its metadata, by which it is found again. An `open` directive that an import wrote has `opened-by: "import"`, and is removed with the last entry that needs it.

The classifier's prompt, parser and apply step are in `classifier.py`, with no model call. `classify_requests.py` runs it in the daemon. A category that the model names has to be in the list it was given, and a keyword has to occur in the description. A statement conversion runs the same way through `convert_requests.py` and `core/conversion/`: for a table the model returns a layout and code reads the rows, and for a PDF each row's amounts have to be printed on its page.

Installs from before the store have Monarch profiles (`core/transactions.sync_monarch`). `monarch_intake.py` holds the store's sync, the switch and the backfill, which copies each ledger to `backups/<ledger>.pre-backfill-<date>.beancount` first.

## Renaming an account

`account_rename.py` changes the ledger files and a dozen columns of `money.db` as one change: the import lock, one write transaction, each ledger's lock, a rewrite of the include tree, and a `bean-check`. A failure restores the files and rolls back. A new column that holds an account name has to be added there.

## Exchange rates

`core/fx.py` stores each rate as its source publishes it, in `money_fx_rates`. No row is changed or deleted; an answer that differs is logged as `fx_rate_conflict`. The scheduler's money job fetches, outside the task sandbox's allowlist, and records which days it has. It reaches back to the oldest foreign posting, a year at most, and 10 days without one.

`fx-prices.beancount` is written from the table. Beancount inverts a price and does not chain two, so for a pair that is foreign to the source on both sides a derived price is written, with the source `NBP cross`. The include is added to a ledger only when it adds no new error. Beancount refuses a file that is read twice, so a ledger that includes another gets the prices through that one.

`fx.rate_before` is the rate of a Polish invoice. It fetches by itself at issue, and only reads the store in a preview.

## Invoices

`work.py` holds work entries and invoices in `money.db`, and is the only way to them. An entry is invoiced while it has an active line, and a partial unique index allows one. A number's row is never deleted. The PDF is written first and removed if the transaction fails. What an invoice bills, its income split and its Polish tax content are stored at issue as snapshots. The labels of a Polish invoice are fixed wording in `core/invoice_labels.py` and no model translates them.

`work_migrate.py` imports the old year files once. It reads back what it wrote and compares it field by field before it commits.

Payment matching (`core/invoice_matching.py`, `invoice_review.py`) runs once after all sync profiles, and not once for each. With one pass per profile, two profiles could each book a payment that fits the same invoice, and their order would decide. It compares with the detection ledger, so that a payment booked before its invoice is still found. An entity whose saved ledger or account is no longer valid is listed under `invoice_matching.skipped`, and the sync goes on.

An imported invoicing config has `payment_detection_enabled`, `payment_detection_ledger` and `payment_detection_income_account` under `[companies.<key>]`. A merge keeps fields that are left out, and `--replace` sets them to their defaults.

## Yearly figures

Rates and limits are data with a source and a check date, and never constants in code:

| File in `money/data/` | Holds | Read by |
|---|---|---|
| `tax_rates.json` | Federal and state brackets, payroll rates, safe harbor rules, instalments | `core/tax_data.py` |
| `pl_vat_limits.json` | The Polish exemption limit for each year | `core/vat.py` |
| `portfolio_classifications.json` | Asset classes of common symbols | `portfolio.py` |

**A new year is a change of the data file**, with the document it was taken from. A year that is missing falls back to an earlier one and the page says so. It never passes silently, because the user sends the result to an authority. After such a change, correct the years in [taxes](../../reference/modules/money-tax.md#tax-years) and the limit in [invoicing](../../reference/modules/money-invoicing.md#the-exemption-limit). A test compares them.

An unknown state gives a reason (`no_income_tax`, `no_brackets`, `unknown_state`), so that the page shows no state column instead of a zero.
