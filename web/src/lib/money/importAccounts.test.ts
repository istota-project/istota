import { describe, expect, it } from 'vitest';
import type { LedgerSettingsRow } from './api';
import { importedRow } from '$lib/components/money/reviewFixtures';
import {
  balanceSheetAccounts,
  householdLedger,
  otherLedgerNames,
  tagRouting,
  unmappedSourceAccounts,
} from './importAccounts';

function ledger(over: Partial<LedgerSettingsRow>): LedgerSettingsRow {
  return {
    name: 'main',
    file: 'main.beancount',
    default: false,
    archived_at: null,
    takes: 'none',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    tax_ledger: false,
    show_transfers: false,
    counts: {
      monarch_profiles: 0,
      import_accounts: 0,
      category_overrides: 0,
      bookings: { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 },
    },
    ...over,
  };
}

describe('householdLedger', () => {
  it('asks first about the ledger taking everything, then the default', () => {
    const ledgers = [
      ledger({ name: 'Studio', default: true, takes: 'tagged' }),
      ledger({ name: 'Home', takes: 'all' }),
      ledger({ name: 'Old', takes: 'all', archived_at: '2026-01-01T00:00:00Z' }),
    ];
    expect(householdLedger(ledgers)).toBe('home');
    expect(otherLedgerNames(ledgers, 'home')).toEqual(['studio']);
    expect(householdLedger([ledger({ name: 'Studio', default: true })])).toBe('studio');
    expect(householdLedger([])).toBe('');
  });
});

describe('balanceSheetAccounts', () => {
  it('keeps the asset and liability accounts', () => {
    expect(
      balanceSheetAccounts([
        { account: 'Assets:Bank' },
        { account: 'Expenses:Food' },
        { account: 'Liabilities:Card' },
      ]),
    ).toEqual(['Assets:Bank', 'Liabilities:Card']);
  });
});

describe('unmappedSourceAccounts', () => {
  it('gathers the rows waiting on each account, with their count and dates', () => {
    const waiting = (id: number, account: string, date: string) =>
      importedRow({
        id,
        source: 'monarch-api',
        source_account: account,
        source_account_name: account === 'acct-1' ? 'Example Travel Card' : '',
        date,
        review_flags: ['unmapped_account'],
      });
    expect(
      unmappedSourceAccounts([
        waiting(1, 'acct-1', '2026-12-06'),
        waiting(2, 'acct-1', '2026-12-02'),
        waiting(3, 'acct-2', '2026-12-04'),
        importedRow({ id: 4, review_flags: ['model'] }),
      ]),
    ).toEqual([
      {
        source: 'monarch-api',
        source_account: 'acct-1',
        name: 'Example Travel Card',
        rows: 2,
        first_date: '2026-12-02',
        last_date: '2026-12-06',
      },
      {
        source: 'monarch-api',
        source_account: 'acct-2',
        name: '',
        rows: 1,
        first_date: '2026-12-04',
        last_date: '2026-12-04',
      },
    ]);
  });
});

describe('tagRouting', () => {
  const ledgers = [
    ledger({ name: 'main', takes: 'all' }),
    ledger({ name: 'consulting', takes: 'tagged', tag: 'consulting' }),
    ledger({ name: 'Studio', takes: 'tagged', tag: 'business' }),
    ledger({ name: 'old', takes: 'tagged', tag: 'travel', archived_at: '2026-01-01T00:00:00Z' }),
  ];

  it('names the ledgers a tagged route sends the tags to', () => {
    expect(tagRouting(['consulting'], ledgers)).toEqual({ books: ['consulting'], unrouted: [] });
    expect(tagRouting(['business', 'consulting'], ledgers)).toEqual({
      books: ['Studio', 'consulting'],
      unrouted: [],
    });
  });

  it('lists a tag no unarchived ledger takes', () => {
    expect(tagRouting(['travel', 'consulting', 'foo'], ledgers)).toEqual({
      books: ['consulting'],
      unrouted: ['travel', 'foo'],
    });
    expect(tagRouting([], ledgers)).toEqual({ books: [], unrouted: [] });
  });
});
