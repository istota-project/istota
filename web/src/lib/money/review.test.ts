import { describe, expect, it } from 'vitest';
import {
  REVIEW_GROUPS,
  bookingLedgers,
  categoryLink,
  classificationChips,
  divergedLine,
  groupReviewRows,
  heldLedgers,
  heldLine,
  heldReasonText,
  resetLine,
  ruleDraftFromRow,
  ruleProposal,
  sourceChangeLines,
  sourceChangeReasons,
  splitShareLine,
} from './review';
import { DEFAULT_PRIORITY } from './rules';
import { importedRow } from '$lib/components/money/reviewFixtures';
import type { ResetPreviewLedger, TransactionRule } from './api';

describe('splitShareLine', () => {
  const row = importedRow({ amount: '-80.00', splits: [{ percent: '50' }, { rest: true }] });
  const booking = (ledger: string, amount: string | null) => ({
    ...row.bookings[0],
    ledger,
    postings: amount
      ? [{ account: 'Expenses:Business:Phone', amount: amount.replace('-', '') }]
      : null,
    amount,
  });

  it('says how much of the whole a ledger that takes a share books', () => {
    expect(splitShareLine(row, booking('business', '-40.00'))).toBe('business: 40.00 of 80.00');
  });

  it('is nothing for a ledger that books the whole amount', () => {
    expect(splitShareLine(row, booking('main', '-80.00'))).toBeNull();
  });

  it('is nothing for a booking of a row booked whole', () => {
    expect(splitShareLine(row, booking('main', null))).toBeNull();
  });
});

describe('groupReviewRows', () => {
  it('puts each row in the first group its flags reach, in the page order', () => {
    const rows = [
      importedRow({ id: 1, review_flags: ['model'] }),
      importedRow({ id: 2, review_flags: ['model', 'held'] }),
      importedRow({ id: 3, review_flags: ['possible_duplicate'] }),
      importedRow({ id: 4, review_flags: ['diverged', 'uncategorized'] }),
      importedRow({ id: 5, review_flags: [] }),
    ];
    const groups = groupReviewRows(rows);
    expect(groups.map((g) => [g.key, g.rows.map((r) => r.id)])).toEqual([
      ['possible_duplicate', [3]],
      ['held', [2]],
      ['uncategorized', [4]],
      ['model', [1]],
    ]);
  });

  it('puts a row Monarch re-created under Replaced, not with the other duplicates', () => {
    const groups = groupReviewRows([
      importedRow({
        id: 1,
        review_flags: ['possible_duplicate', 'uncategorized'],
        review_detail: { possible_duplicate: { kind: 'replaced', id: 2 } },
      }),
      importedRow({ id: 2, review_flags: ['source_missing'] }),
      importedRow({ id: 3, review_flags: ['possible_duplicate'] }),
      importedRow({ id: 4, review_flags: ['unmapped_account', 'uncategorized'] }),
    ]);
    expect(groups.map((g) => [g.key, g.rows.map((r) => r.id)])).toEqual([
      ['possible_duplicate', [3]],
      ['replaced', [1]],
      ['unmapped_account', [4]],
      ['source_missing', [2]],
    ]);
  });

  it('keeps the groups in the order the page shows them', () => {
    expect(REVIEW_GROUPS.map((g) => g.title)).toEqual([
      'Possible duplicates',
      'Replaced by Monarch',
      'Unmapped account',
      'Split does not fit',
      'Changed in Monarch',
      'Missing from Monarch',
      'Held for a ledger',
      'Classifier unsure',
      'Uncategorized',
      'Classified by the classifier',
      'Edited in the ledger',
    ]);
  });
});

describe('ruleDraftFromRow', () => {
  it("prefills the model's keyword, the payee, the category and the tags", () => {
    const rule = ruleDraftFromRow(
      importedRow({
        description: 'CODEHOST INC 4471',
        payee: 'Codehost',
        category_id: 12,
        tags: ['business'],
        model: {
          category_id: 12,
          tags: ['business'],
          payee: 'Codehost',
          keyword: 'CODEHOST',
          confidence: 0.9,
          reason: 'A software subscription',
        },
      }),
    );
    expect(rule.source).toBe('fidelity-fullview-csv');
    expect(rule.conditions).toEqual([{ field: 'description', op: 'contains', value: 'CODEHOST' }]);
    expect(rule.actions).toEqual([
      { type: 'rename', payee: 'Codehost' },
      { type: 'category', category_id: 12 },
      { type: 'tags', add: ['business'] },
    ]);
  });

  it("carries the row's split as a split action", () => {
    const splits = [{ percent: '50', tags: ['business'] }, { rest: true as const }];
    const rule = ruleDraftFromRow(importedRow({ category_id: 12, splits }));
    expect(rule.actions).toEqual([
      { type: 'category', category_id: 12 },
      { type: 'split', parts: splits },
    ]);
  });

  it('falls back to the description, and leaves out what the row has not got', () => {
    const rule = ruleDraftFromRow(importedRow({ description: 'MYSTERY VENDOR', model: null }));
    expect(rule.conditions).toEqual([
      { field: 'description', op: 'contains', value: 'MYSTERY VENDOR' },
    ]);
    expect(rule.actions).toEqual([]);
  });

  it("matches on the source's payee when the description does not carry it", () => {
    const rule = ruleDraftFromRow(
      importedRow({
        source: 'monarch-api',
        description: 'POS PURCHASE 03/14 #4417',
        src_payee: 'Riverside Coffee',
        model: { ...MODEL, keyword: 'POS PURCHASE' },
      }),
    );
    expect(rule.conditions).toEqual([{ field: 'payee', op: 'iexact', value: 'Riverside Coffee' }]);
  });

  it('keeps the keyword when the source payee is only the description again', () => {
    const rule = ruleDraftFromRow(
      importedRow({
        description: 'Riverside Coffee',
        src_payee: 'Riverside Coffee',
        model: { ...MODEL, keyword: 'Riverside' },
      }),
    );
    expect(rule.conditions).toEqual([{ field: 'description', op: 'contains', value: 'Riverside' }]);
  });
});

const MODEL = {
  category_id: null,
  tags: [],
  payee: null,
  keyword: null,
  confidence: 0.9,
  reason: '',
};

function rule(over: Partial<TransactionRule>): TransactionRule {
  return {
    id: 1,
    name: '',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [{ field: 'description', op: 'contains', value: 'SOMETHING' }],
    actions: [{ type: 'category', category_id: 5 }],
    created_at: '',
    updated_at: '',
    ...over,
  };
}

describe('ruleProposal', () => {
  const row = importedRow({
    source: 'monarch-api',
    description: 'POS PURCHASE 03/14 #4417',
    src_payee: 'Riverside Coffee',
    category_id: 12,
    rule_ids: [30, 31],
  });

  it('proposes a new rule at the default priority when no rule set the category', () => {
    const proposal = ruleProposal(row, [
      rule({ id: 30, actions: [{ type: 'rename', payee: 'Riverside' }] }),
    ]);
    expect(proposal.mode).toBe('new');
    expect(proposal.rule.priority).toBe(DEFAULT_PRIORITY);
    expect(proposal.rule.actions).toContainEqual({ type: 'category', category_id: 12 });
  });

  it('puts a new rule ahead of the broader rule that set the category', () => {
    const proposal = ruleProposal(row, [
      rule({
        id: 31,
        priority: 50,
        conditions: [{ field: 'category', op: 'iexact', value: 'Shopping' }],
      }),
      rule({ id: 30, priority: 80, actions: [{ type: 'category', category_id: 9 }] }),
      rule({ id: 44, priority: 10 }),
    ]);
    expect(proposal.mode).toBe('new');
    expect(proposal.decidedBy?.id).toBe(31);
    expect(proposal.rule.priority).toBe(49);
  });

  it('edits the rule that set the category when it matches the same way', () => {
    const own = rule({
      id: 30,
      source: 'monarch-api',
      conditions: [{ field: 'payee', op: 'iexact', value: 'Riverside Coffee' }],
      actions: [
        { type: 'category', category_id: 9 },
        { type: 'notes', notes: 'kept' },
      ],
    });
    const proposal = ruleProposal(row, [own]);
    expect(proposal.mode).toBe('edit');
    expect(proposal.rule.id).toBe(30);
    expect(proposal.rule.actions).toEqual([
      { type: 'category', category_id: 12 },
      { type: 'notes', notes: 'kept' },
    ]);
  });

  it('leaves a broader rule at the lowest priority alone and says it still runs first', () => {
    const proposal = ruleProposal(row, [rule({ id: 30, priority: 0 })]);
    expect(proposal.mode).toBe('new');
    expect(proposal.rule.priority).toBe(0);
    expect(proposal.shadowed).toBe(true);
    expect(proposal.decidedBy?.id).toBe(30);
  });

  it("adds the row's tags to the rule it edits, and renames only where it already did", () => {
    const tagged = importedRow({ ...row, payee: 'Grocer', tags: ['trip'] });
    const own = rule({
      id: 30,
      source: 'monarch-api',
      conditions: [{ field: 'payee', op: 'iexact', value: 'Riverside Coffee' }],
      actions: [
        { type: 'category', category_id: 9 },
        { type: 'tags', add: ['food'] },
      ],
    });
    expect(ruleProposal(tagged, [own]).rule.actions).toEqual([
      { type: 'category', category_id: 12 },
      { type: 'tags', add: ['food', 'trip'] },
    ]);
  });
});

describe('row text', () => {
  it('names the classification as chips, skip included', () => {
    expect(
      classificationChips(
        importedRow({
          payee: 'Codehost',
          category_label: 'Business › Software',
          tags: ['business'],
        }),
      ),
    ).toEqual(['Codehost', 'Business › Software', '#business']);
    expect(classificationChips(importedRow({ skip: true }))).toEqual(['Not imported']);
    expect(classificationChips(importedRow({}))).toEqual(['No category']);
  });

  it('lists the ledgers in a booking state', () => {
    const row = importedRow({
      bookings: [
        {
          ledger: 'main',
          state: 'booked',
          reason: '',
          entry_id: 'a',
          posting_account: 'Expenses:Software',
          contra_account: 'Liabilities:Card',
          booked_at: '2026-12-03T10:00:00Z',
        },
        {
          ledger: 'studio',
          state: 'held',
          reason: 'model_tag',
          entry_id: null,
          posting_account: null,
          contra_account: null,
          booked_at: null,
        },
      ],
    });
    expect(bookingLedgers(row, 'held')).toEqual(['studio']);
    expect(bookingLedgers(row, 'booked')).toEqual(['main']);
  });
});

describe('changes from Monarch', () => {
  it('names each changed field with its old and new value, tags as a list', () => {
    const row = importedRow({
      review_flags: ['source_changed'],
      review_detail: {
        source_changed: {
          changes: {
            src_category: { old: 'Fast Food', new: 'Restaurants & Bars' },
            src_tags_json: { old: '["Studio"]', new: '[]' },
            src_notes: { old: '', new: 'lunch' },
          },
          reasons: [{ reason: 'user_classified' }, { reason: 'diverged_entry', ledger: 'main' }],
          at: '2026-12-10T09:00:00Z',
        },
      },
    });
    expect(sourceChangeLines(row)).toEqual([
      'Category: Fast Food → Restaurants & Bars',
      'Tags: Studio → none',
      'Notes: none → lunch',
    ]);
    expect(sourceChangeReasons(row)).toEqual([
      'You had classified it, so your classification stays.',
      'The main entry was edited by hand, so it was left as it is; correct it there.',
    ]);
  });

  it('says nothing for a row with no recorded change', () => {
    expect(sourceChangeLines(importedRow({}))).toEqual([]);
  });
});

describe('heldLedgers', () => {
  it('collects the rows held per ledger, in ledger order', () => {
    const heldIn = (id: number, ledgers: string[]) =>
      importedRow({
        id,
        bookings: ledgers.map((ledger) => ({
          ledger,
          state: 'held' as const,
          reason: 'before_books_from' as const,
          entry_id: null,
          posting_account: null,
          contra_account: null,
          booked_at: null,
        })),
      });
    expect(
      heldLedgers([heldIn(1, ['studio']), heldIn(2, ['studio', 'archive']), heldIn(3, [])]),
    ).toEqual([
      { ledger: 'archive', ids: [2] },
      { ledger: 'studio', ids: [1, 2] },
    ]);
  });

  it('names only the holds Accept must book past, for Accept to release them first', () => {
    const hold = (ledger: string, reason: 'model_tag' | 'before_books_from', state = 'held') => ({
      ledger,
      state: state as 'held' | 'booked',
      reason,
      entry_id: null,
      posting_account: null,
      contra_account: null,
      booked_at: null,
    });
    const rows = [
      importedRow({ id: 1, bookings: [hold('studio', 'model_tag')] }),
      importedRow({ id: 2, bookings: [hold('studio', 'before_books_from')] }),
      // Booked before the cutover: Accept keeps it in by booking it there.
      importedRow({ id: 3, bookings: [hold('archive', 'before_books_from', 'booked')] }),
    ];
    expect(heldLedgers(rows, 'beyond_accept')).toEqual([
      { ledger: 'archive', ids: [3] },
      { ledger: 'studio', ids: [2] },
    ]);
  });
});

describe('a currency hold', () => {
  const hold = (state: 'held' | 'booked') => ({
    ledger: 'main',
    state,
    reason: 'currency_not_allowed' as const,
    entry_id: null,
    posting_account: null,
    contra_account: null,
    booked_at: null,
  });
  const row = importedRow({
    currency: 'PLN',
    review_flags: ['held'],
    review_detail: {
      currency_not_allowed: {
        main: { account: 'Liabilities:Card:Daily', currency: 'PLN', allowed: ['USD', 'EUR'] },
      },
    },
  });

  it('names the account, what its open allows, and how to book it', () => {
    expect(heldLine(hold('held'), row)).toBe(
      'Held for main: Liabilities:Card:Daily is opened for USD, EUR only and the row is in PLN. ' +
        'Add PLN to its open directive, then Accept books it.',
    );
  });

  it('says an entry already booked is in a currency its account no longer takes', () => {
    expect(heldLine(hold('booked'), row)).toBe(
      'Booked in main, though Liabilities:Card:Daily is now opened for USD, EUR only ' +
        'and the row is in PLN.',
    );
  });

  it('names the missing commodity directive the check_commodity plugin wants', () => {
    const undeclared = importedRow({
      currency: 'PLN',
      review_flags: ['held'],
      review_detail: {
        currency_not_allowed: { main: { directive: 'commodity', currency: 'PLN' } },
      },
    });
    expect(heldLine(hold('held'), undeclared)).toBe(
      'Held for main: the ledger has no commodity directive for PLN, which its ' +
        'check_commodity plugin requires. Add commodity PLN to it, then Accept books it.',
    );
    expect(heldLine(hold('booked'), undeclared)).toBe(
      'Booked in main, though the ledger has no commodity directive for PLN, which its ' +
        'check_commodity plugin now requires.',
    );
  });

  it('still reads without the detail', () => {
    expect(heldLine(hold('held'))).toBe('Held for main: in a currency main does not take.');
    expect(heldReasonText('currency_not_allowed', 'main')).toBe('in a currency main does not take');
  });
});

describe('divergedLine', () => {
  const diverged = {
    ledger: 'household',
    state: 'diverged' as const,
    reason: '' as const,
    entry_id: 'e1',
    posting_account: 'Expenses:ResearchReference',
    contra_account: 'Liabilities:Card',
    booked_at: '2026-12-01T10:00:00Z',
  };

  it('names the stored account beside the one the ledger holds now', () => {
    expect(
      divergedLine({
        ...diverged,
        in_ledger: {
          status: 'present',
          accounts: ['Expenses:Subscriptions-and-Apps', 'Liabilities:Card'],
        },
      }),
    ).toBe(
      'Edited in household: booked to Expenses:ResearchReference, the ledger now has Expenses:Subscriptions-and-Apps.',
    );
  });

  it('says so when the edit kept the same accounts', () => {
    expect(
      divergedLine({
        ...diverged,
        in_ledger: {
          status: 'present',
          accounts: ['Liabilities:Card', 'Expenses:ResearchReference'],
        },
      }),
    ).toBe('Edited in household, on the accounts it was booked to.');
  });

  it('names tags the ledger holds that the store did not book (ISSUE-1294)', () => {
    expect(
      divergedLine({
        ...diverged,
        in_ledger: {
          status: 'present',
          accounts: ['Expenses:ResearchReference', 'Liabilities:Card'],
          differs: [{ field: 'tags', stored: ['consulting'], ledger: ['business'] }],
        },
      }),
    ).toBe('Edited in household: the ledger has #business, the transaction #consulting.');
  });

  it('puts a header difference after an account one', () => {
    expect(
      divergedLine({
        ...diverged,
        in_ledger: {
          status: 'present',
          accounts: ['Expenses:Subscriptions-and-Apps', 'Liabilities:Card'],
          differs: [
            { field: 'payee', stored: 'Renamed', ledger: 'Old Name' },
            { field: 'tags', stored: [], ledger: ['side'] },
          ],
        },
      }),
    ).toBe(
      'Edited in household: booked to Expenses:ResearchReference, the ledger now has Expenses:Subscriptions-and-Apps; the ledger\'s payee is "Old Name", the transaction\'s "Renamed"; the ledger has #side, the transaction no tags.',
    );
  });

  it('says an entry was removed by hand', () => {
    expect(divergedLine({ ...diverged, in_ledger: { status: 'missing', accounts: [] } })).toBe(
      'Removed from household by hand; it was booked to Expenses:ResearchReference and Liabilities:Card.',
    );
  });

  it('falls back when the ledger was not read', () => {
    expect(divergedLine({ ...diverged, in_ledger: null })).toBe('Edited in household by hand.');
    expect(divergedLine({ ...diverged, in_ledger: { status: 'unreadable', accounts: [] } })).toBe(
      'Edited in household by hand.',
    );
  });
});

describe('resetLine', () => {
  const base: ResetPreviewLedger = {
    ledger: 'household',
    accepted: false,
    stored: { posting_account: 'Expenses:ResearchReference', contra_account: 'Liabilities:Card' },
    in_ledger: {
      status: 'present',
      accounts: ['Expenses:Subscriptions-and-Apps', 'Liabilities:Card'],
    },
    action: 'replace',
    reason: '',
    entry: '2026-12-01 * "Vendor"\n  id: "e1"',
    posting_account: 'Expenses:Research-and-Reference',
    contra_account: 'Liabilities:Card',
  };

  it('names the accounts a rewrite books, and what it replaces', () => {
    expect(resetLine(base)).toBe(
      'household: rewrites the entry to Expenses:Research-and-Reference and Liabilities:Card, replacing Expenses:Subscriptions-and-Apps.',
    );
  });

  it('says when a rewrite matches what the ledger holds', () => {
    expect(resetLine({ ...base, posting_account: 'Expenses:Subscriptions-and-Apps' })).toBe(
      'household: rewrites the entry to Expenses:Subscriptions-and-Apps and Liabilities:Card, the accounts it has now.',
    );
  });

  it('says a removal, a fresh booking and each case that writes nothing', () => {
    expect(resetLine({ ...base, action: 'remove', entry: null })).toBe(
      'household: removes the entry, since the transaction no longer books into household.',
    );
    expect(
      resetLine({ ...base, action: 'book', in_ledger: { status: 'missing', accounts: [] } }),
    ).toBe(
      'household: books it again under a new id, to Expenses:Research-and-Reference and Liabilities:Card.',
    );
    expect(resetLine({ ...base, action: 'held', reason: 'before_books_from', entry: null })).toBe(
      "household: writes nothing, since household would not take it now (dated just before household's cutover).",
    );
    expect(resetLine({ ...base, action: 'legacy', reason: '', entry: null })).toBe(
      'household: writes nothing, since the old Monarch sync already booked it there.',
    );
    expect(resetLine({ ...base, action: 'none', reason: 'no_contra', entry: null })).toBe(
      'household: writes nothing; there is no contra account to book it against.',
    );
    expect(resetLine({ ...base, action: 'none', reason: 'gone', entry: null })).toBe(
      'household: writes nothing; the entry is gone and the transaction no longer books there.',
    );
  });
});

describe('categoryLink', () => {
  const groceries = {
    id: 7,
    account: 'Expenses:Food:Groceries',
    ledger_accounts: { studio: 'Expenses:Studio:Supplies' },
  };
  const booking = (ledger: string, state: 'booked' | 'held' | 'diverged', account: string) => ({
    ledger,
    state,
    reason: '' as const,
    entry_id: state === 'held' ? null : 'e1',
    posting_account: state === 'held' ? null : account,
    contra_account: null,
    booked_at: null,
  });

  it('opens the account the row booked to, in the household ledger first', () => {
    const row = importedRow({
      date: '2025-11-03',
      category_id: 7,
      bookings: [
        booking('studio', 'booked', 'Expenses:Studio:Supplies'),
        booking('main', 'booked', 'Expenses:Food:Groceries'),
      ],
    });
    expect(categoryLink(row, [groceries], 'main')).toEqual({
      ledger: 'main',
      account: 'Expenses:Food:Groceries',
      year: 2025,
    });
  });

  it("falls back to the category's account in the household ledger when nothing booked yet", () => {
    const row = importedRow({ date: '2026-12-01', category_id: 7, bookings: [] });
    expect(categoryLink(row, [groceries], 'main')).toEqual({
      ledger: 'main',
      account: 'Expenses:Food:Groceries',
      year: 2026,
    });
    // A ledger with its own account for the category uses that one.
    expect(categoryLink(row, [groceries], 'Studio')?.account).toBe('Expenses:Studio:Supplies');
  });

  it('does not follow a hand-edited entry, which may no longer be the category', () => {
    const row = importedRow({
      date: '2026-12-01',
      category_id: 7,
      bookings: [booking('main', 'diverged', 'Expenses:Home:Repair')],
    });
    expect(categoryLink(row, [groceries], 'main')?.account).toBe('Expenses:Food:Groceries');
  });

  it('has nowhere to go without a category, or for a row left out', () => {
    const none = (over: Parameters<typeof importedRow>[0], household = 'main') =>
      categoryLink(importedRow({ bookings: [], ...over }), [groceries], household);
    expect(none({ category_id: null })).toBeNull();
    expect(none({ category_id: 7, skip: true })).toBeNull();
    expect(none({ category_id: 99 })).toBeNull();
    expect(none({ category_id: 7 }, '')).toBeNull();
  });
});

describe('ruleProposal with a split row', () => {
  const splits = [{ amount: '40.00', category_id: 7 }, { rest: true as const }];
  const row = importedRow({
    source: 'monarch-api',
    description: 'POS PURCHASE 03/14 #4417',
    src_payee: 'Riverside Coffee',
    category_id: 12,
    rule_ids: [30],
    splits,
  });
  const match = {
    source: 'monarch-api',
    conditions: [{ field: 'payee', op: 'iexact', value: 'Riverside Coffee' }],
  };

  it("puts the row's split in place of the deciding rule's", () => {
    const own = rule({
      id: 30,
      ...match,
      actions: [
        { type: 'category', category_id: 9 },
        { type: 'split', parts: [{ percent: '10', tags: ['gift'] }, { rest: true }] },
      ],
    });
    expect(ruleProposal(row, [own]).rule.actions).toEqual([
      { type: 'category', category_id: 12 },
      { type: 'split', parts: splits },
    ]);
  });

  it('adds the split to a deciding rule that had none', () => {
    const own = rule({ id: 30, ...match, actions: [{ type: 'category', category_id: 9 }] });
    expect(ruleProposal(row, [own]).rule.actions).toEqual([
      { type: 'category', category_id: 12 },
      { type: 'split', parts: splits },
    ]);
  });
});
