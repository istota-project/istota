import { describe, expect, it } from 'vitest';
import type { LedgerSettingsRow } from './api';
import {
  businessShare,
  emptyPart,
  formToParts,
  partsToForm,
  restCents,
  shareCents,
  splitFieldPath,
  taxLedgerTag,
  unsignedAmount,
} from './splits';

describe('the stored shape', () => {
  it('reads every share kind and writes back what the server stores', () => {
    const stored = [
      { percent: '50', tags: ['business'] },
      { amount: '12.40', category_id: 7, skip_ledgers: ['main'] },
      { rest: true as const },
    ];
    const form = partsToForm(stored);
    expect(form.map((p) => [p.kind, p.value])).toEqual([
      ['percent', '50'],
      ['amount', '12.40'],
      ['rest', ''],
    ]);
    expect(formToParts(form)).toEqual(stored);
  });

  it('sends a share trimmed and leaves out what a part does not set', () => {
    const form = [
      { ...emptyPart('amount', ' 40.00 '), skip_ledgers: ['b', 'a'] },
      emptyPart('rest'),
    ];
    expect(formToParts(form)).toEqual([
      { amount: '40.00', skip_ledgers: ['a', 'b'] },
      { rest: true },
    ]);
  });

  it('fills a business share with the tag and the rest', () => {
    expect(formToParts(businessShare('business', '30'))).toEqual([
      { percent: '30', tags: ['business'] },
      { rest: true },
    ]);
  });
});

describe('shareCents', () => {
  it('rounds a percentage toward zero and gives the odd cent to the rest', () => {
    const form = partsToForm([{ percent: '33.33' }, { percent: '33.33' }, { rest: true }]);
    expect(shareCents(form, '10.00')).toEqual([333, 333, 334]);
  });

  it('takes the share of the whole whatever the sign, and fixed amounts as typed', () => {
    const form = partsToForm([{ percent: '50' }, { amount: '18.99' }, { rest: true }]);
    expect(shareCents(form, '-80.00')).toEqual([4000, 1899, 2101]);
  });

  it('gives half of one cent nothing', () => {
    expect(shareCents(partsToForm([{ percent: '50' }, { rest: true }]), '-0.01')).toEqual([0, 1]);
  });

  it('reports fixed parts larger than the transaction as a negative rest', () => {
    const form = partsToForm([{ amount: '40.00' }, { rest: true }]);
    expect(restCents(form, '-35.00')).toBe(-500);
  });

  it('has no figure while a share is empty, zero or not a number the server takes', () => {
    for (const value of ['', '0', '12.345', '1e3', '٣']) {
      expect(restCents([emptyPart('percent', value), emptyPart('rest')], '-80.00')).toBeNull();
    }
  });
});

describe('splitFieldPath', () => {
  it('names the part and the key a server error points at', () => {
    expect(splitFieldPath('splits[1].percent')).toEqual({ index: 1, key: 'percent' });
    expect(splitFieldPath('splits[0].tags[2]')).toEqual({ index: 0, key: 'tags[2]' });
    expect(splitFieldPath('splits[3]')).toEqual({ index: 3, key: '' });
    expect(splitFieldPath('actions[2].parts[0].amount', 'actions[2].parts')).toEqual({
      index: 0,
      key: 'amount',
    });
    expect(splitFieldPath('splits')).toBeNull();
    expect(splitFieldPath('skip_ledgers')).toBeNull();
  });
});

describe('taxLedgerTag', () => {
  const ledger = (over: Partial<LedgerSettingsRow>) => ({ ...over }) as LedgerSettingsRow;

  it("is the tax ledger's route tag when it takes tagged transactions", () => {
    const ledgers = [
      ledger({ name: 'main', takes: 'all', tag: '', tax_ledger: false, archived_at: null }),
      ledger({
        name: 'studio',
        takes: 'tagged',
        tag: 'studio',
        tax_ledger: true,
        show_transfers: false,
        archived_at: null,
      }),
    ];
    expect(taxLedgerTag(ledgers)).toBe('studio');
  });

  it('is null when the tax ledger takes everything, or there is none', () => {
    expect(
      taxLedgerTag([ledger({ takes: 'all', tag: '', tax_ledger: true, archived_at: null })]),
    ).toBeNull();
    expect(
      taxLedgerTag([
        ledger({ takes: 'tagged', tag: 'studio', tax_ledger: false, archived_at: null }),
      ]),
    ).toBeNull();
  });
});

it('reads an amount unsigned with two places', () => {
  expect(unsignedAmount('-80')).toBe('80.00');
  expect(unsignedAmount('12.5')).toBe('12.50');
});
