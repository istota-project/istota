import type {
  BookingResult,
  Category,
  ImportedTransaction,
  RuleApplyResult,
  Tag,
} from '$lib/money/api';

/** Synthetic stored rows for the review component tests: invented merchants only. */
export function importedRow(over: Partial<ImportedTransaction> = {}): ImportedTransaction {
  return {
    id: 1,
    batch_id: 7,
    source: 'fidelity-fullview-csv',
    source_account: 'Daily Card (Example Bank)',
    source_account_name: '',
    account_label: 'Daily card',
    date: '2026-12-03',
    amount: '-12.50',
    currency: 'USD',
    description: 'EXAMPLE MERCHANT',
    src_payee: '',
    src_category: 'Food & Dining',
    src_subcategory: 'Groceries',
    src_type: 'expense',
    payee: null,
    category_id: null,
    category_label: null,
    tags: [],
    notes: null,
    skip: false,
    skip_ledgers: [],
    splits: [],
    book_into: [],
    class_method: 'seed',
    rule_ids: [],
    model_state: 'done',
    model: null,
    review_flags: [],
    review_detail: {},
    confirmed_at: null,
    created_at: '2026-12-03T10:00:00Z',
    updated_at: '2026-12-03T10:00:00Z',
    bookings: [
      {
        ledger: 'main',
        state: 'booked',
        reason: '',
        entry_id: 'entry-1',
        posting_account: 'Expenses:Food:Groceries',
        contra_account: 'Liabilities:Card:Daily',
        booked_at: '2026-12-03T10:00:00Z',
      },
    ],
    duplicate_of: null,
    ...over,
  };
}

export const NO_BOOKING: BookingResult = {
  appended: 0,
  replaced: 0,
  unchanged: 0,
  removed: 0,
  held: 0,
  adopted: 0,
  diverged: 0,
  waiting_duplicates: 0,
  archived: {},
  missing: {},
  failed: {},
  warnings: [],
};

export function reviewCategory(over: Partial<Category> = {}): Category {
  const c: Category = {
    id: 1,
    name: 'Groceries',
    group_name: 'Food',
    kind: 'expense',
    account: 'Expenses:Food:Groceries',
    archived: false,
    origin: 'seed',
    sort: 0,
    note: '',
    ledger_accounts: {},
    label: '',
    rule_count: 0,
    created_at: '',
    updated_at: '',
    ...over,
  };
  c.label = c.group_name ? `${c.group_name} › ${c.name}` : c.name;
  return c;
}

export const REVIEW_CATEGORIES: Category[] = [
  reviewCategory(),
  reviewCategory({
    id: 12,
    name: 'Software',
    group_name: 'Business',
    account: 'Expenses:Business:Software',
  }),
  reviewCategory({
    id: 22,
    name: 'Salary',
    group_name: 'Income',
    kind: 'income',
    account: 'Income:Salary',
  }),
];

export const REVIEW_TAGS: Tag[] = [
  {
    id: 1,
    name: 'business',
    color: 'info',
    description: 'Spending for the consulting business.',
    archived: false,
    origin: 'seed',
    rule_count: 1,
    created_at: '',
    updated_at: '',
  },
  {
    id: 2,
    name: 'travel',
    color: 'success',
    description: '',
    archived: false,
    origin: 'user',
    rule_count: 0,
    created_at: '',
    updated_at: '',
  },
];

/** A dry run of applying a rule that changes nothing; override what a test needs. */
export function ruleApplyResult(over: Partial<RuleApplyResult> = {}): RuleApplyResult {
  return {
    status: 'ok',
    rule_id: 31,
    dry_run: true,
    include_user: false,
    in_scope: 0,
    changed: 0,
    summary: {
      tag_added: 0,
      category_changed: 0,
      payee_changed: 0,
      notes_changed: 0,
      skipped: 0,
      split_changed: 0,
      split_unfit: 0,
      booking_moved: {},
      user_rows: 0,
      user_rows_left: 0,
    },
    changes: [],
    limit: 50,
    offset: 0,
    token: 'token-1',
    booking: null,
    ...over,
  };
}
