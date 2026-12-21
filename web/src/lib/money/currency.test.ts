import { describe, expect, it } from 'vitest';
import { currencySuffix, formatMoney, formatTotals, totalsByCurrency } from './currency';

describe('formatMoney', () => {
  // The same strings `invoicing.format_money` prints on the invoice.
  it.each([
    [1200, 'USD', '$1,200.00'],
    [1200, 'EUR', '€1,200.00'],
    [1200, 'GBP', '£1,200.00'],
    [2400.5, 'CHF', 'CHF 2,400.50'],
    [99, 'PLN', 'PLN 99.00'],
    [10, 'CAD', 'CAD 10.00'],
    [10, 'chf', 'CHF 10.00'],
  ])('writes %s %s as %s', (amount, currency, text) => {
    expect(formatMoney(amount, currency)).toBe(text);
  });

  it('reads a missing currency as USD, what every invoice was before', () => {
    expect(formatMoney(5, '')).toBe('$5.00');
    expect(formatMoney(5, null)).toBe('$5.00');
    expect(formatMoney(5, undefined)).toBe('$5.00');
  });
});

describe('totalsByCurrency', () => {
  const rows = [
    { total: 1500, currency: 'USD' },
    { total: 2400, currency: 'CHF' },
    { total: 0.1, currency: 'USD' },
    { total: 0.2, currency: 'USD' },
    { total: 1250, currency: 'EUR' },
    { total: 100, currency: '' },
  ];

  it('totals each currency apart, in the order each first appears', () => {
    expect(
      totalsByCurrency(
        rows,
        (r) => r.total,
        (r) => r.currency,
      ),
    ).toEqual([
      { currency: 'USD', total: 1600.3 },
      { currency: 'CHF', total: 2400 },
      { currency: 'EUR', total: 1250 },
    ]);
  });

  it('has nothing to total for no rows', () => {
    expect(
      totalsByCurrency(
        [],
        () => 0,
        () => 'USD',
      ),
    ).toEqual([]);
  });

  it('writes the totals as one line', () => {
    expect(
      formatTotals([
        { currency: 'USD', total: 1600.3 },
        { currency: 'CHF', total: 2400 },
      ]),
    ).toBe('$1,600.30 · CHF 2,400.00');
  });
});

it('leaves an imported USD row without a suffix', () => {
  expect(currencySuffix('USD')).toBeUndefined();
  expect(currencySuffix('CHF')).toBe(' CHF');
});
