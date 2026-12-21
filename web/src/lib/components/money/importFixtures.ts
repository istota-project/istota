import type { ImportPreview, PreviewRow } from '$lib/money/api';

/** Synthetic preview rows for the import component tests: invented merchants only. */
export function previewRow(over: Partial<PreviewRow> & { n: number }): PreviewRow {
  return {
    date: '2026-12-03',
    description: 'EXAMPLE MERCHANT',
    amount: '-12.50',
    currency: 'USD',
    source_account: 'Daily Card (Example Bank)',
    src_category: 'Food & Dining',
    src_subcategory: 'Groceries',
    src_type: 'expense',
    state: 'new',
    duplicate_of: null,
    classification: {
      class_method: 'seed',
      payee: null,
      category_id: 3,
      category_label: 'Food › Groceries',
      tags: [],
      notes: null,
      skip: false,
      skip_ledgers: [],
      splits: [],
      rule_ids: [],
    },
    ledgers: [{ ledger: 'main', held: false }],
    ...over,
  };
}

export const PREVIEW_ROWS: PreviewRow[] = [
  previewRow({
    n: 1,
    description: 'CODEHOST INC',
    amount: '-21.00',
    classification: {
      class_method: 'rule',
      payee: 'Codehost',
      category_id: 9,
      category_label: 'Business › Software',
      tags: ['business'],
      notes: null,
      skip: false,
      skip_ledgers: [],
      splits: [],
      rule_ids: [4],
    },
    ledgers: [
      { ledger: 'main', held: false },
      { ledger: 'studio', held: false },
    ],
  }),
  previewRow({ n: 2, description: 'CORNER GROCER 114' }),
  previewRow({
    n: 3,
    description: 'MYSTERY VENDOR',
    src_category: 'Uncategorized',
    src_subcategory: '',
    classification: {
      class_method: 'none',
      payee: null,
      category_id: null,
      category_label: null,
      tags: [],
      notes: null,
      skip: false,
      skip_ledgers: [],
      splits: [],
      rule_ids: [],
    },
  }),
  previewRow({
    n: 4,
    description: 'CORNER GROCER 114',
    state: 'possible_duplicate',
    duplicate_of: { kind: 'monarch', id: 88 },
    ledgers: [],
  }),
  previewRow({
    n: 5,
    description: 'PRINT SHOP',
    ledgers: [
      { ledger: 'main', held: false },
      { ledger: 'studio', held: true },
    ],
  }),
];

export function preview(over: Partial<ImportPreview> = {}): ImportPreview {
  return {
    batch_id: 7,
    source: 'fidelity-fullview-csv',
    filename: 'Transactions_example.csv',
    title: 'Spending Transactions',
    sha256: 'abc',
    created_at: '2026-12-12T10:00:00Z',
    previously_imported_at: null,
    counts: {
      unmapped: 3,
      not_imported: 2,
      before_start: 6,
      already_imported: 11,
      possible_duplicate: 1,
      new: 4,
      rows: 27,
      parse_errors: 1,
      renamed_by_fidelity: 2,
    },
    rows: PREVIEW_ROWS,
    unmapped_accounts: [
      {
        source_account: 'Travel Card (Example Bank)',
        rows: 3,
        first_date: '2026-11-14',
        last_date: '2026-12-09',
      },
    ],
    not_imported: [{ source_account: 'Old Savings (Example Bank)', label: 'Savings', rows: 2 }],
    parse_errors: [{ line: 19, column: 'Amount', message: 'not an amount' }],
    notices: ['2 descriptions were rewritten by your Fidelity rules.'],
    ...over,
  };
}
