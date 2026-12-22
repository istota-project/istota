# Money

Beancount-backed accounting with a web dashboard: ledger queries, transactions, invoicing, a work log, quarterly US self-employment tax estimates, and investment portfolio tracking. The `money` package is vendored in-tree and runs in-process — no external service, no HTTP hop, no subprocess.

The `money` module is on by default. Opt out per user with `disabled_modules = ["money"]`.

## Ledgers

Istota auto-discovers `*.beancount` files at the top level of `money/ledgers/` in the user's bot directory (`/Users/{user_id}/{bot_dir}/money/ledgers/`). There is no per-resource path to declare. The money database itself (`money.db`) is on the server's local disk with the other per-user module databases, not in that folder.

```bash
istota-skill money list                      # available ledgers
istota-skill money check                     # bean-check a ledger
istota-skill money balances                  # account balances
istota-skill money query "<bql>"             # BQL query
istota-skill money report                    # financial report
istota-skill money add-transaction …
istota-skill money edit-transaction …        # by stable id
istota-skill money import-csv …
```

The same operations are reachable operator-side as `istota money <op> -u USER`. See the [CLI reference](../reference/cli/istota.md#money).

### A ledger's settings page

A ledger's page holds everything set for that ledger: what it takes from imports, the two settings for transfers and taxes, the account each category and import account books there, and its own rules. **Edit** in the ledger's menu and its name both open it. Edits are kept until you press **Save changes** at the top; a part that is refused stays unsaved, and a notice names each one with the reason.

### Transfers on the Transactions page

With no account selected, the Transactions page lists income and expenses. An entry that only moves money between your own accounts, such as a transfer, a card payment or an owner's draw, is left out until you turn on **Show transfers in Transactions** on Settings → Ledgers → the ledger's page (or `istota money ledgers transfers --name NAME --show`; `--hide` turns it off). The setting is per ledger and off by default.

With it on, each such entry is one row, whatever the number of accounts it touches. The row shows the asset or liability account the money leaves, or the one it arrives in when the other side is neither, and the amount as the ledger has it, uncoloured. Opening balances and `pad` entries are included. An ordinary expense still has only its expense row.

Selecting an account lists everything posted to it, whatever the setting. Searching transactions from the search dialog follows the setting of the ledger it reads. Reports and the tax estimate do not use it.

### Renaming an account

An account's name is in the ledger and in money's settings and import records: import accounts, ledger routes, categories, rules, Monarch profiles and the rows they synced, the transaction store's bookings, and invoicing. Renaming it in the ledger file alone leaves those on the old name, and the next import either fails the ledger check or books a transaction again. Rename it with `rename-account` instead, from the operator CLI or by asking the assistant, which runs the same command as `istota-skill money rename-account` (dry run first):

```bash
istota money rename-account -u USER Assets:JointChecking Assets:Joint-Checking --ledger household --dry-run
istota money rename-account -u USER Assets:JointChecking Assets:Joint-Checking --ledger household
```

Subaccounts move with it. `--dry-run` reports how many places in the ledger and how many rows per table would change, and writes nothing. The ledger and the database change together: if the renamed ledger fails `bean-check`, its files are put back and no row is changed. A rename keeps the account's root (an asset stays an asset). If the new name is already in the ledger, the rename is refused unless `--merge` is given. A merge keeps the earlier `open` date.

Settings that belong to one ledger (its import accounts, route, Monarch profiles, bookings) change only for the ledger named. Some settings apply to every ledger: a category's default account, a rule that books to an account in any ledger, the Monarch sync's default accounts, and invoicing. If one of those names the old account while another ledger's files still use it, the rename is refused, because changing the setting would move that ledger too. Add `--all-ledgers` to rename every ledger that uses the account in the same change. A merge that keeps both accounts in use also keeps the merged account open: its `close` stays only when both accounts were closed. Tax account patterns are listed when the new name would no longer match them and the renamed ledger is the one used for tax calculations, and are left for you to edit.

Ledgers are read outside the sandbox, by the web process, the skill CLI and the scheduler, while a task can write the ledger folder. So a ledger may not run code. Money refuses, saying why, a ledger that names a plugin other than beancount's own (`beancount.plugins.*`), sets `insert_pythonpath` or `documents`, passes a non-literal config to `check_average_cost`, `check_commodity`, `commodity_attr` or `pedantic` (which runs `check_commodity` with its config), or includes a file outside the ledger's folder. No pickle cache is read or written. The web pages keep recent answers in memory and check the ledger's files on every request, so an edit from anywhere shows on the next load. A ledger with a wildcard `include` is read afresh each time. `money query` accepts only `SELECT`, `BALANCES`, `JOURNAL` and `PRINT` statements.

## Currencies

A transaction has one currency, and both legs of its ledger entry post in it. Nothing converts at import: a PLN bank statement books in PLN, a Wise statement in EUR, and the amounts stay as the bank stated them. Converting for a report or a tax estimate is beancount's job, through the `price` directives the exchange-rate sync writes (below). Entries already in a ledger are never rewritten.

A statement row's currency comes from its file: the standard CSV's `currency` column, an OFX file's `CURDEF`, or a saved layout's currency column. Any ISO 4217 code is accepted, in any case; a symbol such as `zł` is refused for that row. An import account can fix a currency (**Currency** on the account in Settings → Ledgers, or `--currency` on `import-accounts add|update`), and then every row must be in it: a row in another currency is refused with "This account is set to PLN; the row is in EUR". Without one, a row with no currency is USD, and one file may hold rows in several currencies. Only a statement (standard CSV) account takes a currency; Fidelity and Monarch rows are USD.

Two rows that differ only in currency are two transactions, and a USD file imported before currencies existed is still recognised on a second import, so nothing is imported twice.

A ledger account may restrict its currencies in its `open` directive (`2020-01-01 open Assets:Checking USD`). A row whose currency an account it books to does not allow is held for that ledger with the reason **currency not allowed**, naming the account and what it allows, rather than written as an entry beancount would refuse. Widen the `open` directive, and the next import or sync books the row. Other ledgers the row routes to are not affected.

Where an amount is not in the ledger's operating currency, the transactions list, the import preview, Review and the transaction form show its currency code beside it.

### Exchange rates

The daily money job fetches exchange rates and stores them as each source publishes them:

- **ECB** (`www.ecb.europa.eu`): euro reference rates, units of a currency per one euro, for about 30 currencies.
- **NBP** (`api.nbp.pl`): table A mid rates, the złoty value of one unit of a currency, with the table number (`246/A/NBP/2026`). This is the source Polish tax and invoicing use.

Both are fetched host-side by the scheduler's money job, outside the task sandbox's network allowlist, the same way the Monarch sync reaches Monarch. An NBP request names only a currency and a date range. The ECB's rates come as one file holding every currency, so that request names nothing. `[money] fx_sources` in `config.toml` (default `["ECB", "NBP"]`) names the sources; an empty list turns the fetch off. It is the operator's setting, since it controls requests the server makes.

What is fetched follows what the user has. A ledger that holds an ISO currency other than its operating currency, or has an import account in one, takes rates for those currencies and its operating currency from one source. That is the ECB, unless one of your ledgers converts into złoty or holds a currency only NBP publishes (UAH, CLP or XDR); then all of them take NBP's, since they share one price file. With one source named in `fx_sources`, that one serves every ledger. An entity with jurisdiction `PL` also gets NBP rates for every currency its clients are billed in and every import account's currency. Stock and fund tickers never count as currencies.

A stored rate is never changed or deleted. If a source later answers differently for a day already stored, the stored value stays and the difference is logged. A fetch that fails is reported in the run's result and as one notification per source per day, and never stops invoicing or the Monarch sync; the next run fetches the missed days again.

The job reaches back to the oldest posting in a foreign currency, up to a year, so an older statement imported later converts at each transaction's own date after the next run. With no such posting it starts 10 days back. It records which days it has fetched, so days missed while the job was down, or skipped when an invoice fetched only the rate it needed, are filled by the next run. For anything older than a year there is no fetch; `--backfill-days` also stops at 366.

The rates are written to `fx-prices.beancount` in the ledgers folder as `price` directives (`2026-12-18 price USD 4.1458 PLN`, with the source and table as metadata), and each ledger that needs them gets `include "fx-prices.beancount"` once the file holds a price. Beancount reads a rate both ways, so a USD ledger converts PLN postings from `price USD … PLN` lines. It does not chain through a third currency, so for a ledger whose currencies are both foreign to the source (a USD ledger holding CHF, with NBP rates against PLN) the file also holds a derived rate computed from one table (`price CHF 1.120400 USD`, source `NBP cross`). Derived rates are written to the file only. When the source changes, the new source's rates replace the old one's in the file from the first day they cover every currency you hold, and earlier days keep the old rates, so converted totals can move slightly. Nothing is replaced until then, and the old rates stay in the store. The include is added only when it adds no `bean-check` error the ledger, or a ledger including it, did not already have. Beancount refuses a file read twice, so when one ledger includes another (a `main.beancount` that includes `main-2026.beancount`), the included ledger gets the include and the other loads the prices through it; a ledger included by one that already has the include is left without one.

```bash
istota money fx sync -u USER [--backfill-days N]      # fetch now, at least N days back, and write the price file
istota money fx show -u USER [--source NBP|ECB] [--currency USD] [--date YYYY-MM-DD]
```

`fx show` reads the store only. It shows the ECB's rates unless `--source NBP` is given. With `--date` it gives the rate on or before that day and the last one before it, the rate Polish rules use. The assistant runs the same commands through `istota-skill money fx`.

### Statements in the ledger's currency

Each ledger has an operating currency. When a ledger holds another currency, the Income statement and Balance sheet pages add a column **In {currency}** beside each account's own amounts, with root and grand totals in the operating currency. A ledger in one currency looks as it always did.

- Income and expense postings convert at the rate of their own date.
- Asset, liability and equity balances convert at the balance date: the end of the year, today for the current year (in your timezone) and for the all-time view. A stock or fund held at cost converts through its cost, so `10 VTI {200 USD}` counts as 2,000 USD; securities are never valued at market here.
- The balance sheet shows **Currency translation (unrealized)** under Equity: the change in the value of foreign balances since they were booked, which is what makes the converted balance sheet balance. It is worked out on each read and never written to a ledger. Realized exchange gains and losses are not booked.

An amount with no rate for the date it needs (a currency the source does not publish, or a date before the first stored rate) and a commodity held without a cost are left out of the converted figures and listed in the footnote, with the rate date. While anything is left out, the translation row says it is unavailable and names the currencies. `istota money report income-statement|balance-sheet` prints the same converted column.

The US tax estimate reads the same price file, so it converts PLN or EUR income to USD at each posting's date without hand-typed prices.

## Transaction sync

Monarch Money sync uses a stored cookie pair (`session_id`, `csrftoken`) in the encrypted secrets table — both keys are required. `debug-monarch` is a whoami probe for checking the credentials are still live before blaming the sync.

```bash
istota secret ensure --user alice --service monarch --key session_id --value …
istota secret ensure --user alice --service monarch --key csrftoken  --value …
```

Imports are content-hash deduped, so re-running one is safe.

### Transaction rules

An imported transaction is classified once, by one ordered rule table shared by every importer, and then booked into its ledger. A rule has one or more conditions, all of which must match, and one or more actions. Conditions read the source's values: `description` (the original statement text), `payee`, `category`, `subcategory`, `type`, `account`, `notes` and `tag`, compared by `exact`, `iexact`, `contains` or `starts_with`, plus `amount` (the absolute value, `eq`, `gt`, `gte`, `lt`, `lte` or `between`) and `direction` (`debit` or `credit`). `ledger_account` is the one condition that does not read the source: it is the account the transaction books against in the household ledger (the ledger that takes everything), taken from its import account's mapping there, or the route's default contra account when the import account names none. A rule like `ledger_account starts_with Assets:Example-Bank:` covers every account at that bank whichever source sent the row, where `account` needs one rule per source account. Remapping an import account changes what the rule matches the next time it runs or is applied. Actions rename the payee, set a category, add tags, set the narration, skip the transaction everywhere or in one ledger, `book` an explicit account for one ledger or all of them, or split the amount into parts (see [Splitting a transaction](#splitting-a-transaction)). A rule's `source` (`monarch-api`, `monarch-csv`) is `''` for any source, which is why it has to be typed rather than defaulted into on a write.

`priority` alone decides order, lower first, 100 by default. One pass runs over the rules and each slot (payee, category, notes, each ledger's skip and booked accounts) is filled by the first rule that matches it. Tags are the exception: every matching rule's tags are added. A skip everywhere ends the pass. A category books to its own account, or to its account for that ledger; a `book` action beats the category. With neither, the posting account falls back to `Expenses:Uncategorized:<slug>` for money going out and `Income:Uncategorized:<slug>` for money coming in, and the contra account to the profile's default account (or the CSV import's `--account`). A Monarch category's own type wins over the sign: an expense category stays under `Expenses:Uncategorized`, so a refund there is a negative expense, an income category goes under `Income:Uncategorized`, and a transfer category under `Equity:Transfers:Uncategorized`. Tags are written onto the entry as `#tag`, and an account the ledger has not opened gets an `open` directive in the same append.

Categories are a list of their own: a name, an optional group (the label reads `Group › Name`), a kind (`expense`, `income` or `transfer`), a default account and optional per-ledger accounts. A category a rule names can be archived but not deleted, and so can a tag. The old Monarch category map, account map and exclude-tag filters are views over the rules with one condition and one `book` or `skip` action, and keep working. Rules carry an `origin` of `user`, `migrated` or `seed`.

A rule is firm or a suggestion (a hint). What a firm rule sets is final. What a suggestion sets is used until the background classifier is confident of something better: it may replace a suggestion's category, add tags where no firm rule added any, and replace its payee. Shipped rules are always suggestions. Mark a rule as one with Suggestion only in the rule editor, or `--hint` (and `--no-hint`) on `istota money rules add|update` and the assistant's `transaction-rules set`; `rules test` says which hits came from suggestions. A rule that matches the merchant, the description or the account should usually stay firm; one keyed only on the source's own category is a natural suggestion, since that category is the source's guess rather than yours. On upgrade, every rule whose conditions are only source category, subcategory or type becomes a suggestion. Nothing already booked changes; the classifier only gets a say on a transaction classified again, and on new imports. A firm rule that sets only tags or a payee leaves the category to the classifier. The classifier learns from transactions you classified and those a firm rule categorized, earlier ones from the same merchant first, so a merchant corrected once in Review comes out right next time.

Edit them in the money settings page under **Transactions**, which also shows what recent imports matched and what fell through, or from the CLI. `--when` and `--then` repeat, one condition or action each:

```bash
istota money rules list   -u USER [--source monarch-api] [--origin user] [--search TEXT] [--enabled-only]
istota money rules add    -u USER --source "" \
                          --when description:contains:GITHUB \
                          --then rename:GitHub --then "category:Business › Software" --then tags:business
istota money rules update -u USER --id 7 --then book:business:posting:Expenses:Business:Tools
istota money rules remove -u USER --id 7
istota money rules test   -u USER --ledger personal --source monarch-api --description "GITHUB INC" --amount -12.00
istota money rules preview  -u USER --source "" --when description:contains:GITHUB [--since YYYY-MM-DD] [--limit N] [--offset N]
istota money rules coverage -u USER [--field category|account] [--limit 500] [--profile NAME]

istota money categories list|add|update|archive|delete|import-accounts -u USER ...
istota money tags list|add|update|archive|remove -u USER ...
```

A `--when` clause is `FIELD:OP:VALUE` (`amount:between:10..50` for a range). A `--then` clause is `skip[:LEDGER]`, `rename:PAYEE`, `category:LABEL`, `notes:TEXT`, `tags:A,B`, `book:[LEDGER:]posting|contra:ACCOUNT` or `split:PART|PART...`. A category is named by its label, or by its name alone when only one category has it; `>` works for `›`. On `update`, `--when` replaces every condition and `--then` every action, and anything not named keeps its value. A malformed clause exits 2 with a message naming it by position (`--then 2: ...`, or `--then 2, part 1: ...` for a split's part), and no message repeats a value.

`test` classifies a transaction you describe on the command line, books it for the ledger, and prints the classification, the accounts and the per-rule trace, importing nothing. A contra account of `null` with `contra_source: import_default` means no rule books one and the import's own contra account applies. `shares` lists each ledger's postings as an import would book the transaction there, which is where a split's share per ledger shows; with no `--amount` it is figured on -100.00. It refuses before the rules migration has run, since imports still use the old engine then. `preview` runs unsaved `--when` clauses over every stored row (or those dated from `--since`) and reports how many match, with one page of examples that `--limit` and `--offset` move through. The settings page's live preview reads only the newest 500 rows and says it is a sample. `coverage` lists the source values recent Monarch syncs carried and the account each posted to; it does not read Fidelity imports, and gives the same answer as the settings page for the same input. Editing a rule or a category's account does not move transactions already in a ledger; correct those with `edit-transaction`.

`categories delete` and `tags remove` are refused while a rule uses the category or adds the tag, naming the rules. `tags update --rename NEW` renames a tag everywhere it is used: the rules that add it, a ledger that takes transactions with it, the imported transactions that carry it, and their entries in the ledgers, which are booked again under the new name. Entries Monarch's older profile sync booked, and entries you edited by hand, keep the old name. `categories import-accounts --ledger NAME --account ACCOUNT ...` makes one category per account open in that ledger.

The agent-side surface is `istota-skill money` with the same verbs: `transaction-rules list|set|test|delete|preview|coverage`, with the same `--when` / `--then` grammar, `categories list|add|update|archive|delete|import-accounts`, `tags list|add|update|archive|delete` and `monarch-profiles list|add|update|remove`.

### Fidelity Full View import

A Fidelity Full View export, the CSV from its Spending page, is imported through a store of transactions rather than straight into one ledger. Each transaction is stored once with its classification, and then booked into every ledger that takes it, each entry with that ledger's accounts. Re-importing a file, or an export that overlaps an earlier one, stores nothing twice; two identical charges on one day both import. A row close to one already stored (same account and amount, within three days), or to a row from another source whose import account books to the same household account, is held as a possible duplicate until you book or discard it.

Which ledgers a transaction books into is set per ledger: everything, only transactions with a tag (such as `#business`, with a default contra account), or nothing. With nothing set, the first ledger takes everything. Each account the export names is mapped to its contra account per ledger, with an optional start date and end date: rows before the start or on or after the end are not imported. **Replaces** ends another import account on this one's start date in the same save, so a card that moves from Monarch to the export is imported by one source at a time. Two sources mapped to the same household account over overlapping dates get an Overlapping sources notice rather than a refusal, since two cards can post to one liability account. **Tag every row** adds a rule tagging every row of that account with the tags you choose, listed with your other rules; the form names the ledgers those tags book into and warns about a tag no ledger takes. Clearing it takes the tags off the rule, and deletes the rule when nothing else is left in it. The older Monarch cutover field (Monarch stops booking the account it names from the start date) stays for profiles that have not moved to the store. The first unarchived ledger in your order is the default everywhere; ledgers can be created, ordered and archived, never deleted or renamed from here.

A ledger can have a cutover date (**Books from** on Settings → Ledgers → the ledger's page, `books_from`). A row dated before it is not booked there: within the Monarch lookback plus three days before the cutover it is held, dated just before the cutover, and older rows are left out. A row near an entry the old Monarch sync booked in that ledger is held as one that may already be there: a row from the export, or a Monarch transaction the old sync booked under another id. Reclassifying a row does not change any of that; only booking it into the ledger does (**Accept** on the Review page, `review book-into` for the assistant), and **Leave out** keeps the row out of that ledger for good. An entry already in a ledger is never taken out because of a cutover. One the ledger would hold now, booked before the cutover was set, stays in the ledger and goes to Review with the reason, with **Accept** to keep it there and **Leave out**.

On the web, the Import button on the Transactions page takes the file, shows the preview, asks what each new account books against (and what it replaces), and imports. Under the drop zone, Recent imports lists the last imports, Monarch syncs and backfill months included, with Undo for a file only: a Monarch batch would be stored again by the next sync. Money settings → Ledgers holds the ledgers and what each takes, a page per ledger, the import accounts and the Monarch profiles.

Rules classify each row, then the seeded mapping from Fidelity's own categories, then `Expenses:Uncategorized:<slug>` (`Income:Uncategorized:<slug>` for money coming in), so an import is complete with no model. With `[money] classifier` on, a background pass then refines rows no rule of yours settled: a category, tags and a clean payee, in the slots no rule filled. What it sends to the model is listed under `[money]` in `config.example.toml`. A tag it proposes that routes into a tagged ledger is held there until you accept the row, because that ledger may feed the tax estimate.

The Review page and `review list` show rows that need a look: possible duplicates, rows Monarch re-created under a new id, rows on a Monarch account nothing maps yet, rows Monarch changed or no longer returns, held bookings with the reason each waits, rows whose split does not fit, rows the classifier was unsure of, uncategorized rows, rows the classifier changed, and rows whose entry was edited or deleted in the ledger by hand. The page has a card per reason, with a filter row of reasons across the top, and each card lists its rows as a table of date, merchant, category, account and amount. Each row has one button for the expected answer, and the alternatives are in its menu; actions for several rows appear once rows are selected. A held row's line names the ledger it waits for, and its one button is Accept, which books it there whatever held it; Leave out is in the menu. The category links to that account's transactions for the row's year, in the ledger the row booked to, and the classifier's reason for a row is behind the note button beside its name. On a phone each row stacks: merchant and amount, then the date and account with the source's own category under the account, then the category and tags. Classifying a row yourself rewrites, adds or removes its entry in every ledger, and rules and the classifier leave it alone from then on. Reset puts a hand-edited ledger entry back to what the store says, Accept on such a row keeps the edit and takes the row out of Review, and Reset to rules undoes your own classification. On the web, the Review button beside Import shows how many rows are waiting across every ledger, since a row's classification is shared by all of them, and the Review page's ledger picker narrows the queue to the rows booked, held or left out in one ledger (`?ledger=` in its address). **Edit transaction** on an entry in the Transactions list that came from an import opens the same dialog as **Change category…** on the Review page: it lists the ledgers the transaction is in now and shows each ledger's entry before you save. The ledger entry itself is still editable as **Edit ledger entry**, which marks it edited by hand. The Transactions list keeps the picked ledger in its address, so a reload stays on it. **Always do this** opens the rule editor filled in from the row, and the classify dialog's **Save and make a rule…** saves the change first and then does the same, on the Review page and in the Transactions list. The draft matches on the payee the source gave (Monarch's merchant) when the description does not carry it, else on the classifier's keyword or the description. If another rule set the row's category, the draft is that rule with the new category when it matches the same way, and otherwise a new rule placed one priority ahead of it, so the new rule is not shadowed and the other rule keeps doing what it does for every other row. A rule already at priority 0 leaves no room ahead of it; the draft goes in at 0 and the page says that rule still runs first until its priority is raised. After any rule is saved, from there or from settings, Istota offers to apply it to the imported rows it matches. Applying a rule does only what that rule does: a rule that adds a tag adds the tag and changes nothing else, and an action applies only where the rule would win it on an import. A suggestion-only rule does not replace a category a firm rule or the classifier set. The offer lists every change before anything is written, with each ledger whose entry would move, and if the rows change before you confirm, it shows the new list instead of applying. Rows you classified yourself are left alone, unless you tick the box to give them the rule's tags, which changes nothing else on them. Undoing an import removes its entries and rows, except rows you classified or edited by hand, and the `open` line of an account the import opened once nothing in the ledger posts to it. Only an `open` the import wrote (marked `opened-by: "import"`) is removed; yours, the template's and ones written by earlier releases stay. While an undo runs, nothing books that import's rows, the classifier included; an undo that was cut short is finished by undoing the import again.

```bash
istota money import-file -u USER Transactions.csv                      # preview only
istota money import-file -u USER Transactions.csv --map "ACCOUNT=Liabilities:Card" --yes
istota money review list|accept -u USER ...
istota money import-accounts list|add|update|remove -u USER ...
istota money ledger-routes list|set -u USER ...
istota money ledgers list|add|order|archive|unarchive -u USER ...
```

The assistant's verbs are `istota-skill money import-file` (a preview without `--yes`, which it shows you before importing, paged with `--limit` and `--offset` so every row can be read), `classify` (with `--dry-run` for the entries it would write), every action on the Review page as `review list|summary|show|accept|book-into|leave-out|duplicate|reset|classify-again`, `import-batch list|show|retry|undo` (an undo shows the batch without `--yes`), `import-accounts list|add|update` (mapping an account books the rows that waited on it, `add --from-row ID` takes the account from a waiting row, and `--tag` sets the tags every row of the account gets, with the answer naming the ledgers they book into and any tag no ledger takes; removing one stays on the web), and `transaction-rules apply` (a dry run without `--confirm`, a page of changes at a time with `--limit` and `--offset`, and a token that `--confirm` takes back). The bulk actions take several ids, so the assistant can accept or book a whole flagged list at once.

### Importing any statement as a standard CSV

A statement from any other bank or card goes through the same store as a standard CSV: a plain file with fixed columns that a spreadsheet, a person or the assistant can write. `import-file` reads it like a Full View export, with the same preview, duplicate check, rules, Review page and undo. To import a PDF or a bank's own export from chat, send it to the assistant and ask it to import it: the assistant reads the statement, writes a standard CSV in your workspace and runs `import-file` on it, showing you the preview first.

The file is UTF-8 and comma-separated, with standard CSV quoting (a cell holding a comma, a quote or a line break is quoted, and a quote inside it is doubled). The first line is the header. Column names are matched without regard to case and may come in any order.

| column | required | content |
|---|---|---|
| `date` | yes | the transaction date, `YYYY-MM-DD` |
| `amount` | yes | a signed decimal with `.` as the decimal point, at most two places, no thousands separator and no currency sign. Negative is money leaving the account (a card purchase, a withdrawal); positive is money arriving (a deposit, a card payment, a refund). |
| `description` | yes | the statement text for the row, on one line |
| `account` | yes | the account as you want it named, the same string in every file for that account. It is what the import account maps, so a different spelling next month makes a new account. |
| `payee` | no | a cleaned merchant name; empty means the description |
| `category` | no | the statement's own category |
| `subcategory` | no | the statement's own subcategory |
| `type` | no | the statement's transaction type (`debit`, `credit`, `check`), stored lowercased |
| `notes` | no | a memo |
| `currency` | no | the ISO 4217 code the amount is in, in any case (`PLN`, `eur`). Empty means the import account's currency when it has one, else `USD`. A symbol (`zł`, `$`) or any other text is refused. Each row books in its own currency; nothing converts at import. |
| `reference` | no | the statement's own id for the row, such as a check number |
| `posted_date` | no | the posting date, `YYYY-MM-DD` |

```csv
date,amount,description,account,payee
2026-11-03,-4.50,EXAMPLE COFFEE 123,Example Card 4821,Example Coffee
2026-11-05,-1210.00,"EXAMPLE FURNITURE, INC",Example Card 4821,
2026-11-20,250.00,PAYMENT THANK YOU,Example Card 4821,
```

A column outside the table is ignored, and the preview names it. A row with a date, amount or currency that does not read, or with an empty description or account, is listed by line and column and left out; the other rows import. A file is read as a standard CSV only when its first line has all four required columns and its first row's date and amount read, so a bank export that happens to use the same column names with another date format is refused rather than imported wrong. Each account in the file is mapped once, like a Full View account, and rules can be scoped to the source `standard-csv`.

```bash
istota money import-file -u USER statement.csv                         # preview only
istota money import-file -u USER statement.csv --map "Example Card 4821=Liabilities:Example:Card" --yes
```

### Converting other statements

Transactions → Import takes any statement file. A Full View export or a standard CSV goes straight to the preview. Anything else is first converted into a standard CSV, and the conversion step shows the rows found, the dates, the totals, the checks and the account the statement is for before the preview:

- **An OFX or QFX file** is read directly. Its account is suggested from the bank's name and the last four digits of the account number.
- **A bank's own CSV or TSV** is read with a layout: a short description of which column holds the date, how dates are written, how the amount is signed and where the rows end. The first time Istota sees a bank's header, the model writes the layout from the header and a sample of rows, and code then reads every row with it, so the model never writes an amount or a date. Staging saves the layout under that header, with the account you picked, and the next export from the same bank converts with no model call. Saved layouts can be renamed or deleted.
- **An XLSX spreadsheet** is read the same way, from its first sheet: dates and numbers come from the cells themselves, and a layout saved for a bank's spreadsheet is kept apart from one saved for its CSV export.
- **A PDF statement with a text layer** is read by the model page by page. A row is kept only when its amount is printed on the page it came from, and the opening and closing balances, when the model finds them, are checked against the sum of the rows. A scanned PDF is refused.

Files that need the model wait for the daemon, which runs the conversion with `[money] statement_model`; with `[money] statement_conversion = false` they are refused. A converted file can be downloaded as a standard CSV, edited and imported again. `istota money import-file` and the assistant call no model: they convert an OFX file or a CSV or XLSX file with a saved layout and take the account with `--account`, and refuse anything else with the standard CSV's columns.

```bash
istota money import-file -u USER statement.qfx --account "Example Card 4821"   # preview only
```

### Monarch into the store

A new install starts here: with no Monarch profile and nothing the old sync booked, Monarch feeds the store from the first sync, with no switch to run. Connect Monarch under Money settings → Connections; the daily sync then brings its transactions in, and a Monarch account no import account maps waits in Review until you pick the account it books against. Adding a Monarch profile before that first sync puts the install on the old sync instead. An install that already books Monarch through its profiles, as described under Transaction sync, keeps doing so until it switches. Either way Monarch can feed the same store as the Fidelity import: each Monarch transaction is stored once by its Monarch id, classified once by the shared rules, and booked into every ledger that takes it. A household ledger can then take every transaction while a business ledger takes those tagged `#business`, each with its own account per category. The move is one way and has three steps, each previewed before it writes.

Settings → Ledgers → Monarch → Move Monarch into the store opens the switch's page: numbered steps, each marked Done or To do from the server's own dry run, which runs when the page opens and after every save. A failed check says how to fix it and links to the place that does.

1. **Convert the categories.** The first step's Review and convert lists every rule that maps a Monarch category to an account. Each becomes a category with that account for its ledger and a default account for the others, which you can edit, rename or merge. Convert first runs two checks: that each rewritten rule still wins where the old one did, and that every transaction Monarch already synced books to the same account as before in each ledger the old rule booked. A ledger the old rule never booked, where those transactions fell back to an uncategorized account, may get the category's account instead. Convert applies only when both checks pass. `istota money categories convert-monarch --revert` puts the rules back. Once converted, the old Monarch category map can no longer be written, from the page, the CLI, the assistant, a config import or `istota apply`, because a new mapping there would outrank the category.
2. **Switch.** The page's next steps are what the switch needs: every Monarch account seen in the lookback window mapped to an import account with a household account (one table with suggestions filled in, saved at once), and a ledger for each rule that skips or books without naming one (with one profile these are scoped to its ledger for you; the step appears only when such rules exist). The last step picks the start date and the household ledger, the one that takes everything. Switch then gives the household ledger every transaction and each profile's ledger the transactions carrying its own tag from a cutover date, today or earlier in your own timezone, and turns the profile's include tag into a rule adding that tag. A ledger whose route already takes a tag keeps it, with its contra account and hold setting; otherwise the first profile's ledger takes `#business` and any other takes a tag named after the ledger. The preview lists any route the switch changes, and refuses to go on while two profiles' ledgers would take the same tag. Transactions already in the store are booked again under the new routes: an entry a ledger's new route does not take comes out of that ledger, and an entry it takes but dated before the cutover stays and goes to Review. If that pass fails or a ledger refuses its entries, the switch still stands, the page and the CLI say so (the CLI exits 1), and the next scheduled sync finishes the pass.
3. **Backfill.** `istota money monarch backfill --since YYYY-MM-DD` fetches older history month by month into the household ledger. It copies each ledger it writes to `backups/<ledger>.pre-backfill-<date>.beancount` first, and a run stopped by a Monarch error resumes from the last stored month.

The store knows a Monarch account by its id, so a rename in Monarch changes nothing, while the old sync knew it by its display name. The switch therefore deletes the account map's rules, which named accounts by display name and set their contra accounts: import accounts set those now. In every other Monarch rule, an `account` condition naming an account by display name is changed to the account's id, except in a rule that sets a contra account, which would then override the import account. The dry run lists the rules the switch will delete and the rules it will change, and the database keeps a copy of each as it was. After the switch the account map takes no new display names. A rule condition on `account` that names a Monarch account by its display name is saved with the account's id, and `transaction-rules test --account` and the rule preview match a display name as that id too. Saving refuses a name no Monarch account has had, and a name two accounts have had, whose error lists both ids.

After the switch, entries the old Monarch sync booked in the business ledger stay as they are: the store adopts each by its Monarch id and never rewrites it. Business transactions dated before the cutover are held or left out there, as described above, so the business ledger changes only when you say so. Deleting a Monarch profile after the switch deletes the profile alone: the rules it once expressed are the store's now and stay, and a ledger that adopted it keeps adopting its old entries, holding with the general lookback.

The scheduled sync fetches the lookback window each time. When Monarch changes a stored transaction, its entries are rewritten in place, unless you classified it yourself, its entry was edited by hand, or the old sync booked it; then it goes to Review as Changed in Monarch with the old and new values. A stored transaction missing from two syncs in a row goes to Review as Missing from Monarch, where you remove or keep it; nothing is removed on its own. One sync is not enough, since a fetch can drop a transaction at a page edge. A transaction Monarch re-created under a new id is held beside the old one under Replaced by Monarch, where you use the new one or keep both; if the old one comes back in the next sync, both are real and the new one books. Using the new one keeps an entry the old sync booked for the old one, rather than booking the new one beside it. A transaction split in Monarch shows as a missing parent and new parts, so remove the parent. A transaction on a Monarch account no import account maps is stored and booked nowhere, under Unmapped account in Review, where you map the account; its transactions then book.

```bash
istota money categories convert-monarch -u USER [--check PLAN.json | --apply PLAN.json | --revert]
istota money monarch switch-to-store -u USER [--cutover YYYY-MM-DD] [--household LEDGER] [--dry-run]
istota money monarch backfill -u USER --since YYYY-MM-DD [--until YYYY-MM-DD]
```

### Splitting a transaction

A transaction in the store can be split into parts, so that a ledger books only its share of it, or one charge books to several categories. A phone bill paid from a personal card, half of it a business cost, is a two-part split: 50% tagged `business`, and the rest. The household ledger, which takes everything, books the whole bill as before. The business ledger, which takes transactions tagged `business`, books 40.00 of the 80.00 bill. A warehouse receipt that is groceries, household supplies and a monitor is a split with a category on each part, and every ledger that takes it books three postings against one contra account.

A split has two to ten parts. Each part is a percentage of the whole transaction, a fixed amount, or the rest, and exactly one part is the rest, which takes what the others leave. A part can set its own category, add tags to the transaction's, and keep itself out of named ledgers. A part that sets none of these is booked as the transaction is. Percentages are rounded down to the cent and the rest takes the odd cents, so every entry balances and booking again writes the same cents. A part that comes to 0.00 is dropped, and a ledger left with no part gets no entry.

Each ledger books the parts it takes as one entry. Parts on the same account merge into one posting, and one contra posting balances them. A `book` posting for a ledger puts every part in that ledger on that account. The entry carries the transaction's tags plus any tag every part in it shares, so the business entry is tagged `#business` and the household entry is not. A part whose share comes to 0.00 posts nothing but still counts here, so a 100% part tagged `business` beside an empty rest does not tag the household entry. An entry for less than the whole transaction carries `full-amount` metadata with the statement amount, so a reader of that ledger can see why the entry is smaller than the charge. A transaction with no split books exactly as before. The tax estimate counts a share booked into the tax ledger like any other posting.

On the web, **Split** in the Classify dialog opens the parts. Each part has a share (a percentage or an amount), a category ("Same as transaction" when empty), tags, and the ledgers to keep it out of. The last part is the rest, with its amount worked out from the transaction. **Business share** fills in a percentage tagged with the tax ledger's route tag and the rest, and shows only when the tax ledger takes tagged transactions. The preview under the fields shows each ledger's entry before you save, and names a ledger that gets no entry. **Remove split** books the whole amount again. In Review, a split transaction has a Split badge, and a ledger that books part of it has a line such as `business: 40.00 of 80.00`.

A rule can split every transaction it matches. In the rule editor, **Split** under Then adds the parts; on the command line it is `--then "split:50%;tags=business|rest"`. A split rule is always firm, so Suggestion only cannot be turned on while a rule splits, and a shipped rule never splits anything. When two rules with a split match, the first in priority order decides. The rule test shows each ledger's share, figured on -100.00 when you give no amount. **Make a rule…** on a split transaction carries its split into the draft, and the offer to apply a rule counts the transactions whose split changes. Reset to rules removes a split you set, unless a rule gives one.

A split whose fixed amounts add up to more than the transaction does not fit. You cannot save one. While a transaction's split does not fit, the Classify dialog and `classify` refuse any other change to it until the same save changes or removes the split. **Don't book this anywhere** (`classify --skip`) is the exception: it saves and books the transaction nowhere, which takes it out of Review, since a split that books nowhere has nothing to fit. Accept, Leave out, Book into and Reset to rules also save, but the split is checked again when the transaction books, so it stays under Split does not fit unless Reset to rules gave it a split that fits. When a rule's split meets a smaller charge, or Monarch changes the amount under a split, the transaction waits in Review under Split does not fit: nothing new is booked for it and its entries stay as they are until the split fits. **Change the split** opens the Classify dialog.

Renaming a tag renames it inside every split, and a category or tag a split rule names cannot be deleted, as for any other rule.

The assistant splits a transaction when you ask it to, with `classify`:

```bash
istota-skill money classify 412 --split "50%;tags=business" --split rest --dry-run
istota-skill money classify 413 --split "62.40;category=Food › Groceries" \
    --split "18.99;category=Home › Supplies" --split "rest;category=Shopping › Electronics"
istota-skill money classify 412 --no-split
```

A part is its share (`50%`, `40.00` or `rest`), then optional `;category=LABEL` (a label or an id), `;tags=A,B` and `;skip=LEDGER,LEDGER`. `--dry-run` prints each ledger's entry without saving. A refusal names the part (`--split 2: ...`) and does not repeat what you typed.

Only transactions in the store can be split. Entries the older Monarch profile sync booked, `import-csv` entries and hand-typed entries are corrected in the ledger, as before.

### Settling invoices from the feed

Automatic payment detection starts disabled for every billing entity, including entities created before this setting existed. To enable it, open Money → Settings → Invoicing → Edit entity, switch on “Automatically detect invoice payments”, then choose a ledger and its income account. The income account is the `Income:*` revenue account invoice payments are booked to. Declared accounts are available even before their first posting. Changing the ledger clears the old account; when there is exactly one eligible income account, it is selected for you. Save applies the settings to this entity independently of the page-wide ledger selection.

A new credit must match the entity’s selected ledger, exact income account and receiving bank account. The bank account remains the separate `Assets:*` condition; these settings do not change it or manual payment posting. The normal negative revenue posting in a payment is expected: matching uses the positive imported bank credit. Refunds and debits do not become payments. A profile name is not a ledger name, and identical account names in different ledgers do not match each other.

The operator CLI accepts the same settings on `company add`, `update` and the idempotent `ensure` command:

```bash
istota money company ensure -u alice --key acme \
  --payment-detection-enabled --payment-detection-ledger business \
  --payment-detection-income-account Income:Consulting
istota money company update -u alice --key acme --no-payment-detection-enabled
```

Config import/export uses `payment_detection_enabled`, `payment_detection_ledger` and `payment_detection_income_account` under `[companies.acme]`. A merge import preserves omitted company fields; `--replace` uses defaults for omitted fields. Imports and dry runs validate the selected pair against the user’s ledgers, canonicalize the ledger name case-insensitively, and require an exact declared `Income:*` account. Exports include the enabled flag even when false so reimporting a disabled configuration disables detection.

Switching detection off keeps its selections, even if the saved ledger has disappeared. Existing reviews and settlement history remain visible, and saved reviews can still be settled or dismissed after settings change. Invalid saved settings skip that entity while the ledger sync completes, and the sync result lists it under `invoice_matching.skipped` with the reason, as does a notification in the bell (pushed from the daily scheduled run). Matching checks only that the ledger can be read and opens the income account, so an unrelated error elsewhere in the ledger, such as one the same sync just appended, does not skip the entity; the settings form still refuses a ledger with any error when you choose a new ledger or income account, but saving an entity whose pair is unchanged only needs the same two things matching does. Legacy match rows without ledger and income-account metadata remain historical. Physical bank accounts mapped to the same ledger, bank and income accounts remain indistinguishable.

A sync books incoming payments into the ledger. It also closes the invoice each one paid, where it can say which: a credit that fits exactly one open invoice — same amount, issued no later than the payment — marks that invoice paid. Matching reads the detection ledger rather than only the credits the sync just imported, so a payment imported before its invoice was recorded, or during a run that skipped matching, is still found, provided it is dated on or after the invoice's issue date. A credit dated before the issue date is reported only by the sync that imports it, and is otherwise left for you to link by hand. It runs after every sync, after an invoice is created or generated, and when detection is switched on for an entity. It considers credits into the entity's bank account that post to its income account, have no match yet and are dated on or after the earliest open invoice for that account. A credit you have already decided on (settled, dismissed, unpaid or in review) is never taken again automatically, and each invoice you marked paid by hand claims one credit of its amount into its bank account, dated between its issue date and a week after the date you marked it paid, so a fixed monthly amount paid by hand does not settle the next month's invoice. That credit stays listed for a manual link, marked as one that may already have paid the other invoice. It records the payment directly rather than routing through `invoice paid`, because the sync has already written the income to the ledger and going through the command would post it twice.

Anything ambiguous is reported for you to settle rather than guessed at. Two open invoices at the same amount, two credits fitting one invoice, or a credit the sync just imported that fits to the cent but predates the invoice — all are named in the output and left alone. A credit is compared with the total stored when the invoice was issued. Paid and voided invoices are excluded from matching, and so is any invoice with a line whose service has left the config. A manual invoice's free-amount lines are not service lines, so they do not exclude it.

`--tolerance` allows for a wire fee. `--no-match-invoices` turns matching off for the run. `--match-invoices` cannot override a disabled entity. `invoice unpaid` undoes a match that was wrong. `invoice void` is not the inverse: it voids the invoice and releases its work to be billed again.

**Linking a payment by hand.** When matching misses, link the credit yourself instead of marking the invoice paid. On Business → Invoices, an open invoice's menu has Match payment…, which lists credits that have not paid an invoice, into the entity's bank account and on or after the issue date, nearest the total first. On Transactions, an income entry's menu has Mark as payment for…, which lists the open invoices of the entity whose bank account the credit landed in. From the CLI, `istota money invoice match INV-NNNNNN` lists the candidates and `istota money invoice match INV-NNNNNN LEDGER_TXN_ID` links one. A link marks the invoice paid on the credit's date and records the match, and posts nothing to the ledger. It lists only credits dated on or after the issue date, and refuses a credit whose amount is not the invoice total (the CLI's `--tolerance` allows a fee's difference), since partial payments and one credit paying several invoices are not supported. A paid invoice shows the credit that paid it, and the transaction shows the invoice it paid. Marking a linked invoice pending, or `invoice unpaid`, frees the credit to be linked again; the sync does not match it again on its own. Linking a credit that was dismissed or unpaid reuses its match row, and its reason records what it was before.

Matching runs once across all sync profiles rather than once per profile. `sync_all_profiles` fetches from Monarch once and dedups per profile, so two profiles can each book a credit fitting the same invoice; a per-profile pass would let whichever ran first settle it and leave the other unreported, with profile order deciding the winner.

## Business

The web dashboard's Business section is **Work | Invoices**, plus **Revenue register** when an entity has jurisdiction `PL`. Work is a full CRUD surface over the work log: entries addressed by stable id, with per-entry etags so a concurrent agent edit conflicts loudly instead of being silently reverted. Invoices lists every invoice, voided ones included, and is where invoices are generated, created by hand and voided. The invoicing config (clients, entities and services) is edited in money **Settings → Invoicing**, so nothing about invoicing needs the CLI.

### Work entries and invoices

Work entries and invoices live in the per-user money database. Every issued invoice number has a row there that is never deleted, holding the client, entity, issue date, the total computed when it was issued, its status (open, paid or voided) and the entries it covers. An entry counts as billed while an open or paid invoice lists it, and the database refuses a second active invoice for the same entry. Generating, voiding, marking paid or unpaid and creating an invoice each happen in one transaction. A generated PDF is written first and deleted again if its invoice cannot be recorded, so no PDF is left without an invoice behind it.

Numbers are never reused. The next number is above every number on record, voided ones included, and never below `next_invoice_number` in the invoicing config.

A stored total does not change when a service's rate changes later, so an invoice keeps showing what it billed. Payment matching uses the stored total too.

### Generating invoices

`invoice generate --period YYYY-MM` bills every unbilled entry dated on or before the end of that month, earlier months included. A client's work for one entity goes on one invoice, split by the client's bundles and the services it bills separately. An entry flagged **Invoice separately** (a checkbox on the work form, `--separate` on `istota money work add` and `update`) always gets an invoice of its own.

`invoice generate --entry UID` bills exactly the named entries and ignores `--period`; repeat `--entry` for more. Every named entry must exist and be unbilled, or nothing is written. In the web UI an unbilled entry's menu has **Generate invoice**, and the Invoices page has **Generate invoices** with optional client, entity and period filters. Both show a preview of the invoices, totals and entries before anything is issued. From the work page the issue is refused when the entry changed since the page loaded; from the Invoices page, a result that differs from the preview is shown as an error with the invoices that were issued. No email is sent to clients from either surface. **New manual invoice** takes the same lines as `invoice create`.

### Scheduled invoicing and its notices

A client with a monthly schedule is invoiced by the daily scheduled run on its schedule day (the last day of a shorter month), unless it was already invoiced that month. Every run that generates invoices leaves a notification in the bell listing each one, with its client and total, and pushes a short notice. When generation fails for a due client, the others are still invoiced and the bell gets a warning naming the client and the error. If nothing was issued for that client, the next day's run tries again. If some of its invoices were issued before the failure, they are listed like any other, and the month counts as invoiced: the rest of its work waits for next month's run or an invoice you create by hand. A reminder is not sent for a month you already invoiced by hand.

**Reminders.** A client's **Reminder days** (default 3) opens a window that many days before its next generation. The first scheduled run in that window leaves one reminder in the bell saying when the invoice generates and how much uninvoiced work it will bill, or that there is none yet. It fires once per generation. Set it to 0 to turn reminders off.

**Overdue notices.** An unpaid invoice is overdue once its due date (the issue date plus the client's terms in days) and the client's **Days until overdue** have passed; a client with 0 takes the invoicing default. The scheduled run leaves one notice per overdue invoice in the bell. It fires once per invoice and stays until you dismiss it or the invoice is paid or voided, in which case the next scheduled run closes it. A client whose terms are a label rather than a number of days has no due date and gets no overdue notice. Overdue notices go to the bell and its delivery settings; set the client's **Notifications** (or the invoicing default) to `none` to turn them off.

### Voiding

`invoice void NUMBER [--reason TEXT] [--replaced-by N,N] [--force] [--delete-pdf]`, or **Void invoice…** on an invoice's menu, voids the invoice and releases its entries so they can be billed again. The invoice stays on record with its total, the date it was voided, the reason and the invoices that replace it. Every replacement number must already exist; nothing links a void to its replacements automatically. A paid invoice needs `--force` (in the web dialog, a second checkbox) and keeps a note that it had been paid. Voiding an invoice twice is refused.

The PDF is kept and renamed with a `-VOID` suffix so it cannot be mistaken for a live invoice, unless `--delete-pdf` is given. A voided invoice still lists the entries it covered. Those entries can be edited and billed again but not removed, since the voided invoice keeps its record of them. `invoice list` and the Invoices page show voided invoices, muted with a Voided badge in the web UI, and leave them out of the outstanding count. `invoice list --active` hides them.

On the Invoices page, **Preview** opens an invoice's PDF in the file viewer, and **Download PDF** saves it. Neither is offered when the invoice has no PDF.

### Payments

`invoice paid` books the payment to the ledger: the bank account receives the invoice's stored total, and the income accounts are credited with the split recorded when the invoice was issued. Each service's work goes to its `income_account` (or `Income:<Service>`), and manual items go to `Income:Services`. A rate change after an invoice is issued does not change what its payment books. The bank account and currency are those of the entity stored on the invoice, for `invoice paid` and automatic payment detection alike, so changing a client's entity later does not move an old invoice's payment. If that entity has been deleted, the payment is refused rather than guessed. An entity with open invoices cannot be deleted, and work billed under another entity cannot be added to an invoice.

### Invoice currency

An invoice stores the currency it was issued in: the client's **Currency** when set, else the entity's, else the invoicing default. `invoice paid`, automatic payment detection and payment matching use that stored currency, so changing an entity's or client's currency later does not move an old invoice. Invoices issued before the currency was stored have none and fall back to the entity's current currency, as before. A credit in another currency is never matched to an invoice, automatically or by hand; matching is exact, in the invoice's currency.

### Tax jurisdiction

An entity can declare a **Tax jurisdiction**: United States (`US`), Poland (`PL`) or none. `US` and none issue the same plain invoice, with no tax content, so setting `US` on an existing entity changes nothing on its invoices. None is what an entity has until one is chosen.

### Polish invoices

For a `PL` entity, Settings → Invoicing asks for:

- on the entity: the NIP (checked against its check digit), the VAT-UE number if registered, the **VAT status** (`exempt_subjective` for the art. 113 exemption, or `registered`), the exemption basis (default `art. 113 ust. 1 ustawy o VAT`), the **VAT account** a registered entity's VAT is booked to (default `Liabilities:VAT:Payable`), the IBAN and SWIFT, an invoice number pattern (below) and the **Business start** date;
- on each client: country, tax ID, VAT number, whether it is a business, the currency it is billed in, an optional VAT treatment that overrides the automatic one, and the invoice language (`en`, `pl` or `pl-en`);
- on each service: the unit, PKWiU code, ryczałt rate and the domestic VAT rate.

A line typed on a manual invoice (**New manual invoice**, or `invoice create --item`) has no service to take these from, so it can state its own unit, PKWiU code and ryczałt rate, and for a VAT-registered entity its VAT rate: in the dialog's line fields, or after the amount as `--item '"Licence fee" 300 unit=szt. pkwiu=58.29 ryczalt_rate=8.5 vat_rate=8'`. Each is optional and checked as a service's is; a line with no VAT rate is charged 23%.

The operator CLI sets the same fields, each checked as the form checks it; an empty value clears one:

```bash
istota money company update -u USER --key jdg --jurisdiction PL --tax-id 5260000005 \
  --vat-status exempt_subjective --number-pattern "FV/{seq}/{yyyy}" --business-start 2027-07-01
  # also --vat-id, --exemption-basis, --bank-iban, --bank-swift, --vat-account
istota money client update -u USER --key krak --country PL --tax-id 1234563218 --currency PLN \
  --invoice-language pl-en   # also --vat-id, --is-business/--no-is-business, --vat-treatment
istota money service update -u USER --key consulting --unit h --pkwiu 62.02.30.0 \
  --ryczalt-rate 12 --vat-rate 23
```

The VAT treatment of a sale is decided at issue. A client's own treatment wins. A Polish buyer gets `zw` from an exempt seller and the service's rate from a registered one. A business elsewhere in the EU gets `np_II` with reverse charge, and both VAT numbers must be set. A business outside the EU gets `np_I` with reverse charge (art. 28b). A consumer abroad is refused until the client has a treatment set.

At issue the invoice's tax content is frozen into the invoice as a snapshot and never recomputed: both tax IDs, the sale date or period, each line's unit, PKWiU, ryczałt rate and rate code, the totals by rate, the annotations, and for an invoice not in PLN the NBP rate. The sale is the calendar month or months the work falls in (with `--period`, through the end of that month), capped at the issue date, or one day when all the work is on one day. The rate is the NBP table of the last working day before the earlier of the issue date and the end of the sale (art. 31a), so July's work invoiced on 31 July takes the 30 July table. If no rate can be had, the invoice is not issued.

**An invoice that charges VAT** (23, 8 or 5%) is stored with its gross total, the amount the client pays. The VAT is in the invoice's currency, and an invoice in another currency also states it in PLN at the snapshot's NBP rate. The split recorded at issue credits the income accounts with the net amounts and the entity's **VAT account** with the VAT, so `invoice paid` books the bank +gross, income −net and VAT −vat. Open the VAT account in the ledger first, or the payment fails the ledger check and is not recorded. Only an entity whose VAT status is `registered` can charge VAT: a client treatment of 23, 8 or 5% on any other entity's invoice is refused. The VAT is booked when the invoice is paid, like the income. For a foreign-currency invoice the ledger holds the VAT in that currency; the PLN amount owed is the one printed on the invoice. Automatic payment detection does not settle such an invoice: the imported credit books the whole amount to the income account, so the match waits in review until you have moved the VAT to its account in the ledger.

The PDF prints from the snapshot: seller and buyer with their tax numbers and countries, the sale date or period, the lines, a totals table by rate, the annotations ("Odwrotne obciążenie / Reverse charge", the exemption basis, or "not subject to Polish VAT, place of supply outside Poland (Art. 28b)"), and "Kurs NBP {table} z {date}: 1 USD = 4.1458 PLN" for a foreign-currency invoice. Labels follow the client's invoice language, from a fixed set of legal wording that no model translates, and amounts are formatted for it (`5 000,00 zł` on a Polish invoice).

An invoice that cannot be issued as it stands is refused with a reason: a missing NIP or VAT number, a consumer abroad without a treatment, work dated after the issue date (advance invoices are not supported), no NBP rate, VAT asked of an entity not registered for it, or the exemption limit (below). Generation skips a refused client and issues the others; the CLI exits 1 naming the reason, the web answers with it, and the scheduled run puts it in its failure notice. The preview (`invoice generate --dry-run`, and the Generate invoices dialog) runs the same checks and writes nothing: it lists each client issuing would refuse under `refused`, with the reason, beside the invoices that would issue, each at the total it would be stored with. It reads only the NBP rates already stored, so a currency with none stored yet is reported as missing a rate; issuing fetches it, or `istota money fx sync` fetches it first. Nothing in this talks to KSeF yet.

### Number series

An entity can number its invoices in a series of its own with **Invoice numbers**, a pattern such as `FV/{seq}/{yyyy}`. `{seq}` (or `{seq:4}`, zero-padded) must appear once; `{yyyy}` restarts the sequence every year and `{mm}` every month (only together with `{yyyy}`); other text may use letters, digits and `/ _ . -`. An empty pattern keeps the global `INV-000001` sequence and `next_invoice_number`, so existing numbering is unchanged.

The series follows the issue date, so an invoice dated in December but issued in January continues December's year. Numbers are never reused: a voided number stays taken. Two entities may not share a pattern, and a changed pattern that could produce a number another entity issued, or a number outside the entity's own series, is refused. Going back to an earlier pattern of the same entity is accepted, since its series carries on past the numbers it holds. A number with slashes works everywhere a number is typed or linked (`invoice paid FV/7/2027`, the invoice's menu, its PDF).

### Revenue register and the VAT exemption limit

For a `PL` entity, Business → **Revenue register** lists the ryczałt revenue record (ewidencja przychodów) for a year. It is built from the entity's issued invoices each time it is read, and voided invoices are left out. Each row has:

- the revenue date: the earliest of the sale's end, the issue date and the payment date, so a payment received before the invoice moves it earlier (art. 14 PIT);
- the amount in the invoice's currency, the NBP rate of the last working day before the revenue date with its table, and the amount in PLN;
- the PLN amount split across the lines' ryczałt rates in proportion to their net amounts, the rounding cent going to the largest share.

A line with no ryczałt rate is listed under **No rate** and its row is marked **check** and shown first, since an unclear record lets the tax office apply the highest rate; set the rate on the service. A row whose NBP rate cannot be found has no PLN amount and says so. The page reads the rates already stored; `istota money revenue-register` fetches a missing one. The page shows totals per rate, and **CSV** downloads the register with JPK_EWP's column order: Lp, data wpisu, data uzyskania przychodu, nr dowodu, kontrahent, waluta, kwota w walucie, kurs, tabela NBP, one column per rate, razem, uwagi.

```bash
istota money revenue-register -u USER --entity jdg [--year 2027] [--format json|table|csv]
istota-skill money revenue-register --entity jdg [--year 2027] [--format json|csv]
```

An entity with VAT status `exempt_subjective` keeps the art. 113 exemption while its yearly sales with a Polish place of supply (the `zw` lines, in PLN at each invoice's own NBP rate) stay within the limit: 240,000 zł for 2026 and 2027. In the year of the entity's **Business start**, the limit is pro rata by the days from that date to the end of the year. The limits are versioned data in `src/istota/money/data/pl_vat_limits.json`, each with its source and the date it was checked; a year not in the file takes the latest earlier year's limit, and the page says so.

The register page shows how much of the year's limit is used. From 80% the generate preview warns with the running total including the invoices it is about to issue, and the notification bell gets a **VAT exemption limit** notice after each invoice that leaves the entity at 80% or more (the daily run checks too). An invoice that would take the sales past the limit is refused: the exemption ends at that transaction and the law taxes it, so the entity must switch to `registered` before issuing it.

### Invoice dates

Each invoice row holds its issue date. Generation stores the date it put on the PDF rather than taking a fresh `date.today()`, which would disagree with the document across midnight. The matcher and both invoice lists read that one date.

Invoices raised before issue dates were recorded were given a fallback date when they were imported: the latest work billed on them, which is also what their listed date shows.

### Moving from the yearly work files

Older installs kept the work log in `invoices/work/{year}.toml` files and had no invoice records. The first time the work log is used after the upgrade, those files are imported into the money database, building one invoice record per invoice number the entries carried. The import only goes ahead when it can re-read everything it wrote and match it field by field against the files. A voided invoice from before the upgrade left nothing in the files to rebuild, so its number stays a gap until you record it: `invoice record-void NUMBER --client KEY --date YYYY-MM-DD --total AMOUNT --voided-on YYYY-MM-DD [--reason TEXT] [--replaced-by N,N] [--entity KEY] [--was-paid]` writes it as a voided invoice with no work entries, from the details you give. Only a number below the highest one issued that has no record is accepted, and a PDF still on disk under that number gets the `-VOID` suffix.

After a successful import each file is renamed `{year}.toml.migrated` in place, unchanged. Nothing reads the renamed files while the database holds the work log. A `{year}.toml` that appears again later, from a sync conflict or a restored copy, is renamed aside the same way and never read.

The renamed files are the copy to go back to if `money.db` is lost or restored from a backup taken before the import. The database then has no record of the import, and the import refuses rather than start an empty work log while a `{year}.toml.migrated` has no `{year}.toml` beside it. Rename each `{year}.toml.migrated` back to `{year}.toml` and run `istota money work migrate -u USER`.

The import refuses, writing nothing to the database and leaving the files untouched, when a year file cannot be read, an entry has no uid, two entries share a uid, an entry has a paid date but no invoice, or the entries on one invoice disagree on the paid date. Until it is fixed, every work and invoice command returns `work log migration blocked: <reason>` and the web money routes answer 503 with the same text. Fix it with the operator CLI:

```bash
istota money work backfill-ids -u USER    # gives every entry a uid
istota money work migrate -u USER --dry-run   # check the import, write nothing
istota money work migrate -u USER         # run it
```

### Backups

`money.db` is one of the per-user module databases the scheduled database backup snapshots, daily by default, so the work log and invoice records are backed up with everything else in it. The snapshots go to dated directories under `Backups/db/snapshots/` in the workspace (or `[scheduler] db_backup_dir`), the newest seven are kept by default (`db_backup_retention`), and `db_restore` puts one back. See [Database](../architecture/database.md).

### Exporting

A backup is for recovery. To read the work log in a spreadsheet or keep a copy outside the database, export it: `istota money work export -u USER [--format csv|json] [--year YYYY] [--out PATH]`, the same verb through the money skill, or the download menu on the Work and Invoices pages. The export only reads.

- **CSV** has one row per work entry, with its invoice number, that invoice's status (open or paid), issue and paid dates, and any voided invoices that also covered the entry. A text cell that a spreadsheet would read as a formula is written with a leading `'`.
- **JSON** holds every entry and every invoice, voided ones included with their stored totals, income split, void reason, replacements and the entries they covered. It is complete enough to rebuild the store.

`--year` keeps the entries dated in that year and the invoices that cover them. On the Work page the download follows the year filter. Without `--out` the export goes to stdout.

## Taxes

A quarterly estimated-tax calculator at `/money/taxes` — the one page in the module that computes a number you send to a government, which shapes how it is built.

Istota currently supports only US self-employment tax estimates: federal and state income tax and self-employment tax on a US return. It does not estimate any other country's taxes. The estimate is for reference and estimation only, comes with no guarantee of accuracy, and is not tax advice. Check every figure against the IRS and your state tax authority before you pay. The estimator page and its settings page both say so.

Rate data is versioned data, not constants: a bundled registry carries federal and per-state years, each naming the document it was transcribed from and the date it was last checked. Three signals fall out of that provenance and render on the page: attribution per jurisdiction, a **missing-year warning** when resolution fell back to a different year, and an **age warning** when the last check predates the tax year. A year the authority has not published yet resolves to the previous year's table *and says so*, rather than reporting last year's numbers as this year's.

State tax is a real dimension rather than a California special case: `state = ""` (the default) means no state tax, and an unsupported code returns an explicit reason (`no_income_tax`, `no_brackets`, `unknown_state`) so the page drops the state column entirely instead of rendering a misleading zero. Installment schedules are per-state.

Four filing statuses are supported: single, married filing jointly, married filing separately and head of household. Every bundled federal and state year carries brackets and a standard deduction for each. A state with no head-of-household status of its own (Kentucky, Michigan, Pennsylvania) uses its single figures, as its instructions tell a federal head-of-household filer to do. Married filing separately takes the $75,000 safe-harbor AGI threshold (the others take $150,000) and the $125,000 Additional Medicare Tax threshold (joint returns take $250,000, single and head of household $200,000). Set the status on the settings page, with `istota money tax set --filing-status`, or in an imported config. The default is married filing jointly.

The required annual payment follows each jurisdiction's own safe-harbor rule. Federally that is the lesser of 90% of this year's tax and 100% of last year's, or 110% when last year's AGI was over the threshold. Each bundled state has its own rule, also versioned data with a source and a check date: Colorado and Georgia take 70% of this year's tax, Georgia, Illinois, Louisiana, North Carolina and Pennsylvania have no higher prior-year share, and California drops the prior-year option once this year's California AGI reaches $1,000,000 ($500,000 married filing separately). California, Iowa and Kentucky measure their 110% threshold on last year's state AGI, which is a separate optional field (`--prior-year-state-agi`); left blank, federal AGI stands in and the page says so. A state with rates but no bundled rule gets the federal rule, with a notice. A state's due dates, de minimis amount and the conditions on its prior-year option are recorded in the rule's notes and not computed.

Rates are deliberately not fetched from anywhere. The IRS publishes nothing machine-readable, and fetching would not have prevented the class of bug this design targets — a tax year whose *structure* changed returns current-looking thresholds from a bracket API and still produces a wrong answer. What is wanted is knowing when the numbers are stale, which needs no dependency.

The estimate projects from completed months, so income posted in the current month is left out of it. That income appears on its own line, marked as not yet in the projection.

Self-employment income to date is annualized: multiplied by 12 over the months it covers, as Form 2210 Schedule AI does. A business loss is annualized the same way as a profit, for you and for your spouse, so a $6,000 loss after three months counts as a $24,000 loss for the year. That lowers the estimate, and it is the pitfall to watch: an early-year loss often turns around, and if the business recovers later in the year, the year's tax will be higher than the estimate. Where the required payment is figured from this year's tax, the installments the page asks for can then come out too low, and later ones have to make up the difference; where it is figured from last year's tax, the installments stay the same and more is due when you file. The taxes page says which whenever a loss is annualized from fewer than 12 months. If you expect the business to recover, you may want to pay more than the page shows.

Self-employment income comes from one ledger, the one marked **Use for tax calculations** on Settings → Ledgers → the ledger's page (or `istota money ledgers tax --name NAME`; `--clear` unsets it). At most one ledger has it, and setting it on another moves it. The estimate reads that ledger whatever ledger the header has selected, and the taxes page names it. With no tax ledger, the estimate counts no self-employment income and says so rather than reading another ledger. Archiving the tax ledger clears the setting. On upgrade, the first ledger in the order is marked, which is the ledger the estimate read before.

Settings → Taxes lists the tax ledger's Income and Expenses accounts with their totals for the tax year. Tick an account to count it, as an exact pattern for that account, and tick "With its subaccounts" to count the accounts under it too. Accounts with postings this year that nothing counts are listed as not counted, on the settings page and on the taxes page, so a new income account shows up as a decision to make. Under **Advanced**, the stored patterns stay editable as regular expressions anchored at the start of the account name, each with the accounts it matches. `istota money tax accounts [--year]` prints the same view. The assistant reads it with `istota-skill money tax accounts` and changes patterns with `istota-skill money tax pattern add|remove`.

A disclaimer naming what is not modelled (local taxes, credits, AMT, itemizing, whether you qualify as head of household, and the rules that change the tax on a separate return) renders persistently on both the estimate and its settings page.

## Portfolio

Point-in-time investment tracking. Fidelity Portfolio Positions CSV exports import as **snapshots** into the per-user money DB, content-hash deduped. Snapshots never touch the beancount ledgers.

The account registry and symbol classifications are per-user data, auto-populated on import and editable at `/money/settings/portfolio`. Classification resolves at read time, so an edit retroactively reclassifies history. New symbols auto-classify on import via ticker-metadata lookup then offline description heuristics; an automatic write can never replace an existing row, so a user edit always wins — including a deliberate `Unclassified`. `[money] autoclass_lookup` gates the third-party lookup.

```bash
istota-skill money portfolio <import|snapshots|summary|history|diff|accounts|classify>
```

The web tab is **Overview | History | Import**: allocation charts, holdings, value over time, and snapshot diffs. A file imported from the web page may be up to 25 MiB; a larger one is refused before it is read, and `istota money portfolio import` takes a local file with no limit.

## Experimental

Two operations are behind operator feature flags — `lots` (tax lots, `money_tax`) and `wash-sales` (`money_wash_sales`). See [experimental features](../reference/experimental-features.md).

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `[money] autoclass_lookup` | `true` | Allow portfolio auto-classification to look up unknown symbols |
| `[money] fx_sources` | `["NBP"]` | Exchange-rate sources the daily money job fetches from (`"NBP"`, `"ECB"`); empty turns the fetch off. See [Exchange rates](#exchange-rates) |

Everything else — clients, entities, services, tax config, portfolio accounts — lives in the per-user money DB, not in `config.toml`.

A review saves its chosen invoice and marks it paid in one transaction. If settlement is interrupted, retry the same credit and invoice with `invoice review settle`; it finishes that decision without paying another candidate. A refusal before any invoice is chosen leaves the other candidates available.
