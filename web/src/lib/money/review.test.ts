import { describe, expect, it } from 'vitest';
import {
  REVIEW_GROUPS,
  bookingLedgers,
  classificationChips,
  groupReviewRows,
  ruleDraftFromRow,
} from './review';
import { importedRow } from '$lib/components/money/reviewFixtures';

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
    expect(groups.map((g) => [g.flag, g.rows.map((r) => r.id)])).toEqual([
      ['possible_duplicate', [3]],
      ['held', [2]],
      ['uncategorized', [4]],
      ['model', [1]],
    ]);
  });

  it('keeps the six groups in the order the spec gives', () => {
    expect(REVIEW_GROUPS.map((g) => g.title)).toEqual([
      'Possible duplicates',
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
          entry_id: 'a',
          posting_account: 'Expenses:Software',
          contra_account: 'Liabilities:Card',
          booked_at: '2026-12-03T10:00:00Z',
        },
        {
          ledger: 'studio',
          state: 'held',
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
