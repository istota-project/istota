-- money.db as v0.57.0 leaves it on a fresh install: config_store.init_db then
-- money.db.init_db, dumped with sqlite3's iterdump. The schema and the seed rows
-- (rules, categories, sentinels) are that release's own. Read by
-- tests/money/test_money_migration_from_release.py; regenerate only from a tag.
BEGIN TRANSACTION;
CREATE TABLE category_ledger_accounts (
    category_id INTEGER NOT NULL REFERENCES money_categories(id) ON DELETE CASCADE,
    ledger      TEXT NOT NULL,          -- stored lowercased
    account     TEXT NOT NULL,
    PRIMARY KEY (category_id, ledger)
);
CREATE TABLE csv_imported_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    source_file TEXT,
    imported_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE import_account_ledgers (
    import_account_id INTEGER NOT NULL REFERENCES import_accounts(id) ON DELETE CASCADE,
    ledger            TEXT NOT NULL,          -- lowercased
    account           TEXT NOT NULL,
    PRIMARY KEY (import_account_id, ledger)
);
CREATE TABLE import_accounts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source           TEXT NOT NULL,
    source_account   TEXT NOT NULL,
    label            TEXT NOT NULL DEFAULT '',
    starts_on        TEXT,
    monarch_account  TEXT NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 1, ends_on TEXT,
    UNIQUE (source, source_account)
);
CREATE TABLE invoice_lines (
    invoice_number TEXT NOT NULL REFERENCES invoices(number),
    entry_uid TEXT NOT NULL REFERENCES work_entries(uid),
    active INTEGER NOT NULL DEFAULT 1,
    -- The line as issued, JSON; NULL on an invoice issued before snapshots.
    line TEXT,
    PRIMARY KEY (invoice_number, entry_uid)
);
CREATE TABLE invoice_overdue_notified (
    invoice_number TEXT PRIMARY KEY,
    notified_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE invoice_payment_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_txn_id TEXT NOT NULL UNIQUE,
    monarch_id TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    txn_date TEXT NOT NULL,
    amount REAL NOT NULL,
    payee TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    ledger TEXT NOT NULL DEFAULT '',
    income_account TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    invoice_number TEXT,
    candidates TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);
CREATE TABLE invoice_schedule_state (
    client_key TEXT PRIMARY KEY,
    last_reminder_at TEXT,
    last_generation_at TEXT
);
CREATE TABLE invoices (
    number TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    entity TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    issue_date TEXT NOT NULL,
    total REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open','paid','voided')),
    paid_date TEXT,
    voided_at TEXT,
    was_paid INTEGER NOT NULL DEFAULT 0,
    void_reason TEXT NOT NULL DEFAULT '',
    replaced_by TEXT NOT NULL DEFAULT '[]',
    pdf_path TEXT NOT NULL DEFAULT '',
    manual INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    -- {income account: amount} at issue, summing to total; payment posts this.
    income_lines TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE invoicing_clients (
    key                 TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    address             TEXT,
    email               TEXT,
    terms               TEXT,
    ar_account          TEXT,
    entity              TEXT,
    schedule            TEXT NOT NULL DEFAULT 'on-demand',
    schedule_day        INTEGER NOT NULL DEFAULT 1,
    reminder_days       INTEGER NOT NULL DEFAULT 3,
    notifications       TEXT,
    days_until_overdue  INTEGER NOT NULL DEFAULT 0,
    ledger_posting      INTEGER NOT NULL DEFAULT 1,
    bundles_json        TEXT NOT NULL DEFAULT '[]',
    separate_json       TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE invoicing_companies (
    key                  TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    address              TEXT,
    email                TEXT,
    payment_instructions TEXT,
    logo                 TEXT,
    ar_account           TEXT,
    bank_account         TEXT,
    currency             TEXT,
    payment_detection_enabled INTEGER NOT NULL DEFAULT 0,
    payment_detection_ledger TEXT NOT NULL DEFAULT '',
    payment_detection_income_account TEXT NOT NULL DEFAULT ''
);
CREATE TABLE invoicing_services (
    key            TEXT PRIMARY KEY,
    display_name   TEXT NOT NULL,
    rate           REAL NOT NULL,
    type           TEXT NOT NULL DEFAULT 'hours',
    income_account TEXT
);
CREATE TABLE invoicing_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE kv_store (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE ledger_routes (
    ledger              TEXT PRIMARY KEY,     -- lowercased
    takes               TEXT NOT NULL,        -- all | tagged | none
    tag                 TEXT NOT NULL DEFAULT '',
    default_contra      TEXT NOT NULL DEFAULT '',
    hold_model_routing  INTEGER NOT NULL DEFAULT 1,
    sort                INTEGER NOT NULL DEFAULT 0
, archived_at TEXT, books_from TEXT, adopts_profile TEXT NOT NULL DEFAULT '', tax_ledger INTEGER NOT NULL DEFAULT 0);
CREATE TABLE monarch_account_map (
    profile_id        INTEGER NOT NULL,
    monarch_name      TEXT NOT NULL,
    beancount_account TEXT NOT NULL,
    PRIMARY KEY(profile_id, monarch_name),
    FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
);
CREATE TABLE monarch_category_map (
    profile_id        INTEGER NOT NULL,
    monarch_category  TEXT NOT NULL,
    beancount_account TEXT NOT NULL,
    PRIMARY KEY(profile_id, monarch_category),
    FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
);
CREATE TABLE monarch_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name                  TEXT NOT NULL UNIQUE,
    ledger                TEXT NOT NULL,
    lookback_days         INTEGER,
    default_account       TEXT,
    recategorize_account  TEXT
);
INSERT INTO "monarch_profiles" VALUES(0,'__global__','',NULL,NULL,NULL);
CREATE TABLE monarch_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE monarch_synced_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    monarch_transaction_id TEXT NOT NULL,
    synced_at TEXT DEFAULT (datetime('now')),
    tags_json TEXT,
    amount REAL,
    merchant TEXT,
    posted_account TEXT,
    contra_account TEXT,
    txn_date TEXT,
    content_hash TEXT,
    recategorized_at TEXT,
    profile TEXT NOT NULL DEFAULT '',
    -- What the mapping consumed and which rules answered. Nullable, because
    -- a row synced before rule tracing has no honest value for any of them.
    src_category TEXT,
    src_account TEXT,
    src_source TEXT,
    rule_ids TEXT,
    -- The payee and statement text as the source sent them; `merchant` is
    -- the payee as booked, after any rename rule.
    src_payee TEXT,
    src_description TEXT,
    -- A v2 classification's output: the category and the tags it booked.
    category_id INTEGER,
    tags_out TEXT,
    UNIQUE(monarch_transaction_id, profile)
);
CREATE TABLE monarch_tag_filters (
    profile_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    tag        TEXT NOT NULL,
    PRIMARY KEY(profile_id, kind, tag),
    FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
);
CREATE TABLE money_bookings (
    transaction_id  INTEGER NOT NULL REFERENCES money_transactions(id) ON DELETE CASCADE,
    ledger          TEXT NOT NULL,            -- lowercased
    entry_id        TEXT,                     -- the entry's id: metadata; NULL while held
    posting_account TEXT,
    contra_account  TEXT,
    -- booked | held | removed | diverged | legacy | excluded
    state           TEXT NOT NULL,
    booked_at       TEXT,
    updated_at      TEXT NOT NULL,
    -- Why it is held or excluded: model_tag | before_books_from | possible_legacy_duplicate
    reason          TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (transaction_id, ledger)
);
CREATE TABLE money_categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    group_name  TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    account     TEXT NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    origin      TEXT NOT NULL DEFAULT 'user',
    sort        INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
INSERT INTO "money_categories" VALUES(1,'Salary','','income','Income:Salary',0,'seed',0,'','2026-12-21T18:10:21.777505+00:00','2026-12-21T18:10:21.777505+00:00');
INSERT INTO "money_categories" VALUES(2,'Interest','','income','Income:Interest',0,'seed',0,'','2026-12-21T18:10:21.777661+00:00','2026-12-21T18:10:21.777661+00:00');
INSERT INTO "money_categories" VALUES(3,'Dividends','','income','Income:Dividends',0,'seed',0,'','2026-12-21T18:10:21.777708+00:00','2026-12-21T18:10:21.777708+00:00');
INSERT INTO "money_categories" VALUES(4,'Investment','','income','Income:Investment',0,'seed',0,'','2026-12-21T18:10:21.777748+00:00','2026-12-21T18:10:21.777748+00:00');
INSERT INTO "money_categories" VALUES(5,'Refunds','','income','Income:Refunds',0,'seed',0,'','2026-12-21T18:10:21.777786+00:00','2026-12-21T18:10:21.777786+00:00');
INSERT INTO "money_categories" VALUES(6,'Groceries','Food','expense','Expenses:Food:Groceries',0,'seed',0,'','2026-12-21T18:10:21.777825+00:00','2026-12-21T18:10:21.777825+00:00');
INSERT INTO "money_categories" VALUES(7,'Restaurants','Food','expense','Expenses:Food:Restaurants',0,'seed',0,'','2026-12-21T18:10:21.777863+00:00','2026-12-21T18:10:21.777863+00:00');
INSERT INTO "money_categories" VALUES(8,'Other','Food','expense','Expenses:Food:Other',0,'seed',0,'','2026-12-21T18:10:21.778053+00:00','2026-12-21T18:10:21.778053+00:00');
INSERT INTO "money_categories" VALUES(9,'Coffee','Food','expense','Expenses:Food:Coffee',0,'seed',0,'','2026-12-21T18:10:21.778113+00:00','2026-12-21T18:10:21.778113+00:00');
INSERT INTO "money_categories" VALUES(10,'Gas','Transport','expense','Expenses:Transport:Gas',0,'seed',0,'','2026-12-21T18:10:21.778155+00:00','2026-12-21T18:10:21.778155+00:00');
INSERT INTO "money_categories" VALUES(11,'Parking','Transport','expense','Expenses:Transport:Parking',0,'seed',0,'','2026-12-21T18:10:21.778194+00:00','2026-12-21T18:10:21.778194+00:00');
INSERT INTO "money_categories" VALUES(12,'Insurance','Transport','expense','Expenses:Transport:Insurance',0,'seed',0,'','2026-12-21T18:10:21.778234+00:00','2026-12-21T18:10:21.778234+00:00');
INSERT INTO "money_categories" VALUES(13,'CarPayment','Transport','expense','Expenses:Transport:CarPayment',0,'seed',0,'','2026-12-21T18:10:21.778272+00:00','2026-12-21T18:10:21.778272+00:00');
INSERT INTO "money_categories" VALUES(14,'Transit','Transport','expense','Expenses:Transport:Transit',0,'seed',0,'','2026-12-21T18:10:21.778308+00:00','2026-12-21T18:10:21.778308+00:00');
INSERT INTO "money_categories" VALUES(15,'Rideshare','Transport','expense','Expenses:Transport:Rideshare',0,'seed',0,'','2026-12-21T18:10:21.778344+00:00','2026-12-21T18:10:21.778344+00:00');
INSERT INTO "money_categories" VALUES(16,'Other','Transport','expense','Expenses:Transport:Other',0,'seed',0,'','2026-12-21T18:10:21.778379+00:00','2026-12-21T18:10:21.778379+00:00');
INSERT INTO "money_categories" VALUES(17,'Rent','Housing','expense','Expenses:Housing:Rent',0,'seed',0,'','2026-12-21T18:10:21.778418+00:00','2026-12-21T18:10:21.778418+00:00');
INSERT INTO "money_categories" VALUES(18,'Mortgage','Housing','expense','Expenses:Housing:Mortgage',0,'seed',0,'','2026-12-21T18:10:21.778452+00:00','2026-12-21T18:10:21.778452+00:00');
INSERT INTO "money_categories" VALUES(19,'Utilities','Housing','expense','Expenses:Housing:Utilities',0,'seed',0,'','2026-12-21T18:10:21.778488+00:00','2026-12-21T18:10:21.778488+00:00');
INSERT INTO "money_categories" VALUES(20,'Internet','Housing','expense','Expenses:Housing:Internet',0,'seed',0,'','2026-12-21T18:10:21.778523+00:00','2026-12-21T18:10:21.778523+00:00');
INSERT INTO "money_categories" VALUES(21,'Phone','Housing','expense','Expenses:Housing:Phone',0,'seed',0,'','2026-12-21T18:10:21.778557+00:00','2026-12-21T18:10:21.778557+00:00');
INSERT INTO "money_categories" VALUES(22,'Improvement','Housing','expense','Expenses:Housing:Improvement',0,'seed',0,'','2026-12-21T18:10:21.778592+00:00','2026-12-21T18:10:21.778592+00:00');
INSERT INTO "money_categories" VALUES(23,'Insurance','Housing','expense','Expenses:Housing:Insurance',0,'seed',0,'','2026-12-21T18:10:21.778628+00:00','2026-12-21T18:10:21.778628+00:00');
INSERT INTO "money_categories" VALUES(24,'Shopping','','expense','Expenses:Shopping',0,'seed',0,'','2026-12-21T18:10:21.778664+00:00','2026-12-21T18:10:21.778664+00:00');
INSERT INTO "money_categories" VALUES(25,'Clothing','Shopping','expense','Expenses:Shopping:Clothing',0,'seed',0,'','2026-12-21T18:10:21.778699+00:00','2026-12-21T18:10:21.778699+00:00');
INSERT INTO "money_categories" VALUES(26,'Electronics','Shopping','expense','Expenses:Shopping:Electronics',0,'seed',0,'','2026-12-21T18:10:21.778735+00:00','2026-12-21T18:10:21.778735+00:00');
INSERT INTO "money_categories" VALUES(27,'Amazon','Shopping','expense','Expenses:Shopping:Amazon',0,'seed',0,'','2026-12-21T18:10:21.778771+00:00','2026-12-21T18:10:21.778771+00:00');
INSERT INTO "money_categories" VALUES(28,'Entertainment','','expense','Expenses:Entertainment',0,'seed',0,'','2026-12-21T18:10:21.778807+00:00','2026-12-21T18:10:21.778807+00:00');
INSERT INTO "money_categories" VALUES(29,'Streaming','Entertainment','expense','Expenses:Entertainment:Streaming',0,'seed',0,'','2026-12-21T18:10:21.778843+00:00','2026-12-21T18:10:21.778843+00:00');
INSERT INTO "money_categories" VALUES(30,'Movies','Entertainment','expense','Expenses:Entertainment:Movies',0,'seed',0,'','2026-12-21T18:10:21.778879+00:00','2026-12-21T18:10:21.778879+00:00');
INSERT INTO "money_categories" VALUES(31,'Games','Entertainment','expense','Expenses:Entertainment:Games',0,'seed',0,'','2026-12-21T18:10:21.778915+00:00','2026-12-21T18:10:21.778915+00:00');
INSERT INTO "money_categories" VALUES(32,'Health','','expense','Expenses:Health',0,'seed',0,'','2026-12-21T18:10:21.778950+00:00','2026-12-21T18:10:21.778950+00:00');
INSERT INTO "money_categories" VALUES(33,'Doctor','Health','expense','Expenses:Health:Doctor',0,'seed',0,'','2026-12-21T18:10:21.778995+00:00','2026-12-21T18:10:21.778995+00:00');
INSERT INTO "money_categories" VALUES(34,'Pharmacy','Health','expense','Expenses:Health:Pharmacy',0,'seed',0,'','2026-12-21T18:10:21.779038+00:00','2026-12-21T18:10:21.779038+00:00');
INSERT INTO "money_categories" VALUES(35,'Insurance','Health','expense','Expenses:Health:Insurance',0,'seed',0,'','2026-12-21T18:10:21.779075+00:00','2026-12-21T18:10:21.779075+00:00');
INSERT INTO "money_categories" VALUES(36,'Travel','','expense','Expenses:Travel',0,'seed',0,'','2026-12-21T18:10:21.779112+00:00','2026-12-21T18:10:21.779112+00:00');
INSERT INTO "money_categories" VALUES(37,'Hotels','Travel','expense','Expenses:Travel:Hotels',0,'seed',0,'','2026-12-21T18:10:21.779148+00:00','2026-12-21T18:10:21.779148+00:00');
INSERT INTO "money_categories" VALUES(38,'Flights','Travel','expense','Expenses:Travel:Flights',0,'seed',0,'','2026-12-21T18:10:21.779184+00:00','2026-12-21T18:10:21.779184+00:00');
INSERT INTO "money_categories" VALUES(39,'Education','','expense','Expenses:Education',0,'seed',0,'','2026-12-21T18:10:21.779220+00:00','2026-12-21T18:10:21.779220+00:00');
INSERT INTO "money_categories" VALUES(40,'Books','Education','expense','Expenses:Education:Books',0,'seed',0,'','2026-12-21T18:10:21.779257+00:00','2026-12-21T18:10:21.779257+00:00');
INSERT INTO "money_categories" VALUES(41,'Subscriptions','','expense','Expenses:Subscriptions',0,'seed',0,'','2026-12-21T18:10:21.779294+00:00','2026-12-21T18:10:21.779294+00:00');
INSERT INTO "money_categories" VALUES(42,'Gifts','','expense','Expenses:Gifts',0,'seed',0,'','2026-12-21T18:10:21.779331+00:00','2026-12-21T18:10:21.779331+00:00');
INSERT INTO "money_categories" VALUES(43,'Charity','','expense','Expenses:Charity',0,'seed',0,'','2026-12-21T18:10:21.779367+00:00','2026-12-21T18:10:21.779367+00:00');
INSERT INTO "money_categories" VALUES(44,'Fees','','expense','Expenses:Fees',0,'seed',0,'','2026-12-21T18:10:21.779403+00:00','2026-12-21T18:10:21.779403+00:00');
INSERT INTO "money_categories" VALUES(45,'Bank','Fees','expense','Expenses:Fees:Bank',0,'seed',0,'','2026-12-21T18:10:21.779442+00:00','2026-12-21T18:10:21.779442+00:00');
INSERT INTO "money_categories" VALUES(46,'ATM','Fees','expense','Expenses:Fees:ATM',0,'seed',0,'','2026-12-21T18:10:21.779484+00:00','2026-12-21T18:10:21.779484+00:00');
INSERT INTO "money_categories" VALUES(47,'Transfers','','transfer','Equity:Transfers',0,'seed',0,'','2026-12-21T18:10:21.779521+00:00','2026-12-21T18:10:21.779521+00:00');
INSERT INTO "money_categories" VALUES(48,'CreditCard','','transfer','Liabilities:CreditCard',0,'seed',0,'','2026-12-21T18:10:21.779559+00:00','2026-12-21T18:10:21.779559+00:00');
INSERT INTO "money_categories" VALUES(49,'Cash','','expense','Expenses:Cash',0,'seed',0,'','2026-12-21T18:10:21.780671+00:00','2026-12-21T18:10:21.780671+00:00');
INSERT INTO "money_categories" VALUES(50,'Professional','Business','expense','Expenses:Business:Professional',0,'seed',0,'','2026-12-21T18:10:21.780879+00:00','2026-12-21T18:10:21.780879+00:00');
INSERT INTO "money_categories" VALUES(51,'Shipping','Business','expense','Expenses:Business:Shipping',0,'seed',0,'','2026-12-21T18:10:21.780934+00:00','2026-12-21T18:10:21.780934+00:00');
INSERT INTO "money_categories" VALUES(52,'Maintenance','Transport','expense','Expenses:Transport:Maintenance',0,'seed',0,'','2026-12-21T18:10:21.781153+00:00','2026-12-21T18:10:21.781153+00:00');
INSERT INTO "money_categories" VALUES(53,'PersonalCare','','expense','Expenses:PersonalCare',0,'seed',0,'','2026-12-21T18:10:21.781319+00:00','2026-12-21T18:10:21.781319+00:00');
INSERT INTO "money_categories" VALUES(54,'Fitness','Health','expense','Expenses:Health:Fitness',0,'seed',0,'','2026-12-21T18:10:21.781370+00:00','2026-12-21T18:10:21.781370+00:00');
INSERT INTO "money_categories" VALUES(55,'Pets','','expense','Expenses:Pets',0,'seed',0,'','2026-12-21T18:10:21.781470+00:00','2026-12-21T18:10:21.781470+00:00');
INSERT INTO "money_categories" VALUES(56,'Dentist','Health','expense','Expenses:Health:Dentist',0,'seed',0,'','2026-12-21T18:10:21.781651+00:00','2026-12-21T18:10:21.781651+00:00');
INSERT INTO "money_categories" VALUES(57,'Kids','','expense','Expenses:Kids',0,'seed',0,'','2026-12-21T18:10:21.781986+00:00','2026-12-21T18:10:21.781986+00:00');
INSERT INTO "money_categories" VALUES(58,'Taxes','','expense','Expenses:Taxes',0,'seed',0,'','2026-12-21T18:10:21.782074+00:00','2026-12-21T18:10:21.782074+00:00');
CREATE TABLE money_import_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    filename      TEXT NOT NULL DEFAULT '',
    sha256        TEXT NOT NULL,
    state         TEXT NOT NULL,               -- staged | committed | undoing | undone
    model_state   TEXT NOT NULL DEFAULT '',    -- '' | pending | running | done | failed
    counts_json   TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    committed_at  TEXT,
    kind          TEXT NOT NULL DEFAULT 'file'  -- file | sync | backfill
);
CREATE TABLE money_import_conversions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    filename       TEXT NOT NULL DEFAULT '',
    sha256         TEXT NOT NULL,             -- of the uploaded file
    kind           TEXT NOT NULL,             -- ofx | pdf | delimited | xlsx
    state          TEXT NOT NULL,             -- pending | running | done | failed | staged
    method         TEXT NOT NULL DEFAULT '',  -- layout | model_layout | ofx | pdf
    source_blob    BLOB,                      -- the upload, until a run ends
    layout_id      INTEGER,                   -- the saved layout used, if any
    layout_json    TEXT,                      -- the layout applied (model_layout and layout)
    signature      TEXT NOT NULL DEFAULT '',  -- the header signature a layout is saved under
    label          TEXT NOT NULL DEFAULT '',
    csv_text       TEXT,                      -- the converted rows, standard CSV
    checks_json    TEXT NOT NULL DEFAULT '{}',
    error          TEXT NOT NULL DEFAULT '',
    batch_id       INTEGER REFERENCES money_import_batches(id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE TABLE money_import_layouts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signature      TEXT NOT NULL UNIQUE,
    label          TEXT NOT NULL DEFAULT '',
    layout_json    TEXT NOT NULL,
    -- An import account's `source_account` string, not a ledger account.
    account        TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    last_used_at   TEXT,
    use_count      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE money_import_staged_rows (
    batch_id  INTEGER NOT NULL REFERENCES money_import_batches(id) ON DELETE CASCADE,
    n         INTEGER NOT NULL,
    raw_json  TEXT NOT NULL,
    PRIMARY KEY (batch_id, n)
);
CREATE TABLE money_tags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,   -- lowercased
    color       TEXT NOT NULL DEFAULT 'neutral',
    description TEXT NOT NULL DEFAULT '',
    archived    INTEGER NOT NULL DEFAULT 0,
    origin      TEXT NOT NULL DEFAULT 'user',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
INSERT INTO "money_tags" VALUES(1,'business','neutral','',0,'seed','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
CREATE TABLE money_transactions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id           INTEGER NOT NULL REFERENCES money_import_batches(id),
    source             TEXT NOT NULL,
    source_account     TEXT NOT NULL,
    txn_date           TEXT NOT NULL,
    amount             TEXT NOT NULL,          -- decimal string, two places
    description        TEXT NOT NULL,
    src_category       TEXT NOT NULL DEFAULT '',
    src_subcategory    TEXT NOT NULL DEFAULT '',
    src_type           TEXT NOT NULL DEFAULT '',
    raw_json           TEXT NOT NULL DEFAULT '{}',
    fingerprint        TEXT NOT NULL,
    occurrence         INTEGER NOT NULL,
    payee              TEXT,
    category_id        INTEGER,
    notes              TEXT,
    tags_json          TEXT NOT NULL DEFAULT '[]',
    -- The tags a rule supplied; a routing tag outside it is held for review.
    rule_tags_json     TEXT NOT NULL DEFAULT '[]',
    skip               INTEGER NOT NULL DEFAULT 0,
    skip_ledgers_json  TEXT NOT NULL DEFAULT '[]',
    book_json          TEXT NOT NULL DEFAULT '{}',
    class_method       TEXT NOT NULL DEFAULT 'none',
    rule_ids_json      TEXT NOT NULL DEFAULT '[]',
    -- The slots a firm (non-hint) rule filled, which the model leaves alone.
    -- NULL on a row stored before there were hints: `intake.firm_slots_of`.
    firm_slots_json    TEXT,
    model_state        TEXT NOT NULL DEFAULT '',
    model_json         TEXT NOT NULL DEFAULT '{}',
    review_flags_json  TEXT NOT NULL DEFAULT '[]',
    confirmed_at       TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    -- The source's own id (Monarch's transaction id); '' for a file row.
    source_id          TEXT NOT NULL DEFAULT '',
    -- What a rule can match that the columns above do not keep.
    src_payee          TEXT NOT NULL DEFAULT '',
    src_notes          TEXT NOT NULL DEFAULT '',
    src_tags_json      TEXT NOT NULL DEFAULT '[]',
    -- Ledgers the user released this row into past their `books_from`.
    book_into_json     TEXT NOT NULL DEFAULT '[]',
    -- What a review flag says beyond its name, keyed by flag (`intake.py`).
    review_detail_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (fingerprint, occurrence)
);
CREATE TABLE portfolio_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_name TEXT NOT NULL UNIQUE,
    account_number TEXT NOT NULL DEFAULT '',
    account_group TEXT NOT NULL DEFAULT '',
    account_type TEXT NOT NULL DEFAULT '',
    excluded INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE portfolio_classifications (
    symbol_norm TEXT PRIMARY KEY,
    asset_class TEXT NOT NULL,
    sub_class TEXT NOT NULL DEFAULT '',
    geography TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
INSERT INTO "portfolio_classifications" VALUES('VTI','Stocks','Total Market','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VOO','Stocks','Large Cap','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VUG','Stocks','Large Cap Growth','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VXUS','Stocks','Total Market','International','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VEA','Stocks','Developed Markets','International','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VWO','Stocks','Emerging Markets','International','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VGK','Stocks','Developed Markets','Europe','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('EWZ','Stocks','Emerging Markets','Brazil','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('EWG','Stocks','Developed Markets','Germany','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('SGOV','Fixed Income','Short-Term','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('VGIT','Fixed Income','Intermediate','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('TIP','Fixed Income','TIPS','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('TMF','Fixed Income','Long-Term Levered','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('PDBC','Commodities','Broad Basket','Global','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('IAU','Commodities','Gold','Global','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('SGOL','Commodities','Gold','Global','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('PPLT','Commodities','Platinum','Global','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('SPAXX','Cash & Equivalents','Money Market','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('CORE','Cash & Equivalents','Cash','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('FZDXX','Cash & Equivalents','Money Market','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('USD','Cash & Equivalents','Cash','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('TQQQ','Stocks','Tech Levered','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('UPRO','Stocks','Large Cap Levered','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('NVDA','Stocks','Technology','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('AAPL','Stocks','Technology','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('TSLA','Stocks','Consumer Cyclical','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('RIVN','Stocks','Consumer Cyclical','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('CLBR','Alternative','SPAC','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('CCIR','Alternative','SPAC','US','seed','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "portfolio_classifications" VALUES('FBTC','Alternative','Cryptocurrency','US','seed','2026-12-21T18:10:21.794754+00:00');
CREATE TABLE portfolio_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES portfolio_snapshots(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES portfolio_accounts(id),
    row_type TEXT NOT NULL DEFAULT 'position',
    symbol TEXT NOT NULL DEFAULT '',
    symbol_norm TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    quantity REAL, price REAL, value REAL,
    cost_basis REAL, avg_cost_basis REAL,
    day_gain REAL, day_gain_pct REAL,
    total_gain REAL, total_gain_pct REAL,
    pct_of_account REAL,
    security_type TEXT NOT NULL DEFAULT ''
);
CREATE TABLE portfolio_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exported_at TEXT NOT NULL,
    exported_at_estimated INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL,
    source TEXT NOT NULL,
    source_file TEXT,
    content_hash TEXT NOT NULL UNIQUE,
    position_count INTEGER NOT NULL,
    total_value REAL NOT NULL
);
CREATE TABLE schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
INSERT INTO "schema_meta" VALUES('schema_version','1');
INSERT INTO "schema_meta" VALUES('transaction_rules_migrated_at','2026-12-21T18:10:21.777073+00:00');
INSERT INTO "schema_meta" VALUES('transaction_rules_v2_migrated_at','2026-12-21T18:10:21.777360+00:00');
INSERT INTO "schema_meta" VALUES('transaction_rules_v2_seeded_at','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "schema_meta" VALUES('fidelity_category_rules_v2_seeded_at','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "schema_meta" VALUES('transaction_rules_v2_hints_marked','[]');
INSERT INTO "schema_meta" VALUES('transaction_rules_v2_hints_marked_at','2026-12-21T18:10:21.782180+00:00');
INSERT INTO "schema_meta" VALUES('portfolio_classifications_seeded_at','2026-12-21T18:10:21.794754+00:00');
INSERT INTO "schema_meta" VALUES('portfolio_cash_rows_rechecked_at','2026-12-21T18:10:21.795034+00:00');
CREATE TABLE tax_account_patterns (
    kind    TEXT NOT NULL,
    pattern TEXT NOT NULL,
    PRIMARY KEY(kind, pattern)
);
CREATE TABLE tax_schedules (
    tax_year           INTEGER NOT NULL,
    jurisdiction       TEXT NOT NULL,   -- 'federal' or a two-letter state code
    filing_status      TEXT NOT NULL,   -- 'single' | 'mfj' | 'mfs' | 'hoh'
    brackets_json      TEXT,
    standard_deduction REAL,
    PRIMARY KEY (tax_year, jurisdiction, filing_status)
);
CREATE TABLE tax_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE tax_year_rates (
    tax_year                       INTEGER PRIMARY KEY,
    ss_wage_base                   REAL,
    ss_rate                        REAL,
    medicare_rate                  REAL,
    se_taxable_fraction            REAL,
    federal_standard_deduction     REAL,
    ca_standard_deduction          REAL,
    federal_brackets_json          TEXT,
    ca_brackets_json               TEXT
);
CREATE TABLE transaction_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    field       TEXT NOT NULL,
    match_kind  TEXT NOT NULL DEFAULT 'iexact',
    match_value TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    priority    INTEGER NOT NULL DEFAULT 100,
    enabled     INTEGER NOT NULL DEFAULT 1,
    origin      TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE transaction_rules_v2 (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',
    priority        INTEGER NOT NULL DEFAULT 100,
    enabled         INTEGER NOT NULL DEFAULT 1,
    origin          TEXT NOT NULL DEFAULT 'user',
    note            TEXT NOT NULL DEFAULT '',
    -- 1: what this rule sets is a suggestion the model may overrule (#1289).
    hint            INTEGER NOT NULL DEFAULT 0,
    conditions_json TEXT NOT NULL,
    conditions_key  TEXT NOT NULL,
    actions_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
INSERT INTO "transaction_rules_v2" VALUES(1,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Income"}]','[{"field":"category","op":"iexact","value":"Income"}]','[{"type": "category", "category_id": 1}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(2,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Paycheck"}]','[{"field":"category","op":"iexact","value":"Paycheck"}]','[{"type": "category", "category_id": 1}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(3,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Interest"}]','[{"field":"category","op":"iexact","value":"Interest"}]','[{"type": "category", "category_id": 2}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(4,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Dividends"}]','[{"field":"category","op":"iexact","value":"Dividends"}]','[{"type": "category", "category_id": 3}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(5,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Investment Income"}]','[{"field":"category","op":"iexact","value":"Investment Income"}]','[{"type": "category", "category_id": 4}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(6,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Refund"}]','[{"field":"category","op":"iexact","value":"Refund"}]','[{"type": "category", "category_id": 5}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(7,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Groceries"}]','[{"field":"category","op":"iexact","value":"Groceries"}]','[{"type": "category", "category_id": 6}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(8,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Restaurants"}]','[{"field":"category","op":"iexact","value":"Restaurants"}]','[{"type": "category", "category_id": 7}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(9,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Food & Drink"}]','[{"field":"category","op":"iexact","value":"Food & Drink"}]','[{"type": "category", "category_id": 8}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(10,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Coffee Shops"}]','[{"field":"category","op":"iexact","value":"Coffee Shops"}]','[{"type": "category", "category_id": 9}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(11,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Gas"}]','[{"field":"category","op":"iexact","value":"Gas"}]','[{"type": "category", "category_id": 10}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(12,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Parking"}]','[{"field":"category","op":"iexact","value":"Parking"}]','[{"type": "category", "category_id": 11}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(13,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto Insurance"}]','[{"field":"category","op":"iexact","value":"Auto Insurance"}]','[{"type": "category", "category_id": 12}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(14,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto Payment"}]','[{"field":"category","op":"iexact","value":"Auto Payment"}]','[{"type": "category", "category_id": 13}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(15,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Public Transit"}]','[{"field":"category","op":"iexact","value":"Public Transit"}]','[{"type": "category", "category_id": 14}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(16,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Rideshare"}]','[{"field":"category","op":"iexact","value":"Rideshare"}]','[{"type": "category", "category_id": 15}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(17,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Transportation"}]','[{"field":"category","op":"iexact","value":"Transportation"}]','[{"type": "category", "category_id": 16}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(18,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Rent"}]','[{"field":"category","op":"iexact","value":"Rent"}]','[{"type": "category", "category_id": 17}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(19,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Mortgage"}]','[{"field":"category","op":"iexact","value":"Mortgage"}]','[{"type": "category", "category_id": 18}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(20,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Utilities"}]','[{"field":"category","op":"iexact","value":"Utilities"}]','[{"type": "category", "category_id": 19}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(21,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Internet"}]','[{"field":"category","op":"iexact","value":"Internet"}]','[{"type": "category", "category_id": 20}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(22,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Phone"}]','[{"field":"category","op":"iexact","value":"Phone"}]','[{"type": "category", "category_id": 21}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(23,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Home Improvement"}]','[{"field":"category","op":"iexact","value":"Home Improvement"}]','[{"type": "category", "category_id": 22}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(24,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Home Insurance"}]','[{"field":"category","op":"iexact","value":"Home Insurance"}]','[{"type": "category", "category_id": 23}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(25,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Shopping"}]','[{"field":"category","op":"iexact","value":"Shopping"}]','[{"type": "category", "category_id": 24}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(26,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Clothing"}]','[{"field":"category","op":"iexact","value":"Clothing"}]','[{"type": "category", "category_id": 25}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(27,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Electronics"}]','[{"field":"category","op":"iexact","value":"Electronics"}]','[{"type": "category", "category_id": 26}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(28,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Amazon"}]','[{"field":"category","op":"iexact","value":"Amazon"}]','[{"type": "category", "category_id": 27}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(29,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Entertainment"}]','[{"field":"category","op":"iexact","value":"Entertainment"}]','[{"type": "category", "category_id": 28}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(30,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Streaming"}]','[{"field":"category","op":"iexact","value":"Streaming"}]','[{"type": "category", "category_id": 29}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(31,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Movies"}]','[{"field":"category","op":"iexact","value":"Movies"}]','[{"type": "category", "category_id": 30}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(32,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Games"}]','[{"field":"category","op":"iexact","value":"Games"}]','[{"type": "category", "category_id": 31}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(33,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Health"}]','[{"field":"category","op":"iexact","value":"Health"}]','[{"type": "category", "category_id": 32}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(34,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Doctor"}]','[{"field":"category","op":"iexact","value":"Doctor"}]','[{"type": "category", "category_id": 33}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(35,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Pharmacy"}]','[{"field":"category","op":"iexact","value":"Pharmacy"}]','[{"type": "category", "category_id": 34}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(36,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Health Insurance"}]','[{"field":"category","op":"iexact","value":"Health Insurance"}]','[{"type": "category", "category_id": 35}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(37,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Travel"}]','[{"field":"category","op":"iexact","value":"Travel"}]','[{"type": "category", "category_id": 36}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(38,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Hotels"}]','[{"field":"category","op":"iexact","value":"Hotels"}]','[{"type": "category", "category_id": 37}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(39,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Flights"}]','[{"field":"category","op":"iexact","value":"Flights"}]','[{"type": "category", "category_id": 38}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(40,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Education"}]','[{"field":"category","op":"iexact","value":"Education"}]','[{"type": "category", "category_id": 39}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(41,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Books"}]','[{"field":"category","op":"iexact","value":"Books"}]','[{"type": "category", "category_id": 40}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(42,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Subscriptions"}]','[{"field":"category","op":"iexact","value":"Subscriptions"}]','[{"type": "category", "category_id": 41}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(43,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Gifts"}]','[{"field":"category","op":"iexact","value":"Gifts"}]','[{"type": "category", "category_id": 42}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(44,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Charity"}]','[{"field":"category","op":"iexact","value":"Charity"}]','[{"type": "category", "category_id": 43}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(45,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Fees"}]','[{"field":"category","op":"iexact","value":"Fees"}]','[{"type": "category", "category_id": 44}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(46,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Bank Fee"}]','[{"field":"category","op":"iexact","value":"Bank Fee"}]','[{"type": "category", "category_id": 45}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(47,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "ATM Fee"}]','[{"field":"category","op":"iexact","value":"ATM Fee"}]','[{"type": "category", "category_id": 46}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(48,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Transfer"}]','[{"field":"category","op":"iexact","value":"Transfer"}]','[{"type": "category", "category_id": 47}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(49,'','',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Credit Card Payment"}]','[{"field":"category","op":"iexact","value":"Credit Card Payment"}]','[{"type": "category", "category_id": 48}]','2026-12-21T18:10:21.777423+00:00','2026-12-21T18:10:21.777423+00:00');
INSERT INTO "transaction_rules_v2" VALUES(50,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Food"}, {"field": "subcategory", "op": "iexact", "value": "Restaurants, convenience & coffee"}]','[{"field":"category","op":"iexact","value":"Food"},{"field":"subcategory","op":"iexact","value":"Restaurants, convenience & coffee"}]','[{"type": "category", "category_id": 7}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(51,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Food"}, {"field": "subcategory", "op": "iexact", "value": "Groceries"}]','[{"field":"category","op":"iexact","value":"Food"},{"field":"subcategory","op":"iexact","value":"Groceries"}]','[{"type": "category", "category_id": 6}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(52,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Food"}, {"field": "subcategory", "op": "iexact", "value": "Alcoholic beverages"}]','[{"field":"category","op":"iexact","value":"Food"},{"field":"subcategory","op":"iexact","value":"Alcoholic beverages"}]','[{"type": "category", "category_id": 8}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(53,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Cash & ATM"}, {"field": "subcategory", "op": "iexact", "value": "Online payment service"}]','[{"field":"category","op":"iexact","value":"Cash & ATM"},{"field":"subcategory","op":"iexact","value":"Online payment service"}]','[{"type": "category", "category_id": 49}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(54,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Cash & ATM"}, {"field": "subcategory", "op": "iexact", "value": "Checks & ATM"}]','[{"field":"category","op":"iexact","value":"Cash & ATM"},{"field":"subcategory","op":"iexact","value":"Checks & ATM"}]','[{"type": "category", "category_id": 49}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(55,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Shopping"}, {"field": "subcategory", "op": "iexact", "value": "Shopping"}]','[{"field":"category","op":"iexact","value":"Shopping"},{"field":"subcategory","op":"iexact","value":"Shopping"}]','[{"type": "category", "category_id": 24}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(56,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Shopping"}, {"field": "subcategory", "op": "iexact", "value": "General merchandise"}]','[{"field":"category","op":"iexact","value":"Shopping"},{"field":"subcategory","op":"iexact","value":"General merchandise"}]','[{"type": "category", "category_id": 24}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(57,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Shopping"}, {"field": "subcategory", "op": "iexact", "value": "Clothing & accessories"}]','[{"field":"category","op":"iexact","value":"Shopping"},{"field":"subcategory","op":"iexact","value":"Clothing & accessories"}]','[{"type": "category", "category_id": 25}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(58,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Shopping"}, {"field": "subcategory", "op": "iexact", "value": "Electronics & software"}]','[{"field":"category","op":"iexact","value":"Shopping"},{"field":"subcategory","op":"iexact","value":"Electronics & software"}]','[{"type": "category", "category_id": 26}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(59,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Business & services"}, {"field": "subcategory", "op": "iexact", "value": "Professional (legal, accounting & services)"}]','[{"field":"category","op":"iexact","value":"Business & services"},{"field":"subcategory","op":"iexact","value":"Professional (legal, accounting & services)"}]','[{"type": "category", "category_id": 50}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(60,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Business & services"}, {"field": "subcategory", "op": "iexact", "value": "Shipping & handling"}]','[{"field":"category","op":"iexact","value":"Business & services"},{"field":"subcategory","op":"iexact","value":"Shipping & handling"}]','[{"type": "category", "category_id": 51}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(61,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Entertainment"}, {"field": "subcategory", "op": "iexact", "value": "Streaming & subscriptions"}]','[{"field":"category","op":"iexact","value":"Entertainment"},{"field":"subcategory","op":"iexact","value":"Streaming & subscriptions"}]','[{"type": "category", "category_id": 29}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(62,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Entertainment"}, {"field": "subcategory", "op": "iexact", "value": "Movies, music, books & games"}]','[{"field":"category","op":"iexact","value":"Entertainment"},{"field":"subcategory","op":"iexact","value":"Movies, music, books & games"}]','[{"type": "category", "category_id": 28}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(63,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Entertainment"}, {"field": "subcategory", "op": "iexact", "value": "Concerts, sports, events & attractions"}]','[{"field":"category","op":"iexact","value":"Entertainment"},{"field":"subcategory","op":"iexact","value":"Concerts, sports, events & attractions"}]','[{"type": "category", "category_id": 28}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(64,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Entertainment"}, {"field": "subcategory", "op": "iexact", "value": "Photo development"}]','[{"field":"category","op":"iexact","value":"Entertainment"},{"field":"subcategory","op":"iexact","value":"Photo development"}]','[{"type": "category", "category_id": 24}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(65,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Auto & Transport"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Auto & Transport"}]','[{"type": "category", "category_id": 16}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(66,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Gas, fuel, & charging"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Gas, fuel, & charging"}]','[{"type": "category", "category_id": 10}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(67,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Parts & auto services"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Parts & auto services"}]','[{"type": "category", "category_id": 52}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(68,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Public transit"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Public transit"}]','[{"type": "category", "category_id": 14}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(69,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Parking, garages & tolls"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Parking, garages & tolls"}]','[{"type": "category", "category_id": 11}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(70,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Taxi & rideshare"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Taxi & rideshare"}]','[{"type": "category", "category_id": 15}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(71,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Auto & transport"}, {"field": "subcategory", "op": "iexact", "value": "Rentals"}]','[{"field":"category","op":"iexact","value":"Auto & transport"},{"field":"subcategory","op":"iexact","value":"Rentals"}]','[{"type": "category", "category_id": 36}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(72,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Personal care"}, {"field": "subcategory", "op": "iexact", "value": "Dry cleaning & laundry"}]','[{"field":"category","op":"iexact","value":"Personal care"},{"field":"subcategory","op":"iexact","value":"Dry cleaning & laundry"}]','[{"type": "category", "category_id": 53}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(73,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Personal care"}, {"field": "subcategory", "op": "iexact", "value": "Gym & sports equipment"}]','[{"field":"category","op":"iexact","value":"Personal care"},{"field":"subcategory","op":"iexact","value":"Gym & sports equipment"}]','[{"type": "category", "category_id": 54}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(74,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Personal care"}, {"field": "subcategory", "op": "iexact", "value": "Products & supplements"}]','[{"field":"category","op":"iexact","value":"Personal care"},{"field":"subcategory","op":"iexact","value":"Products & supplements"}]','[{"type": "category", "category_id": 53}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(75,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Personal care"}, {"field": "subcategory", "op": "iexact", "value": "Services (hair, nails, beauty)"}]','[{"field":"category","op":"iexact","value":"Personal care"},{"field":"subcategory","op":"iexact","value":"Services (hair, nails, beauty)"}]','[{"type": "category", "category_id": 53}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(76,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Pets"}, {"field": "subcategory", "op": "iexact", "value": "Food & supplies"}]','[{"field":"category","op":"iexact","value":"Pets"},{"field":"subcategory","op":"iexact","value":"Food & supplies"}]','[{"type": "category", "category_id": 55}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(77,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Pets"}, {"field": "subcategory", "op": "iexact", "value": "Pets"}]','[{"field":"category","op":"iexact","value":"Pets"},{"field":"subcategory","op":"iexact","value":"Pets"}]','[{"type": "category", "category_id": 55}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(78,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Pets"}, {"field": "subcategory", "op": "iexact", "value": "Veterinary"}]','[{"field":"category","op":"iexact","value":"Pets"},{"field":"subcategory","op":"iexact","value":"Veterinary"}]','[{"type": "category", "category_id": 55}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(79,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Medical"}, {"field": "subcategory", "op": "iexact", "value": "Doctors & hospitals"}]','[{"field":"category","op":"iexact","value":"Medical"},{"field":"subcategory","op":"iexact","value":"Doctors & hospitals"}]','[{"type": "category", "category_id": 33}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(80,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Medical"}, {"field": "subcategory", "op": "iexact", "value": "Wellness & therapy"}]','[{"field":"category","op":"iexact","value":"Medical"},{"field":"subcategory","op":"iexact","value":"Wellness & therapy"}]','[{"type": "category", "category_id": 32}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(81,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Medical"}, {"field": "subcategory", "op": "iexact", "value": "Pharmacy"}]','[{"field":"category","op":"iexact","value":"Medical"},{"field":"subcategory","op":"iexact","value":"Pharmacy"}]','[{"type": "category", "category_id": 34}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(82,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Medical"}, {"field": "subcategory", "op": "iexact", "value": "Dental"}]','[{"field":"category","op":"iexact","value":"Medical"},{"field":"subcategory","op":"iexact","value":"Dental"}]','[{"type": "category", "category_id": 56}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(83,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Medical"}, {"field": "subcategory", "op": "iexact", "value": "Vision"}]','[{"field":"category","op":"iexact","value":"Medical"},{"field":"subcategory","op":"iexact","value":"Vision"}]','[{"type": "category", "category_id": 32}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(84,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Insurance premium"}, {"field": "subcategory", "op": "iexact", "value": "Vehicle insurance premiums"}]','[{"field":"category","op":"iexact","value":"Insurance premium"},{"field":"subcategory","op":"iexact","value":"Vehicle insurance premiums"}]','[{"type": "category", "category_id": 12}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(85,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Travel & vacation"}, {"field": "subcategory", "op": "iexact", "value": "Flights, trains, & buses"}]','[{"field":"category","op":"iexact","value":"Travel & vacation"},{"field":"subcategory","op":"iexact","value":"Flights, trains, & buses"}]','[{"type": "category", "category_id": 38}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(86,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Travel & vacation"}, {"field": "subcategory", "op": "iexact", "value": "Lodging"}]','[{"field":"category","op":"iexact","value":"Travel & vacation"},{"field":"subcategory","op":"iexact","value":"Lodging"}]','[{"type": "category", "category_id": 37}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(87,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Travel & vacation"}, {"field": "subcategory", "op": "iexact", "value": "Travel agencies"}]','[{"field":"category","op":"iexact","value":"Travel & vacation"},{"field":"subcategory","op":"iexact","value":"Travel agencies"}]','[{"type": "category", "category_id": 36}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(88,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Travel & vacation"}, {"field": "subcategory", "op": "iexact", "value": "Travel & Vacation"}]','[{"field":"category","op":"iexact","value":"Travel & vacation"},{"field":"subcategory","op":"iexact","value":"Travel & Vacation"}]','[{"type": "category", "category_id": 36}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(89,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Bills & utilities"}, {"field": "subcategory", "op": "iexact", "value": "Phone, internet, cable & security"}]','[{"field":"category","op":"iexact","value":"Bills & utilities"},{"field":"subcategory","op":"iexact","value":"Phone, internet, cable & security"}]','[{"type": "category", "category_id": 20}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(90,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Bills & utilities"}, {"field": "subcategory", "op": "iexact", "value": "Heating, electric & gas"}]','[{"field":"category","op":"iexact","value":"Bills & utilities"},{"field":"subcategory","op":"iexact","value":"Heating, electric & gas"}]','[{"type": "category", "category_id": 19}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(91,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Bills & utilities"}, {"field": "subcategory", "op": "iexact", "value": "Water, sewer & sanitation"}]','[{"field":"category","op":"iexact","value":"Bills & utilities"},{"field":"subcategory","op":"iexact","value":"Water, sewer & sanitation"}]','[{"type": "category", "category_id": 19}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(92,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Home"}, {"field": "subcategory", "op": "iexact", "value": "Home improvement & maintenance"}]','[{"field":"category","op":"iexact","value":"Home"},{"field":"subcategory","op":"iexact","value":"Home improvement & maintenance"}]','[{"type": "category", "category_id": 22}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(93,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Home"}, {"field": "subcategory", "op": "iexact", "value": "Mortgage & Rent"}]','[{"field":"category","op":"iexact","value":"Home"},{"field":"subcategory","op":"iexact","value":"Mortgage & Rent"}]','[{"type": "category", "category_id": 17}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(94,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Family care"}, {"field": "subcategory", "op": "iexact", "value": "Children’s clothing, supplies & toys"}]','[{"field":"category","op":"iexact","value":"Family care"},{"field":"subcategory","op":"iexact","value":"Children’s clothing, supplies & toys"}]','[{"type": "category", "category_id": 57}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(95,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Charity & gifts"}, {"field": "subcategory", "op": "iexact", "value": "Charity"}]','[{"field":"category","op":"iexact","value":"Charity & gifts"},{"field":"subcategory","op":"iexact","value":"Charity"}]','[{"type": "category", "category_id": 43}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
INSERT INTO "transaction_rules_v2" VALUES(96,'','fidelity-fullview-csv',900,1,'seed','',0,'[{"field": "category", "op": "iexact", "value": "Taxes"}, {"field": "subcategory", "op": "iexact", "value": "Federal, Social Security & Medicare tax"}]','[{"field":"category","op":"iexact","value":"Taxes"},{"field":"subcategory","op":"iexact","value":"Federal, Social Security & Medicare tax"}]','[{"type": "category", "category_id": 58}]','2026-12-21T18:10:21.779629+00:00','2026-12-21T18:10:21.779629+00:00');
CREATE TABLE work_entries (
    uid TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    client TEXT NOT NULL,
    service TEXT NOT NULL,
    qty REAL,
    amount REAL,
    discount REAL NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT '',
    entity TEXT NOT NULL DEFAULT '',
    separate INTEGER NOT NULL DEFAULT 0,
    extra TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_transaction_rules_order
    ON transaction_rules(ledger, source, priority, id);
CREATE UNIQUE INDEX idx_transaction_rules_dedup
    ON transaction_rules(ledger, source, field, match_kind, match_value, action);
CREATE UNIQUE INDEX idx_money_categories_name
    ON money_categories(lower(group_name), lower(name));
CREATE INDEX idx_transaction_rules_v2_order
    ON transaction_rules_v2(source, priority, id);
CREATE INDEX idx_transaction_rules_v2_dedup
    ON transaction_rules_v2(source, conditions_key);
CREATE UNIQUE INDEX idx_ledger_routes_tax_ledger ON ledger_routes(tax_ledger) WHERE tax_ledger = 1;
CREATE INDEX idx_monarch_synced_active ON monarch_synced_transactions(id)
    WHERE recategorized_at IS NULL;
CREATE INDEX idx_invoice_payment_matches_open
    ON invoice_payment_matches(status) WHERE status = 'review';
CREATE INDEX idx_work_entries_date ON work_entries(date);
CREATE UNIQUE INDEX idx_invoice_lines_one_active
    ON invoice_lines(entry_uid) WHERE active = 1;
CREATE INDEX idx_money_transactions_account_date
    ON money_transactions(source_account, txn_date);
CREATE INDEX idx_money_transactions_model
    ON money_transactions(model_state) WHERE model_state IN ('pending', 'failed');
CREATE INDEX idx_money_bookings_entry ON money_bookings(entry_id);
CREATE INDEX money_import_conversions_state ON money_import_conversions(state);
CREATE INDEX money_import_conversions_sha ON money_import_conversions(sha256);
CREATE UNIQUE INDEX idx_money_transactions_source_id ON money_transactions(source, source_id) WHERE source_id != '';
CREATE INDEX idx_portfolio_positions_snapshot ON portfolio_positions(snapshot_id);
CREATE INDEX idx_portfolio_positions_symbol ON portfolio_positions(symbol_norm);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('monarch_profiles',0);
INSERT INTO "sqlite_sequence" VALUES('money_categories',58);
INSERT INTO "sqlite_sequence" VALUES('transaction_rules_v2',96);
INSERT INTO "sqlite_sequence" VALUES('money_tags',1);
COMMIT;
