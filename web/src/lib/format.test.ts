/**
 * The byte and amount rules, and the one input the two byte formatters
 * disagreed about.
 *
 * `health/documents.test.ts` already covered `formatBytes` and keeps doing so
 * through the re-export; what is here is the divergence itself, so the case
 * that motivated the move is written down where the survivor lives.
 */

import { describe, expect, it, vi } from 'vitest';

import {
  formatAmount,
  formatBytes,
  formatDecimal,
  formatDistance,
  formatShare,
  formatWholeDollar,
} from '$lib/format';

describe('formatBytes', () => {
  it('answers 1536 the way the health helper did, not the way /admin did', () => {
    // /admin computed `(1536/1024).toFixed(1)` and rendered `1.5 KB`; this
    // rounds at KB, where the extra digit is noise.
    expect(formatBytes(1536)).toBe('2 KB');
  });

  it('is stricter than the /admin copy about values that are not sizes', () => {
    // /admin: `Math.log(-1)` is NaN, so `units[NaN]` rendered `NaN undefined`.
    expect(formatBytes(-1)).toBe('—');
    // /admin: `!NaN` is true, so a NaN rendered as a confident `0 B`.
    expect(formatBytes(Number.NaN)).toBe('—');
    expect(formatBytes(Number.POSITIVE_INFINITY)).toBe('—');
  });

  it('keeps one decimal below 10 and drops it above', () => {
    expect(formatBytes(0)).toBe('0 B');
    expect(formatBytes(1023)).toBe('1023 B');
    expect(formatBytes(1024)).toBe('1 KB');
    expect(formatBytes(1024 * 1024 * 1.5)).toBe('1.5 MB');
    expect(formatBytes(1024 * 1024 * 12.34)).toBe('12 MB');
  });
});

describe('formatDecimal and formatAmount', () => {
  it('renders two places', () => {
    expect(formatDecimal(1)).toBe('1.00');
    expect(formatDecimal(1.005)).toBe('1.01');
    expect(formatDecimal(0)).toBe('0.00');
  });

  it('puts the sign in front of the figure, not inside it', () => {
    // The six components that re-implemented the inner call wanted the bare
    // figure; `formatAmount` is the one that owns the sign and the currency.
    expect(formatAmount(-1234.5, 'USD')).toBe(`-${formatDecimal(1234.5)} USD`);
    expect(formatAmount(1234.5, 'USD')).toBe(`${formatDecimal(1234.5)} USD`);
  });
});

describe('a figure that rounds to zero', () => {
  it.each([-0.001, -0, 0, 0.001])('has no sign: %d', (value) => {
    expect(formatDecimal(value)).toBe('0.00');
    expect(formatAmount(value, 'USD')).toBe('0.00 USD');
  });

  it('keeps the sign of a figure that rounds to a cent', () => {
    expect(formatDecimal(-0.006)).toBe('-0.01');
    expect(formatAmount(-0.006, 'USD')).toBe('-0.01 USD');
  });
});

describe('formatWholeDollar and formatShare', () => {
  it('prints a statutory threshold without cents', () => {
    expect(formatWholeDollar(75_000)).toMatch(/^\$75[,.\s\u00a0\u202f]?000$/);
  });

  it('prints a share to one decimal, dropping a trailing zero', () => {
    expect(formatShare(0.9)).toBe('90%');
    expect(formatShare(1.1)).toBe('110%');
    expect(formatShare(0.175)).toBe('17.5%');
  });
});

describe('formatDistance', () => {
  it('renders whole metres under a kilometre', () => {
    expect(formatDistance(350)).toBe('350 m');
    expect(formatDistance(12.4)).toBe('12 m');
  });

  it('chooses the unit before rounding, so 999.6 stays in metres', () => {
    expect(formatDistance(999.6)).toBe('1000 m');
  });

  it('renders one decimal of a kilometre from 1000 m up to 10 km', () => {
    const tenths = (km: number) =>
      `${km.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} km`;
    expect(formatDistance(1000)).toBe(tenths(1));
    expect(formatDistance(4200)).toBe(tenths(4.2));
    expect(formatDistance(9940)).toBe(tenths(9.9));
  });

  it('uses the same locale for the decimal as for the thousands', () => {
    const spy = vi.spyOn(Number.prototype, 'toLocaleString');
    formatDistance(4200);
    formatDistance(2312500);
    expect(spy).toHaveBeenCalledTimes(2);
    spy.mockRestore();
  });

  it('renders whole kilometres from 10 km, grouped by the locale', () => {
    expect(formatDistance(9960)).toBe('10 km');
    expect(formatDistance(38000)).toBe('38 km');
    expect(formatDistance(2312500)).toBe(`${(2313).toLocaleString(undefined)} km`);
  });
});
