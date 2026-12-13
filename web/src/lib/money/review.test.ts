import { describe, expect, it } from 'vitest';
import {
  REVIEW_GROUPS,
  bookingLedgers,
  classificationChips,
  divergedLine,
  groupReviewRows,
  heldLedgers,
  resetLine,
  ruleDraftFromRow,
  sourceChangeLines,
  sourceChangeReasons,
} from './review';
import { importedRow } from '$lib/components/money/reviewFixtures';
import type { ResetPreviewLedger } from './api';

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

  it('falls back to the description, and leaves out what the row has not got', () => {
    const rule = ruleDraftFromRow(importedRow({ description: 'MYSTERY VENDOR', model: null }));
    expect(rule.conditions).toEqual([
      { field: 'description', op: 'contains', value: 'MYSTERY VENDOR' },
    ]);
    expect(rule.actions).toEqual([]);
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
