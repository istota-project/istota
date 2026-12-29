---
name: money
triggers: [accounting, ledger, beancount, invoice, invoicing, expense, transaction, balance, tax, wash sale, bookkeeping, finances, billing, receivable, work log, work entry, monarch, sync-monarch, money, moneyman, portfolio, positions, holdings, allocation, asset class, brokerage]
description: Accounting operations (ledger, invoicing, transactions, work log, investment portfolio); runs in-process via the vendored money package
cli: true
env: [{"var":"MONEY_USER","from":"user_id"},{"var":"MONARCH_SESSION_ID","from":"secret","service":"monarch","key":"session_id","sensitive":true,"fallback_var":"MONARCH_SESSION_ID"},{"var":"MONARCH_CSRFTOKEN","from":"secret","service":"monarch","key":"csrftoken","sensitive":true,"fallback_var":"MONARCH_CSRFTOKEN"}]
egress: local
---
# Money Accounting Operations

Accounting operations via the in-process `money` package. Supports ledger queries, transaction management, invoicing, and work log tracking.

This is now an in-process facade: no subprocess, no HTTP. The skill imports the vendored `money` package directly and invokes its Click CLI in-process.

Multiple ledgers can be configured. Use `--ledger NAME` to select which ledger to operate on. Without the flag, the default ledger is used.

## CLI commands

Run `istota-skill money --help` (or `istota-skill money <subcommand> --help`) to see the live argument list; the examples below cover the common cases but flags evolve.

```bash
# List available ledgers
istota-skill money list

# Validate ledger
istota-skill money check [--ledger NAME]

# Show account balances
istota-skill money balances [--ledger NAME] [--account PATTERN]

# Run a BQL query
istota-skill money query "SELECT date, narration, account, position WHERE account ~ 'Expenses:Food' ORDER BY date DESC LIMIT 10" [--ledger NAME]

# Generate financial reports (a balance sheet with --year is the balance at the end of that year)
istota-skill money report income-statement [--year YYYY] [--ledger NAME]
istota-skill money report balance-sheet [--year YYYY] [--ledger NAME]

# Show open lots for a security (experimental — operator must enable `money_tax`)
istota-skill money lots SYMBOL [--ledger NAME]

# Detect wash sale violations (experimental — operator must enable `money_wash_sales`)
istota-skill money wash-sales [--year YYYY] [--ledger NAME]

# Add a transaction
istota-skill money add-transaction --date 2026-02-01 --payee "Whole Foods" --narration "Groceries" --debit Expenses:Food --credit Assets:Bank:Checking --amount 85.50 [--currency USD] [--ledger NAME]

# Edit a transaction by its stable id (recategorize, fix payee/narration/date/amount).
# Locate the id from the transaction list. --account and --position change one posting and
# require --old-account naming it (add --old-position when that account is on several legs);
# without it the edit is refused. Payee, narration and date edits need neither.
# Re-validated with bean-check; rolls back if the edit unbalances the entry.
istota-skill money edit-transaction --id <id> [--old-account Expenses:Food [--old-position "85.50 USD"] [--account Expenses:Food:Restaurants] [--position "-12.50 USD"]] [--payee NAME] [--narration TEXT] [--date YYYY-MM-DD] [--ledger NAME]

# Backfill stable ids onto legacy transactions (one-time, idempotent; runs automatically)
istota-skill money backfill-ids [--ledger NAME]

# Rename an account and its subaccounts in a ledger and in every money store.
# Run --dry-run first and show the user the counts. NEW keeps OLD's root (Assets, Expenses, ...).
# --merge folds OLD into an account the ledger already has; --all-ledgers also renames
# every other ledger whose files use OLD (needed when a shared setting names OLD).
istota-skill money rename-account OLD NEW [--ledger NAME] [--merge] [--all-ledgers] [--dry-run]

# Sync from Monarch Money: into the transaction store for a user on it (every new user), else each profile's ledger
istota-skill money sync-monarch [--dry-run] [--ledger NAME] [--no-match-invoices] [--tolerance 5]

# Read or set which beancount account a Monarch category posts to
istota-skill money monarch-category-map list (--global | --profile NAME)
istota-skill money monarch-category-map set (--global | --profile NAME) --category "Internet Services (Reimbursed)" --account Expenses:Internet-Services

# The rules that classify every import, and the categories they classify into
istota-skill money transaction-rules list [--source monarch-api] [--origin user] [--search TEXT] [--enabled-only]
istota-skill money transaction-rules set --source "" --when description:contains:GITHUB --then rename:GitHub --then "category:Business › Software" --then tags:business
istota-skill money transaction-rules set --id 7 --then book:business:posting:Expenses:Business:Tools
istota-skill money transaction-rules set --source "" --when description:contains:VERIZON --then "split:50%;tags=business|rest"
istota-skill money transaction-rules delete --id 7
istota-skill money transaction-rules test --ledger personal --source monarch-api [--description TEXT] [--payee NAME] [--category NAME] [--subcategory NAME] [--type TYPE] [--account NAME] [--ledger-account ACCOUNT] [--notes TEXT] [--amount -12.00] [--tag TAG]
istota-skill money transaction-rules preview --source "" --when description:contains:GITHUB [--when ...] [--since YYYY-MM-DD] [--limit N] [--offset N]
istota-skill money transaction-rules coverage [--field category|account] [--limit 500] [--profile NAME]
istota-skill money transaction-rules apply --id 7 [--include-user] [--limit 100] [--offset 0] [--confirm TOKEN]
istota-skill money categories list [--active-only]
istota-skill money categories add --name Dining --group Food --kind expense [--account Expenses:Food:Dining] [--note TEXT] [--ledger-account business=Expenses:Business:Meals]
istota-skill money categories update --id N [--name NAME] [--group GROUP] [--kind KIND] [--account ACCOUNT] [--note TEXT] [--ledger-account LEDGER=ACCOUNT] [--clear-ledger-account LEDGER]
istota-skill money categories archive --id N [--undo]
istota-skill money categories delete --id N
istota-skill money categories import-accounts --ledger personal --account Expenses:Dining:Lunch [--account ...]
istota-skill money tags list [--active-only]
istota-skill money tags add --name travel [--color neutral|danger|warn|success|info|partial] [--description TEXT]
istota-skill money tags update --name travel [--rename NAME] [--color COLOR] [--description TEXT]
istota-skill money tags archive --name travel [--undo]
istota-skill money tags delete --name travel
istota-skill money monarch-profiles list
istota-skill money monarch-profiles add --name business --ledger business [--lookback-days 30] [--default-account Assets:Bank:Business] [--recategorize-account ACCOUNT] [--include-tag TAG]
istota-skill money monarch-profiles update --name business [--ledger ...] [--lookback-days N] [--default-account ...] [--include-tag TAG] [--drop-include-tag TAG]
istota-skill money monarch-profiles remove --name business

# Import a standard CSV, a Fidelity Full View export, an OFX or QFX file, or a CSV or XLSX file with a saved layout: previews without --yes, imports with it
istota-skill money import-file /path/to/Transactions.csv [--source fidelity-fullview-csv|standard-csv] [--account "Example Card 4821"] [--map "ACCOUNT=Liabilities:Card"] [--limit N] [--offset N] [--yes]

# Import accounts: which ledger account an import's account (a Monarch account, a statement's account) books against
istota-skill money import-accounts list [--source monarch-api|fidelity-fullview-csv|standard-csv]
istota-skill money import-accounts add (--from-row ID | --source SOURCE --source-account ACCOUNT) (--ledger-account LEDGER=ACCOUNT ... | --disabled) [--label TEXT] [--starts-on YYYY-MM-DD] [--ends-on YYYY-MM-DD] [--replaces ID] [--monarch-account NAME] [--currency CODE] [--tag NAME ...]
istota-skill money import-accounts update --id N [--source-account ACCOUNT] [--label TEXT] [--ledger-account LEDGER=ACCOUNT] [--clear-ledger-account LEDGER] [--starts-on ...] [--ends-on ...] [--replaces ID] [--monarch-account NAME] [--currency CODE] [--tag NAME ... | --no-tags] [--enabled|--disabled]

# Imported transactions waiting for review: the web Review page's actions
istota-skill money review list [--flag any|possible_duplicate|unmapped_account|split_unfit|source_changed|source_missing|held|model_unsure|uncategorized|model|diverged] [--batch N] [--ledger NAME] [--limit 50] [--offset 0]
istota-skill money review summary
istota-skill money review show ID
istota-skill money review accept ID [ID ...]
istota-skill money review book-into ID [ID ...] --ledger NAME
istota-skill money review leave-out ID [ID ...] --ledger NAME
istota-skill money review duplicate ID --decision book|discard|replace
istota-skill money review reset ID --to ledger|rules
istota-skill money review classify-again
istota-skill money classify ID [--category "Group › Name"|ID|none] [--tags a,b] [--payee NAME] [--notes TEXT] [--skip|--no-skip] [--skip-ledger NAME] [--split PART --split PART ...|--no-split] [--dry-run]

# Imports already committed: list, retry a refused booking, undo a file import
istota-skill money import-batch list [--limit 20]
istota-skill money import-batch show BATCH [--rows [--limit 50] [--offset 0]]
istota-skill money import-batch retry BATCH
istota-skill money import-batch undo BATCH [--yes]

# Import a Monarch CSV straight into one ledger
istota-skill money import-csv /path/to/export.csv --account Assets:Bank:Checking [--tag TAG] [--exclude-tag TAG] [--ledger NAME]

# Run periodic money tasks (Monarch sync + exchange rates + invoice scheduler) — invoked by cron, but usable ad hoc
istota-skill money run-scheduled [--dry-run] [--skip-monarch] [--skip-fx] [--no-match-invoices] [--tolerance 5]

# Exchange rates: fetch what the ledgers need (the ECB, or NBP for zloty ledgers) into fx-prices.beancount
istota-skill money fx sync [--backfill-days N]
# Stored rates only (ECB unless --source NBP); --date gives the rate on or before the day and the last one before it
istota-skill money fx show [--source NBP|ECB] [--currency USD] [--date YYYY-MM-DD]

# Ryczałt revenue register (ewidencja przychodów) of a Polish entity; --format csv answers {"csv": "..."} in JPK_EWP's column order
istota-skill money revenue-register --entity jdg [--year 2027] [--format json|csv]
```

The register is derived from the entity's invoices on every read. A row's revenue date is the earliest of the sale's end, the issue date and the payment date, converted at the NBP rate of the last working day before it, and split by the lines' ryczałt rates. A row flagged `missing ryczałt rate` (under `?`) needs the rate set on its service; tell the user, since an unclear record lets the tax office apply the highest rate. `exempt_limit` is how much of the year's VAT exemption limit (art. 113) an exempt entity has used; an invoice that would cross it is refused as `exempt_limit_exceeded`, and the entity must switch to `registered` first.

A ledger holding a currency other than its operating currency, or with an import account in one, gets `include "fx-prices.beancount"` once the file has a rate, so BQL `convert()` and the tax estimate can convert those postings. Rates are stored as published (NBP: PLN per one unit, with the table number; ECB: units per one euro) and never changed.

All output is JSON with `status: ok|error`.

**Concurrency rule:** mutation commands (`add-transaction`, `edit-transaction`, `backfill-ids`, `rename-account`, `sync-monarch`, `import-csv`, `import-file`, `classify`, `review accept/book-into/leave-out/duplicate/reset/classify-again`, `import-batch retry/undo`, `import-accounts add/update`, `transaction-rules apply`, `run-scheduled`, `fx sync`, `work add/update/remove`, `invoice generate/paid/unpaid/void/record-void/create`, `monarch-category-map set`, `transaction-rules set/delete`, `categories add/update/archive/delete/import-accounts`, `tags add/update/archive/delete`, `monarch-profiles add/update/remove`, `tax pattern add/remove`, `portfolio import/delete-snapshot/classify/unclassify`, and `portfolio accounts` when it carries a `--set-*`/`--exclude`/`--include` flag) must be called sequentially, never in parallel. Running concurrent writes causes duplicate entries and race conditions. Read-only commands (`list`, `check`, `balances`, `query`, `report`, `lots`, `wash-sales`, `work list`, `work export`, `invoice list`, `monarch-category-map list`, `tax pattern list`, `transaction-rules list/test/preview/coverage`, `categories list`, `tags list`, `monarch-profiles list`, `review list/summary/show`, `import-batch list/show`, `import-accounts list`, `fx show`, `revenue-register`, `classify --dry-run`, `transaction-rules apply` without `--confirm`, `portfolio snapshots/summary/history/diff/symbol/classifications`, and bare `portfolio accounts`) are safe to parallelize.

## Adding transactions

Never manually type amounts into ledger files. Use CLI commands:

- **User tells you a specific amount**: use `add-transaction` with exact amount
- **Import a Fidelity Full View export, or any other bank or card statement**: use `import-file` (see Transaction import below); a statement in another format is first written as a standard CSV
- **Import from a Monarch export**: use `import-csv` or `sync-monarch` (syncs all profiles when no `--ledger` specified)
- **Check balances/transactions**: use `query` or `balances`
- **A booked transfer missing from the web Transactions page**: with no account selected the page lists only income and expenses, so an entry between the user's own accounts (a transfer, a card payment) is not there unless the ledger shows transfers (`show_transfers` in `list`). Check the ledger with `query` before calling a booking failed. The user turns it on with "Show transfers in Transactions" on the ledger's settings page

## Monarch category mapping

`sync-monarch` decides which beancount account a transaction posts to from the Monarch category. A category with no mapping falls back to `Expenses:Uncategorized:<slug>` (`Income:Uncategorized:<slug>` for money coming in, unless Monarch types the category: an expense category stays under Expenses, an income one under Income, a transfer goes to `Equity:Transfers:Uncategorized:<slug>`), which parses but is rarely where it belongs, so a recurring category is worth mapping once instead of correcting each transaction it produces.

```bash
istota-skill money monarch-category-map list --global
istota-skill money monarch-category-map set --global --category "Internet Services (Reimbursed)" --account Expenses:Internet-Services
```

The scope flag is required. `--global` is the map every profile falls back to; `--profile NAME` is one profile's own map, which wins over the global one for that ledger. Give `--category` exactly as Monarch spells it, punctuation included; the lookup falls back to a case-insensitive match but nothing else.

`--account` must be an account beancount accepts: two or more components separated by `:`, holding only letters, digits and dashes, with the first component starting with an uppercase letter and later ones with an uppercase letter or a digit. An account it cannot parse is refused here rather than reaching the ledger, where it would break every later read of that file rather than just its own entry. `set` overwrites an existing mapping; removing one is an operator command (`istota money monarch category-map unset`) and is not available here. Once the user has converted their Monarch category rules into categories, `set` is refused: change the category's account for that ledger with `categories update --ledger-account LEDGER=ACCOUNT` instead.

Setting a mapping does not move transactions already in the ledger. Correct those with `edit-transaction`, which stamps `edited:` so the next sync leaves them alone.

**The category map is one view of the transaction rules**, not a store of its own. `monarch-category-map` reads and writes the rules that have one condition and one account; `transaction-rules` is the whole thing. A plain category mapping is still shorter to type through the map.

## Transaction rules and categories

Rules classify every imported transaction into a category, and the category decides the account. A rule has one or more conditions, all of which must match, and one or more actions. It applies to every source unless it names one, so a CSV import and an API sync of the same transaction classify the same way.

```bash
istota-skill money categories list
istota-skill money transaction-rules list --origin user
istota-skill money transaction-rules set --source "" \
  --when description:contains:GITHUB --when amount:gt:5 \
  --then rename:GitHub --then "category:Business › Software" --then tags:business
istota-skill money transaction-rules test --ledger personal --source monarch-api \
  --description "GITHUB INC 4471" --amount -12.00
```

**Conditions** are `--when FIELD:OP:VALUE`, repeatable. Text fields are `description` (the original statement text), `payee`, `category`, `subcategory`, `type`, `account`, `notes` and `tag` (any of the transaction's tags), with `exact` (case-sensitive), `iexact`, `contains` or `starts_with`. `amount` compares the absolute value with `eq`, `gt`, `gte`, `lt`, `lte`, or `between` written `amount:between:10..50`; `direction:is:debit` or `direction:is:credit` gives the sign. `ledger_account` is the account the row books against in the household ledger (the ledger that takes everything): its import account's mapping there, else the route's default contra, the same whichever source sent the row. `ledger_account:starts_with:Assets:Example-Bank:` covers every account at that bank from Monarch and Fidelity at once, where `account` would need one rule per source account id. Remapping an import account changes what it matches. Conditions always see the source's values, never another rule's rename.

**Actions** are `--then`, repeatable: `rename:PAYEE`, `category:LABEL`, `tags:A,B`, `notes:TEXT` (the entry's narration), `skip` (not booked anywhere), `skip:LEDGER` (not booked into that ledger), `book:[LEDGER:]posting|contra:ACCOUNT`, an explicit account that beats the category's, and `split:PART|PART...`. A category is named by its label from `categories list`, `Group › Name` (`>` works for `›`), or by its name alone when only one category has it; an ambiguous name is refused with the ids it could mean. A new tag name creates the tag, in a split part too. An account must be one beancount accepts, as for the category map.

**Split rules.** `--then split:` takes the parts `classify --split` takes (see Splits under Review below), separated by `|`, so a recurring bill splits itself on every import:

```bash
# Half of every phone bill into the business ledger, through that ledger's route tag
istota-skill money transaction-rules set --source "" --when description:contains:VERIZON --then "split:50%;tags=business|rest"
```

The first matching rule with a split decides it, as for a category. A split rule is always firm: `--hint` with a split is refused, and a shipped or suggestion-only rule never splits a row. A `category` action on the same rule sets the row's category, which parts with none of their own take; a `book` posting for a ledger puts every part in that ledger on that one account. A rule whose fixed amounts add up to more than a charge leaves that row booked nowhere new, flagged `split_unfit`. `test` shows each ledger's share under `shares`, against the `--amount` given or a made-up -100.00 when it is 0. Set a split rule only when the user asked for one, as for `classify --split`, and run `test` and `preview` first. A refusal about a part names the action and the part (`--then 2, part 1: ...`).

**Suggestions.** `--hint` makes a rule a suggestion: when it is confident, the background classifier may replace its category or payee and add tags. Rules are firm by default and `--no-hint` makes one firm again; `set --id` keeps the stored value when neither is given. Use `--hint` for a rule keyed only on the source's category, and leave a merchant, description or account rule firm. `list` shows `hint` on each rule (shipped rules are always hints) and `test` marks each hit with `hint`.

**Order** is `--priority`, lower first, 100 by default. One pass runs over the rules, and each slot (payee, category, narration, each ledger's skip and accounts) is taken by the first rule that matches. Tags are the exception: every matching rule's tags are added. A `skip` everywhere ends the pass. `list` returns rules in evaluation order. With no category and no `book`, the posting account falls back to `Expenses:Uncategorized:<slug>` for money going out and `Income:Uncategorized:<slug>` for money coming in, or for a Monarch row by its category's type (expense, income, or transfer to `Equity:Transfers:Uncategorized:<slug>`), and the contra account to the profile's default account (or the CSV import's `--account`).

**Source** must be sent on a create: `--source ""` is any source, `monarch-api` a sync, `monarch-csv` a file import. The widest scope has to be chosen rather than arrived at by saying nothing.

`set` creates a rule, or changes one when given `--id`. On a change, `--when` replaces every condition, `--then` replaces every action, and anything not named keeps its value. A second rule with the same source and conditions is refused, naming the existing rule's id: pass it as `--id` to add the action there. A refused clause is named by position (`--then 2: ...`). `delete --id N` removes a rule; prefer `set --id N --disable` when the user may want it back.

`test` classifies a transaction you describe, books it for `--ledger`, and returns the classification, the two accounts and a trace of every rule considered, including the ones whose slot another rule had already taken. `booking` is null when the transaction is skipped in that ledger. `contra` is null when no rule books one, and `contra_source` is then `import_default`: the import's own contra account applies (a Monarch profile's account map, then its default account; a Fidelity export's mapped account; a CSV import's `--account`). That is the normal case, not an error. It imports nothing. Use it before a sync when a rule is not behaving as expected.

**Check a rule against past imports before saving it.** `preview` takes the `--source` and `--when` clauses you would give `set` and runs them over every stored row (Monarch syncs and the transaction store together), or over the rows dated on or after `--since`. It returns `matched` (every stored row the conditions match, including rows the user classified by hand, which applying a rule leaves alone), `scanned`, and one page of `examples`, newest first, with their date, payee, amount and the account each posted to, beside `total`, `offset` and `limit`. The page is ten matches unless `--limit` says otherwise (at most 500); while `offset + limit` is below `total`, run it again with `--offset` to see the rest. A pattern that matches far more than the user meant shows up here. It writes nothing.

**Find what Monarch syncs are not categorizing.** `coverage` lists the distinct source categories recent Monarch syncs carried (`--field account` for source accounts), how often each appeared, when it was last seen, the account the newest one posted to and its category label. `untraced` counts synced rows that carried no source category. A value posting to `Expenses:Uncategorized:...`, `Income:Uncategorized:...` or `Equity:Transfers:Uncategorized:...` is the one to propose a rule for. It reads Monarch's synced rows only: an empty answer says nothing about Fidelity imports, whose uncategorized rows `review list --flag uncategorized` shows. `--profile NAME` reads one Monarch profile's rows, since profiles book into different ledgers; `--profile ""` reads rows a profile-less sync wrote.

Rules the user wrote, rules migrated from the old Monarch maps and the shipped category rules are distinguished by `origin` (`user`, `migrated`, `seed`). Rules written here are `user` rules. Editing a rule does not move rows already imported until it is applied. `transaction-rules apply --id N` applies that rule's own actions to the imported rows its conditions match, and nothing else: other fields and other rules' work stay as stored. An action applies only where the rule would win its slot on an import, and a suggestion-only rule does not replace a category a firm rule or the classifier set. Without `--confirm` it is a dry run that writes nothing and answers `changed`, a `summary` (tags added, categories changed, booking moves per ledger, user rows touched and left), one page of `changes` (`--limit`, default 100, from `--offset`) and a `token`. Each change lists before and after for category, tags and payee, and under `bookings` every ledger whose posting or contra would move. **Page through every change** (`--offset` in steps of `--limit` until it reaches `changed`) and show the user what moves, especially `bookings` in a ledger other than the one they had in mind, before asking to confirm. Then run it again with `--confirm TOKEN`. If the rows changed since the preview it is refused, and a fresh dry run is needed. Rows the user classified are left alone. `--include-user` lets the rule add its tags to them (marked `user: true`) and still changes nothing else of theirs. Entries that did not come through the import (typed by hand, or booked by the old Monarch sync) are corrected with `edit-transaction`.

### Categories

`categories add` creates a category. Without `--account`, an expense or income category gets `Expenses:GROUP:NAME` or `Income:GROUP:NAME`; a transfer needs `--account`. `--ledger-account LEDGER=ACCOUNT` (repeatable) books it to another account in that one ledger. A category with the same group and name is refused, naming the existing id. The answer carries the new category's `id` and `label`, which `transaction-rules set --then category:LABEL` takes.

`update --id N` changes what it names and keeps the rest. `--ledger-account` sets one ledger's account and `--clear-ledger-account LEDGER` drops one. A new `--account` applies to new bookings only. `archive --id N` hides a category from pickers while rules keep using it; `--undo` brings it back. `delete --id N` is refused while any rule uses the category: the error says how many and `rule_ids` lists them, so change or delete those rules first. Prefer `archive` when the user may want it back.

`import-accounts --ledger NAME --account ACCOUNT ...` makes one category per account, named and typed from the account. Every account must be open in that ledger, or nothing is created and `field` names the first that is not (`accounts[1]` is the second). An account a category already books to, or whose derived name is taken, comes back in `skipped`.

### Tags

Tags are named by `--name`, stored lowercased. Give a tag a `--description` when creating it: the background classifier reads tag descriptions as guidance for when to apply them. `--color` is one of the badge colours shown. `update --name N` changes what it names. `--rename` carries the tag's rules, ledger routes and stored transactions with it, re-books their entries under the new name (`booking` in the answer), and rewrites the tag in every other ledger entry that carries it, hand-edited ones included (`entries`: `rebooked`, `in_place`, and `left`, each entry still carrying the old name with its ledger and a reason; tell the user about any in `left`); it is refused with `busy` while an import is running, and refused when another tag already has the name. `archive` and `--undo` work as for categories. `delete` is refused while a rule adds the tag or a ledger route names it, with `rule_ids` (and `ledgers`) in the error. A new tag name in `transaction-rules set --then tags:NAME` still creates the tag there, with no description.

### Monarch profiles

Profiles belong to the old Monarch sync, which books each profile's ledger straight from Monarch. A new user is on the transaction store and needs no profile: connecting Monarch under Money settings → Connections is all it takes, and each new Monarch account waits in Review for its import account. Adding a profile before that user's first store sync moves them back to the old sync, so do not add one to "set up Monarch". For a user on the old sync, a profile syncs Monarch transactions into one ledger. `add` needs `--name` and `--ledger`; `--default-account` is the contra account when no rule books one. `--include-tag TAG` (repeatable) limits the profile to rows carrying one of those Monarch tags, spelled as Monarch spells them; with none set, every row syncs. `update --name N` changes what it names, adds `--include-tag`s and removes `--drop-include-tag`s, and is refused for a name that does not exist. `list` shows each profile with its `include_tags`. Each profile syncs by its own include tags alone; `global_include_tags` is used only by a sync with no profiles at all. Excluding a tag is a rule, not a profile setting: `transaction-rules set --source monarch-api --when tag:iexact:Personal --then skip`. `remove` deletes a profile and the category and account maps only it held. Profiles change rarely; confirm with the user before adding or removing one.

## Transaction import

A Fidelity Full View export (the CSV from its Spending page) or a standard CSV (below) is imported into a store of transactions and booked from there into every ledger it routes to: the ledger that takes everything, and a ledger that takes transactions with a tag (such as `#business`) when the rules give it that tag. Each transaction is classified once, by the rules, and each ledger gets its own entry with that ledger's accounts. Importing the same file twice, or an export that overlaps an earlier one, books nothing twice.

```bash
istota-skill money import-file /path/to/Transactions.csv
istota-skill money import-file /path/to/Transactions.csv --map "Everyday Card (Example Bank)=Liabilities:Example:Everyday" --yes
```

Run it without `--yes` first. That imports nothing and answers with a preview: how many rows are new, already imported, possible duplicates or before an account's start date, the accounts the file names that are not mapped yet, and one page of rows with the classification each would get, beside `total`, `offset` and `limit`. The page is 20 rows unless `--limit` says otherwise (at most 500). While `offset + limit` is below `total`, page through the rest with `--offset` before asking the user to confirm, so nothing they approve went unseen. Show the user that preview and ask before running it again with `--yes`. An account not mapped yet must be given with `--map ACCOUNT=ACCOUNT`, the account exactly as the file names it and the beancount account it is booked against in the ledger that takes everything; a commit with an unmapped account is refused and names it. Per-ledger accounts, start dates and accounts not to import are set with `import-accounts` (below) or on the web Ledgers settings page.

A row no user rule classified is booked with the category Fidelity gave it, or to `Expenses:Uncategorized:<slug>` (`Income:Uncategorized:<slug>` for money coming in), and may be refined later by a background classifier. Rows that need a look are flagged: `possible_duplicate` (near a row already imported or a Monarch booking; not booked until decided with `review duplicate` or on the web Review page), `held` (the classifier tagged it for a tagged ledger; booked there once the user accepts it), `model_unsure`, `uncategorized`, `model` (changed by the classifier), `diverged` (its entry was edited or deleted in the ledger by hand), and for Monarch rows `unmapped_account` (its Monarch account has no import account yet; booked once it is mapped with `import-accounts add`), `source_changed` (Monarch changed a row the user classified, or one whose entry is the user's to correct) and `source_missing` (Monarch no longer returns it; nothing was removed). `split_unfit` means the row's split has fixed amounts that add up to more than the transaction (the amount changed, or a rule's fixed part is larger than this charge); the row is booked nowhere new and its existing entries stay as they are until the split fits. `review show ID` has the total and the fixed sum under `review_detail.split_unfit`; fix it with `classify ID --split ...` or `--no-split`.

`review list` reads those rows, newest first, with their bookings per ledger. `classify ID` sets the user's own classification of one row and rewrites, adds or removes its entry in every ledger to match; rules and the classifier leave it alone from then on. `--category` takes a label from `categories list`, an id, or `none`; `--tags ""` clears the tags; `--skip` books it nowhere. A recurring merchant is better handled by a rule (`transaction-rules set --source fidelity-fullview-csv ...`, `--source standard-csv` for a standard CSV's rows, or `--source ""` for both) than by classifying each row. `classify ID ... --dry-run` answers with the entry each ledger would get and writes nothing.

**Splits.** `--split PART`, given two or more times, books parts of one transaction differently; it replaces the row's split, and `--no-split` books the whole amount again. A part is its share, then optional `;KEY=VALUE` items: the share is a percentage of the whole (`50%`), a fixed amount written positive (`40.00`), or `rest`, and exactly one part is `rest`, which takes what is left and every odd cent. `category=` takes a label or an id, `tags=` adds comma-separated tags to the row's for that part, `skip=` keeps that part out of the comma-separated ledgers. A part with none of these is booked as the row is. Each ledger books the parts its route takes as one entry, so a part tagged with a tagged ledger's route tag puts that share alone into that ledger:

```bash
# Half the phone bill is a business cost: the business ledger books 50%, the household ledger the whole
istota-skill money classify 412 --split "50%;tags=business" --split rest --dry-run
# One receipt, three categories
istota-skill money classify 413 --split "62.40;category=Food › Groceries" --split "18.99;category=Home › Supplies" --split "rest;category=Shopping › Electronics" --dry-run
```

Set a split only when the user asked for one: a share booked into the tax ledger is an amount they report. Run it with `--dry-run` first, show the user each ledger's entry, and run it again without `--dry-run` once they agree. Fixed amounts that add up to more than the transaction are refused, and a refusal about a part names it (`--split 2: ...`).

The other actions are the web Review page's, with the same results. Each bulk verb takes several ids, so "select all and accept" is `review list --flag held --limit 500`, then `review accept` with every id it returned; a bulk answer lists each row's flags and per-ledger bookings in short form, and `review show ID` gives the whole row. Read `booking.failed` in every write's answer: a ledger named there refused its write (a failed bean-check), and `import-batch retry BATCH` books that batch again once the ledger is fixed.

- `review accept` confirms rows as classified. It clears their flags (not a possible duplicate's or an unmapped account's), books a hold the classifier caused, and on a `diverged` row keeps the hand edit. It does not release a hold before a ledger's start date or near an old Monarch entry; that is `book-into`.
- `review book-into IDS --ledger L` books rows into a ledger they are held or left out of, and keeps them there. `review leave-out IDS --ledger L` keeps them out of that ledger for good. Both refuse, changing nothing, when one row does not route into the ledger or its entry there is the old Monarch sync's.
- `review duplicate ID --decision book|discard|replace`: `book` books it as a new transaction, `discard` keeps it out of every ledger, `replace` is for a row Monarch re-created under a new id (the new row books, the old one is skipped). Read `duplicate_of` in `review show` before deciding, and ask the user when it is not clear.
- `review reset ID --to ledger` rewrites an entry edited or deleted in the ledger by hand back to what the store says. `--to rules` drops the user's own classification and lets the rules and the classifier decide again.
- `review classify-again` sends rows the classifier failed on, and uncategorized rows nobody settled, back to it. It is refused when the operator has the classifier switched off.
- `review summary` counts rows per flag; `total` is the number the web Review button shows.

### Import accounts

An import account says which account a row from one import books against in each ledger: `--ledger-account household=Liabilities:Example:Card`, one per ledger, the ledger that takes everything first. A row flagged `unmapped_account` waits for one. `import-accounts add --from-row ID` maps the account of the row `review list --flag unmapped_account` showed, taking its source, its account (a Monarch account is named by its id) and, for Monarch, its display name as the label. Without `--from-row`, `--source` and `--source-account` are both required. `add` also needs at least one `--ledger-account`, unless it is `--disabled`. `--currency PLN` on a `standard-csv` account (every converted statement is one) says every row of it is in PLN: a row with no currency takes it, and a row in another currency is refused at import with the line named. Set it before the first import of a statement that names no currency; `--currency ''` goes back to each row's own. Other sources are in USD and refuse it. `categories import-accounts` is something else: it makes categories from ledger accounts and maps nothing.

Saving an import account books the rows that waited on it. `rebook` in the answer says what happened to them: `booked`, and `skipped` per reason (`before_start`, `after_end`, `not_imported` for a disabled account), each skipped row kept out of every ledger with the reason in its review detail. A skip is final: it becomes the user's own skip, and changing the dates or enabling the account later does not book the row; `classify ID --no-skip` does. So when rows are waiting, confirm `--starts-on`, `--ends-on` and `--disabled` with the user before saving. `rebook` is `{"status": "skipped", "reason": "busy"}` when an import was running; the next Monarch sync books those rows. Read `rebook.booking.failed` as for any other write. The waiting rows are booked without the duplicate check an import makes, so before mapping, compare them with `review list` for a row another source already booked on the same ledger account (same amount, a few days apart) and settle that one first with `classify ID --skip`. Ask the user which ledger account to use when the ledger has no obvious match.

`--starts-on` and `--ends-on` bound the dates the account imports (`--ends-on` is exclusive; `""` clears one). `--replaces ID` ends another import account on this one's `--starts-on`, for a card that moved from one source to another. `update --ledger-account` sets one ledger's account and keeps the others; `--clear-ledger-account LEDGER` drops one. `--disabled` stops the account importing. Removing an import account is done on the web Ledgers page.

`--tag NAME` (repeatable) tags every row of the account, through a rule on the account that shows in `transaction-rules list`; on `update` the list replaces the account's tags, and `--no-tags` removes them. A ledger whose route takes a tag books the rows carrying it, so tags decide which other ledgers the account's rows reach. `tag_routing` in the answer names them: `books`, the ledgers the tags send rows into, and `unrouted`, the tags no ledger takes. Tell the user about any tag in `unrouted`, since it routes nowhere. Saving also classifies the rows already waiting on the account again, so its tags and any rule on the ledger account reach them; a row the user classified or skipped keeps that.

`import-batch list` shows recent imports, Monarch syncs and backfill months with their state and counts, and under `waiting` the files previewed on the web Import page and not imported, with when each is deleted (`expires_at`). `import-batch show BATCH --rows` adds the batch's rows, flagged or not, newest first, a page at a time (`total`, `limit`, `offset`), each with its id, date, payee, amount, account, tags, review flags and, per ledger, its booking state and posting account. `review list --batch BATCH` lists only the rows still flagged.

A Monarch sync that answers `skipped` with `reason: busy` did nothing, because another sync or import was still running after a two-minute wait; the next sync fetches the same days. Otherwise its answer (`sync-monarch`, and `monarch` in `run-scheduled`) lists the rows it stored or rebooked under `booked`, in the same shape, at most 50, with `booked_total` and `booked_omitted`. When `booked_omitted` is above 0, `booked_omitted_batches` names the batches holding the rest: page through `import-batch show BATCH --rows` for each. Usually that is the sync's own batch (`ingest.batch_id`); an earlier batch there holds rows the sync rebooked, alongside rows it left alone. The answer has no `imported` list; `booked` is where a sync's entries are listed. `booked_error` means the sync ran but its rows could not be read back. A dry run lists none, and the old per-profile sync does not report `booked`.

`import-batch undo BATCH` without `--yes` shows the batch and changes nothing; with `--yes` it removes the batch's ledger entries and rows, keeping rows the user classified or edited by hand (listed under `kept`). Show the user the batch and ask before `--yes`. Only a file import can be undone; a Monarch batch would be stored again by the next sync.

### The standard CSV

Any other bank or card statement goes in as a standard CSV. Two kinds import without one: an OFX or QFX file, and a bank CSV or XLSX spreadsheet whose layout the user saved on the web Import page. `import-file` converts those itself and needs `--account` when the file does not name its account; the refusal carries an `account_hint` (for example `Example Bank …4821`), and the account must be spelled the same way every month. The preview's `conversion_checks` has the row count, date range, totals and any warnings; show them with the preview.

For anything else (a PDF, a bank's own CSV or XLSX file with no saved layout), `import-file` refuses with "needs the model" and lists the standard CSV's `columns`. Read the statement yourself, write each transaction as one row of a standard CSV in the user's workspace, and run `import-file` on that file. Copy every date, amount and description from the statement exactly; never estimate or round one.

The file is UTF-8, comma-separated, with quotes around any cell holding a comma, a quote or a line break (a quote inside is written twice). The first line is the header; columns may come in any order.

| column | required | content |
|---|---|---|
| `date` | yes | the transaction date, `YYYY-MM-DD` |
| `amount` | yes | signed decimal: `.` for the decimal point, at most two places, no thousands separator, no currency sign |
| `description` | yes | the statement text for the row, as printed |
| `account` | yes | the account, named the same way in every file for that account (for example `Example Card 4821`) |
| `payee` | no | a cleaned merchant name; empty means the description |
| `category`, `subcategory` | no | the statement's own category, if it has one |
| `type` | no | the statement's transaction type (`debit`, `credit`, `check`) |
| `notes` | no | a memo |
| `currency` | no | the ISO 4217 code the amount is in (`PLN`, `EUR`, in any case); empty means the import account's currency, else `USD`. A symbol such as `zł` or `$` is refused |
| `reference` | no | the statement's own id for the row, such as a check number |
| `posted_date` | no | the posting date, `YYYY-MM-DD` |

**The sign is the account's view: negative is money leaving the account, positive is money arriving.** On a card, a purchase is negative and a payment or refund positive, whatever the statement prints. On a bank account, a withdrawal is negative and a deposit positive.

```csv
date,amount,description,account,payee
2026-11-03,-4.50,EXAMPLE COFFEE 123,Example Card 4821,Example Coffee
2026-11-05,-1210.00,"EXAMPLE FURNITURE, INC",Example Card 4821,
2026-11-20,250.00,PAYMENT THANK YOU,Example Card 4821,
```

Any other column is ignored and named in the preview's `notices`. A row with a bad date, amount or currency, or an empty description or account, is listed in `parse_errors` by line and column and the rest import; fix the file and run it again. The `account` string is what `--map` names, so use the same one every month or the next file arrives as a new account.

## Invoice commands

```bash
# Generate invoices: all unbilled work dated on or before the end of 2026-02
istota-skill money invoice generate --period 2026-02 [--client acme] [--entity ENTITY] [--dry-run]

# Bill exactly the named entries (repeat --entry; --period is ignored)
istota-skill money invoice generate --entry UID [--entry UID2] [--dry-run]

# List invoices: outstanding and voided by default, paid too with --all
istota-skill money invoice list [--client acme] [--all] [--active]

# Record invoice payment (cash-basis: income recognized at payment time)
istota-skill money invoice paid INV-000001 --date 2026-02-15 [--bank Assets:Bank:Savings] [--no-post] [--ledger NAME]

# Create a manual single invoice
istota-skill money invoice create acme --service consulting --qty 40
istota-skill money invoice create acme --item "Travel expenses 340.50"
# A Polish entity's manual line can state its unit, PKWiU and ryczałt rate (a service line takes its service's)
istota-skill money invoice create krak --item '"Licence fee" 300 unit=szt. pkwiu=58.29 ryczalt_rate=8.5'

# Reopen a paid invoice, keeping the invoice number (inverse of `invoice paid`), and remove the income it booked
istota-skill money invoice unpaid INV-000001

# Void an invoice: releases its work entries and keeps the invoice on record
istota-skill money invoice void INV-000001 [--reason "Wrong rate"] [--replaced-by INV-000002,INV-000003] [--force] [--delete-pdf]

# Record a past gap in the numbering: a number voided before voids were recorded
istota-skill money invoice record-void INV-000007 --client acme --date 2026-08-30 --total 689 --voided-on 2026-09-14 [--reason "Reissued as INV-000008"] [--replaced-by INV-000008] [--entity KEY] [--was-paid]
```

Cash-basis accounting: no ledger entries at invoice time; income recognized when payment is recorded via `invoice paid`, which books the invoice's issued total split by income account as it was at issue (manual items under `Income:Services`), never a recomputation at current rates. Use `--no-post` when the bank transaction was already imported.

**The payment's booking.** `invoice paid` remembers the entry it books, and `invoice unpaid` and `invoice void --force` remove that entry again. Each answers with `booking`, whose `status` and `message` say what happened; pass the message on to the user.

- `posted` or `not_posted` (`--no-post`, or a client with posting off): the income was booked, or was not.
- `linked`: an earlier booking of this payment still stands, so `invoice paid` posted nothing. If its date is wrong, the message gives the `edit-transaction` command.
- `removed` or `none`: the booking was taken out, or there was none.
- `kept`: the entry is still in the ledger and the message says why: it was edited, split or tagged after it was booked, the ledger does not check without it (a balance assertion covers it), it is dated in an earlier year that may be filed, or it is not certain that `invoice paid` wrote it (invoices paid before bookings were remembered). Tell the user; never delete it yourself without their word. Running `invoice unpaid` again tries once more.
- `unknown`: a ledger could not be read, or the one the booking is in is gone. The booking may still be there; once the ledger is back, run `invoice unpaid` again.

`invoice paid` fails with "An earlier booking may exist" and marks nothing when the ledger holds an entry that names the invoice and may be its income. Show the user the entries under `bookings` and ask whether it is this payment. If it is, use `--no-post`, or `invoice match` for a bank credit. If it is another payment, use `--no-post` and add this one's entry with `add-transaction`. "An earlier booking still stands, but the invoice's total is" another one means the invoice changed after it was booked: show the user both amounts, and change the entry only when they agree.

**`--period` is an upper bound.** It bills every unbilled entry dated on or before the end of that month, earlier months included. To bill one piece of work on its own, pass its `uid` with `--entry` (read uids from `work list`). Named entries must exist and be unbilled, or the command fails and writes nothing. They still group by the normal rules, so entries named together can share one invoice. Run with `--dry-run` first and show the user what would be issued. A previewed invoice with `rate_pending` needs an NBP rate that issuing will fetch; it counts as one that would issue. If the fetch then fails, that invoice is refused as `fx_rate_unavailable` with nothing issued and no number used, so run the command again later. The same error in a preview means this installation does not fetch NBP rates; pass on its `detail`, which says how an administrator changes that.

**Grouping.** A client's unbilled work for one entity goes on one invoice, split only by the client's bundles and the services it bills separately. An entry flagged `separate` always gets an invoice of its own. Set it with `--separate` on `work add` or `work update`, and clear it with `--no-separate`; the web UI's work form has the same flag ("Invoice separately"). `work list` shows it on each entry.

**Invoice records.** Every issued number has a record that is never deleted, and numbers are never reused. An invoice's total is fixed when it is issued, so a later rate change does not alter it. `invoice list` reports each invoice's `status` (`outstanding`, `paid` or `voided`); a voided one also carries `voided_at`, `void_reason` and `replaced_by`. Voided invoices are left out of the outstanding count, and `--active` hides them.

**Voiding.** `invoice void` marks the invoice voided, records the reason and the invoices that replace it, and releases its work entries so they can be billed again. The voided invoice still lists the entries it covered. Every `--replaced-by` number must already exist; nothing fills it in automatically. A paid invoice needs `--force`. For a client with a monthly schedule, the month the voided invoice was issued in still counts as invoiced: the released work waits for a replacement issued with `invoice generate`, or for the next month's scheduled run. The PDF is kept and renamed with a `-VOID` suffix, unless `--delete-pdf` is given. Voiding twice is refused with the date of the first void.

**The monthly schedule.** For a client with `schedule = "monthly"`, the daily `run-scheduled` issues one invoice a month, on the schedule day or the first run after it, for all unbilled work. A run that finds nothing to bill closes the month: work logged later goes on the next month's invoice. A failed run, `--dry-run`, or unbilled work under a service that is not configured leaves the month open for the next run. To bill sooner, use `invoice generate`, which works at any time.

**Recording a past void.** `invoice record-void` is for a number skipped before void records existed, which has no row to void. It writes the invoice already voided, with the client, issue date, total, void date, reason and replacements given, and covers no work entries (the work is on its replacements). It accepts only a number below the highest one issued that has no record, so the next number does not move. A PDF still on disk under that number is renamed with a `-VOID` suffix.

### Payments matched automatically

Automatic detection starts disabled for every billing entity, including existing entities. Configure it in Money → Settings → Invoicing → Edit entity: enable “Automatically detect invoice payments”, choose the ledger, then choose the declared `Income:*` revenue account. The credit must match this pair and the entity’s receiving bank account. An `Assets:*` bank account is not an income account, and selecting the detection pair does not change the bank account or manual payment posting. Ledger names resolve case-insensitively; income-account names are exact. Identical income-account names in different ledgers stay separate.

For an operator, `istota money company ensure -u USER --key ENTITY --payment-detection-enabled --payment-detection-ledger LEDGER --payment-detection-income-account Income:Consulting` applies the pair; `company update ... --no-payment-detection-enabled` disables it while keeping the selections. Config import/export carries `payment_detection_enabled`, `payment_detection_ledger` and `payment_detection_income_account` under each company. Omitted fields survive merge imports. Never infer the income account from the bank account.

A disabled entity creates no new automatic settlements or reviews, and `--match-invoices` cannot override it. Existing reviews remain actionable after settings change. Invalid saved settings skip that entity without failing the sync, and the result lists it under `invoice_matching.skipped` as `{entity, reason}`; tell the user about any skipped entity. An error elsewhere in the detection ledger does not skip it: matching needs only a ledger that reads and opens the income account. Matching reads the detection ledger, not only the credits a sync just imported: any credit into the entity's bank account and posting to its income account, with no match yet and dated on or after an open invoice's issue date, is matched after every sync, after an invoice is created or generated, and when detection is switched on. A credit the user has already decided on (settled, dismissed, unpaid, in review) is never taken again automatically, and each invoice marked paid by hand claims one credit of its amount into its bank account, dated from its issue date to a week after its paid date (shown as `may_have_paid` in the candidate list).

`sync-monarch` and `run-scheduled` close the loop for the obvious case: a newly synced credit that fits **exactly one** open invoice marks that invoice paid, without a ledger posting: the sync already booked the income. An invoice is a candidate when its total matches the credit to the cent (or within `--tolerance`, in dollars) and it was issued no later than the payment. The credit must land in the invoice entity's configured bank account.

Ambiguity is never resolved by guessing. Two open invoices that fit one credit, or two credits that fit one invoice, are reported and left alone:

```json
{"invoice_matching": {
  "matched": [{"date": "2026-05-05", "amount": 4275.0, "payee": "Northwind Ltd", "invoice_number": "INV-000123", "client": "northwind"}],
  "review":  [{"date": "2026-05-06", "amount": 500.0, "payee": "Acme Corp", "candidates": ["INV-000124", "INV-000125"], "candidate_clients": ["acme", "globex"], "reason": "2 open invoices fit this payment"}],
  "skipped": [{"entity": "llc", "reason": "Payment detection ledger not found: business"}]
}}
```

To link a payment by hand, `invoice match INV-NNNNNN` lists the candidate credits (paid nothing yet, right bank account, on or after the issue date, nearest the total first, each with `fits`), and `invoice match INV-NNNNNN LEDGER_TXN_ID` marks the invoice paid on the credit's date with a match row and posts nothing to the ledger. It refuses a credit whose amount is not the invoice total (`--tolerance` allows a fee's difference): partial payments and one credit paying several invoices are not supported. `invoice unpaid` on a linked invoice frees the credit for another link.

Run `invoice review list` to see open reviews with the credit's ledger id and each live candidate's number, client and total. Use `invoice review settle LEDGER_TXN_ID --invoice INV-NNNNNN` to choose a candidate; it uses the credit's date and makes no ledger posting. Use `invoice review dismiss LEDGER_TXN_ID` for a credit that was not an invoice payment. `invoice review list --all` includes decided rows. `invoice matches [--invoice INV-NNNNNN]` shows settled and reverted history. `invoice unpaid` marks the match reverted without reopening its review. `--no-match-invoices` turns the whole thing off for a run (on both `sync-monarch` and `run-scheduled`, unlike `--skip-monarch`, which would also skip the ledger sync), and `invoice unpaid <number>` undoes a match that was wrong. The `invoice_matching` key only appears when there was something to report.

Matching compares the credit with the total stored when the invoice was issued. An invoice is left out of matching when it is paid or voided, or when it carries a work entry whose service is no longer in the config (a manual invoice's free-amount lines count as such). The date filter uses the invoice's issue date. An invoice raised before issue dates were recorded was given the latest work billed on it as its date, which never rejects a real payment but can admit a credit from the gap between that work and the invoice going out.

## Work log commands

```bash
# List work entries
istota-skill money work list [--client acme] [--period 2026-02] [--uninvoiced] [--invoiced]

# Add a work entry
istota-skill money work add --date 2026-02-01 --client acme --service consulting --qty 4 [--description "Architecture review"] [--amount 100] [--discount 10] [--entity ENTITY] [--separate]

# Update a work entry
istota-skill money work update 5 [--qty 8] [--description "Updated"] [--separate | --no-separate]

# Remove an uninvoiced work entry
istota-skill money work remove 3

# Export work entries and invoices (read-only)
istota-skill money work export [--format csv|json] [--year 2026] [--out /Users/{user_id}/exports/work-2026.csv]
```

**Exporting.** `work export --format csv` writes one row per entry with its invoice number, the invoice's status (`open` or `paid`), issue and paid dates, and any voided invoices that also covered it; it is the file to open in a spreadsheet. `--format json` is the complete record: every entry and every invoice, voided ones included with their totals, income split, reason and replacements. `--year` keeps the entries dated that year and the invoices that cover them. Without `--out` the export is printed; when the user wants a file, pass `--out` with a path under their workspace and give them that path. The Work and Invoices pages in the web UI download the same files.

**Entry identity.** `work list` returns both an `id` (1-based display index) and a
`uid` (stable). The `#N` index is what `work update` / `work remove` take, but it
shifts whenever an entry is inserted before it, so re-run `work list` immediately
before acting on an index, never reuse one from earlier in the conversation. The
web UI addresses entries by `uid` for exactly this reason.

**Billed entries are locked.** An entry on an open or paid invoice cannot be
updated or removed; void the invoice first. An entry a voided invoice still
lists can be edited and billed again, but not removed, because the voided
invoice keeps its record of it.

**Where the work log lives.** Work entries and invoices are stored in the
user's money database, not in files. The yearly `invoices/work/{year}.toml`
files of older installs were imported once and renamed to
`{year}.toml.migrated`; nothing reads them after that, and editing one changes
nothing. A `{year}.toml` that reappears later (a sync conflict, a restored
copy) is renamed aside the same way and never read.

**When the import is blocked.** The import runs by itself the first time the
work log is used, and only goes ahead when it can verify every entry and
invoice it wrote. If it refuses, every `work` and `invoice` command returns
`{"status": "error", "error": "work log migration blocked: <reason>"}` and
writes nothing, and the web pages show the same message. Do not try to work
around it. Tell the user the reason and that an operator runs the fix:

- an entry with no uid: `istota money work backfill-ids -u USER`, then
  `istota money work migrate -u USER`
- an unreadable year file, a uid used twice, or one invoice's entries
  disagreeing on the paid date: correct the named file by hand, then
  `istota money work migrate -u USER`

`istota money work migrate -u USER --dry-run` checks the import and reports
the counts without writing anything.

## Invoicing config: clients, entities and services

These are managed with the operator CLI (`istota money client|company|service
add|update|remove|list -u USER`) or from the web UI, in money Settings →
Invoicing. The Polish tax fields have a flag each on `add` and `update`
(and the company's `ensure`):

- company: `--jurisdiction` (`US`, `PL` or empty; only `PL` puts tax content
  on an invoice), `--tax-id`, `--vat-id`, `--vat-status`,
  `--exemption-basis`, `--number-pattern`, `--bank-iban`, `--bank-swift`,
  `--business-start`, `--vat-account`
- client: `--country`, `--tax-id`, `--vat-id`, `--is-business` /
  `--no-is-business`, `--currency`, `--vat-treatment`, `--invoice-language`
- service: `--vat-rate`, `--unit`, `--pkwiu`, `--ryczalt-rate`

An empty value (`--number-pattern ""`) clears a field. Both surfaces enforce
the same rules; four to know before proposing a change:

- **Two fields are closed sets.** A service's `type` is `hours`, `days`, `flat`
  or `other`; a client's `schedule` is `on-demand` or `monthly`. A value outside
  either set is now rejected rather than stored: `--type hourly` used to be
  accepted and then silently billed as hours, and `--schedule weekly` was
  accepted and then never fired. An existing record that already holds such a
  value stays editable: only a field you actually change is checked.
- **A service any work entry names cannot be deleted.** Its unbilled work
  could no longer be billed, and its invoices could no longer be matched to
  payments. Reassign or remove the entries first. An entity is likewise
  protected while a client names it, a work entry pins it, an open invoice was
  issued under it, or it is the entity blank-entity clients bill under.
  Deleting a *client* is allowed: its entries and invoices survive, showing the raw key instead of a name. While
  the work log import is blocked, the two strict deletes refuse rather than
  counting entries as zero.
- **Client keys are lowercase.** Work entries store the client lowercased, so a
  mixed-case key matches no entry and that client's work is never billed. Entity
  and service keys are unconstrained.
- **The key is the identity and cannot be renamed.** Work entries reference
  clients and services by key, and clients reference entities by key. To change
  one, create the new record, repoint what refers to it, then delete the old.

## Portfolio commands (positions snapshots)

Point-in-time investment portfolio state, imported from Fidelity "Portfolio
Positions" CSV exports (any format revision) or fina's history file. Snapshots,
not transactions: nothing here touches the beancount ledgers.

```bash
# Import a positions CSV the user supplied. The format is auto-detected;
# --source forces a parser when detection fails.
istota-skill money portfolio import /path/to/Portfolio_Positions.csv \
    [--source fidelity-positions-csv|fina-history-csv] [--dry-run] [--replace SNAPSHOT_ID]

# List imported snapshots (newest first, totals exclude excluded accounts)
istota-skill money portfolio snapshots

# Current state: total value, allocation by asset class / account / account
# type / group / geography, aggregated holdings with P&L
istota-skill money portfolio summary [--snapshot ID] [--group Retirement]

# Value over time, optionally stacked
istota-skill money portfolio history [--group-by total|group|account_type|asset_class] [--group G]

# What changed between two snapshots (opened / closed / changed positions)
istota-skill money portfolio diff OLDER_ID NEWER_ID

# One symbol's quantity/price/value across snapshots
istota-skill money portfolio symbol VTI

# Account registry — run it bare to read the rows and their ids, which every
# mutating flag below takes
istota-skill money portfolio accounts [--set-group ID GROUP] [--set-type ID TYPE] [--exclude ID] [--include ID]

# Symbol classifications: list what's on file, set one, remove one
istota-skill money portfolio classifications
istota-skill money portfolio classify GOOG --asset-class Stocks [--sub-class Technology] [--geography US]
istota-skill money portfolio unclassify GOOG

# Auto-classify everything still unclassified (public ticker metadata lookup,
# then description heuristics; never overwrites an existing classification)
istota-skill money portfolio autoclass

# Hard-delete a snapshot (irreversible; requires the flag)
istota-skill money portfolio delete-snapshot ID --confirmed
```

**Answering a question about the portfolio.** `summary` covers most of them: it
returns `total_value` plus `by_asset_class`, `by_account`, `by_account_type`,
`by_group` and `by_geography`, each a list of `{key, value, pct}` sorted by
value, and `holdings`, with per-symbol quantity, cost basis, `gain` and
`gain_pct`. The gain covers only the accounts that report a cost basis:
`basis_value` is their value, and `gain_partial` is true when other accounts
hold the symbol with no basis, so say the gain is partial. Reach for `history`
for "how has it changed", `diff` for "what moved between these two dates", and
`symbol` for one ticker. Symbols are normalized
(`SPAXX**` → `SPAXX`), so either spelling works.

**Account groups are free-form.** A group is any label (an owner, a household
member, a purpose), not a fixed set. Every account flag takes the numeric
account **id**, never the account name, so run `accounts` bare first to read the
ids. `account_type` is guessed once from the account name when the account is
first seen and is the user's thereafter: a wrong guess stays wrong until
`--set-type` fixes it.

**Excluding an account hides it from every total.** `--exclude ID` keeps the
account and its positions imported but drops them from every summary, chart,
history point and snapshot total; `--include ID` reverses it. That is the right
tool for an account that isn't really part of the portfolio (someone else's
money, a pass-through cash account), rather than deleting snapshots.

**Classifications are retroactive.** `classify` writes one row per symbol and
nothing is stamped onto the stored positions, so classifying a symbol today
reclassifies every past snapshot the next time it is read. 30 common symbols
ship pre-classified; `classifications` lists what is on file, seeded rows
included. Cash and options are recognized automatically and need no row.
`--asset-class` is required; `--sub-class` and `--geography` are free text and
default to empty. Anything unrecognized reports as `Unclassified`, when
`summary` shows an `Unclassified` slice, or `import` returns
`unclassified_symbols`, offer to classify those symbols rather than leaving the
slice as is.

**New symbols classify themselves on import.** An import returns
`auto_classified` beside `unclassified_symbols`; what is left in the latter
resisted both the ticker lookup and the offline description heuristics. Run
`portfolio autoclass` later to retry those (its response carries
`lookups_available: false` when the ticker lookup is unavailable or the operator
has it switched off) or offer to classify the few by hand. A user's explicit
`classify` always wins: an automatic write is an insert-if-absent, so it cannot
replace an existing row whatever its value, including one deliberately set to
"Unclassified".

**Importing is safe to repeat.** Re-importing an identical file is a no-op that
returns `status: "duplicate"` with the existing snapshot id: a success, not an
error. `--dry-run` parses and previews without touching the database. A fina
history file holds many dates and imports as several snapshots, returning
`{"imported": N, "duplicates": M, "results": [...]}` rather than a single
result. Use `--replace ID` for a same-day re-export whose contents changed;
parsing happens before the delete, so a file that fails to parse leaves the old
snapshot intact.

Import only files the user supplied or named. Deleting a snapshot is
irreversible: confirm with the user first.

## Estimated taxes

The quarterly estimate lives on the web page at `/money/taxes`, and its rates
are managed at `/money/settings/taxes`. Self-employment income is read from one
ledger, the one marked "Use for tax calculations" (`list` shows it as
`tax_ledger`); the user changes that on the ledger's settings page. The skill
subcommands are for the accounts it counts as self-employment:

```bash
istota-skill money tax accounts [--year 2026]
istota-skill money tax pattern list
istota-skill money tax pattern add --kind se_income --pattern Income:Consulting
istota-skill money tax pattern remove --kind se_income --pattern Income
```

`tax accounts` lists the tax ledger's accounts, what each pattern matches with
its total, and `uncounted`: accounts with postings this year that no pattern
counts. Show the user that list before suggesting a pattern change.

`--kind` is `se_income` or `se_expense`. A pattern is a regular expression
anchored at the start of the account name, so `Income:Consulting` includes its
subaccounts and `Income` includes interest. Change patterns only when the user
asks, and show them the list first. The last pattern of a kind cannot be
removed, so add the replacement before removing the old one.

If the user asks about it, three things are worth knowing:

- **Rates are bundled data with a citation, not fetched.** Each year names the
  document it came from and the date it was last verified. If a figure looks
  wrong, the answer is to check it against that authority and override it in
  settings, not to look it up online and assert a number.
- **The page says when its figures are stale.** If it is showing one year's
  rates for another year, it says so in a banner and in the footnote under the
  breakdown. Read those before doubting the arithmetic.
- **It estimates US self-employment tax only.** Federal and state income tax
  and self-employment tax on a US return; no other country is covered. Asked
  about another country's taxes, say the estimator does not cover them rather
  than adapting the US figures.
- **It is for reference and estimation only, with no guarantee of accuracy,
  and it is not tax advice.** Local taxes, credits, AMT,
  itemized deductions and several 2025-onward federal deductions are not
  modelled; the disclaimer on the page lists them. Do not tell the user what
  they owe, or reassure them a figure is correct. Point them at the page, its
  provenance footnote, and the authority it cites.

Never invent a bracket, rate or deduction from memory to "help": that is the
exact failure the provenance fields exist to prevent.

## BQL query examples

```sql
-- Monthly expense summary
SELECT month, sum(position) WHERE account ~ '^Expenses:' GROUP BY month

-- Top merchants this year
SELECT payee, sum(position) WHERE year = 2026 AND account ~ '^Expenses:' GROUP BY payee ORDER BY sum(position) DESC LIMIT 10

-- Recent transactions
SELECT date, payee, narration, account, position WHERE date >= 2026-01-01 ORDER BY date DESC LIMIT 20

-- Open positions
SELECT account, units(sum(position)), cost(sum(position)) WHERE account ~ '^Assets:Investment' GROUP BY account
```

## Wash sale rules

A wash sale occurs when you sell a security at a loss and buy substantially identical securities within 30 days before or after, the day of the sale included. The `wash-sales` command scans for violations. It reads a sale's proceeds from its `@` price, before any fee posted on another leg, so a lot reduction booked with no price (a transfer between accounts, or a sale written without `@`) is not checked; `unpriced_reductions` counts those. A transfer between the user's own accounts, a split and an opening balance (against an `Equity:` account, counted in `acquisitions_not_purchases`) are not purchases, a purchase is dated by its lot's cost date, and shares sold the same day (including the rest of a single lot a sale sells part of) are not a replacement. When fewer shares are bought back than were sold, only the loss on the shares bought back is disallowed: each violation reports `loss_amount` (the whole loss), `units_disallowed`, `disallowed_loss` and `deductible_loss`, and each triggering purchase its `units_matched`. Purchases are matched in the order they were made and each is used for one loss only. Substantially identical means the same symbol: options, warrants and short sales are not checked. Disallowed losses must be added to the cost basis of the replacement shares.

## Environment variables

| Variable | Description |
|---|---|
| `MONEY_USER` | User id, set automatically from the task's user_id |

## Workspace layout

Money is a default-on module: no per-user resource declaration is needed. Opt out via the user's `disabled_modules` profile field.

The skill resolves `{workspace}/{BOT_DIR}` as the money workspace and synthesizes a `UserContext` rooted there. The user's config lives under `{workspace}/{BOT_DIR}/money/config/` as `INVOICING.md` / `TAX.md` / `MONARCH.md` (each with a fenced ```toml block). Ledger files are auto-discovered from `{workspace}/{BOT_DIR}/money/ledgers/*.beancount` (top-level only). Monarch credentials live in the encrypted `secrets` table.
