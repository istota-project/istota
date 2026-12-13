import { describe, expect, it } from 'vitest';
import { kindLabel, passedChecks, periodLabel } from './statementConversion';

describe('periodLabel', () => {
  it('names the year once when both ends share it', () => {
    expect(periodLabel({ first_date: '2026-11-02', last_date: '2026-11-26' })).toBe(
      'Nov 2 – Nov 26, 2026',
    );
  });

  it('names both years across a new year', () => {
    expect(periodLabel({ first_date: '2025-12-20', last_date: '2026-01-05' })).toBe(
      'Dec 20, 2025 – Jan 5, 2026',
    );
  });

  it('is one date for a one-day statement, and a dash with none', () => {
    expect(periodLabel({ first_date: '2026-11-02', last_date: '2026-11-02' })).toBe('Nov 2, 2026');
    expect(periodLabel({})).toBe('—');
  });
});

describe('passedChecks', () => {
  it('lists only the checks that came back clean', () => {
    expect(
      passedChecks({
        balance_check: 'consistent',
        reconciliation: { state: 'reconciled' } as never,
      }),
    ).toHaveLength(2);
    expect(
      passedChecks({
        balance_check: 'reversed',
        reconciliation: { state: 'mismatch' } as never,
      }),
    ).toEqual([]);
  });
});

it('labels each file kind', () => {
  expect(['delimited', 'xlsx', 'ofx', 'pdf'].map((k) => kindLabel(k as never))).toEqual([
    'CSV',
    'XLSX',
    'OFX',
    'PDF',
  ]);
});
