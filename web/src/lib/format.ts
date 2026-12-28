/**
 * Number rendering shared across the app: money, file sizes and distances.
 *
 * Both were already written down once and re-implemented anyway.
 * `money/utils/accounts.formatAmount` was exported and six components declared
 * the same `toLocaleString` call under five different names without importing
 * it; `health/documents.formatBytes` was exported *and unit-tested*, and
 * `/admin` carried a second version that answers differently for the same
 * input — 1536 bytes reads `1.5 KB` there and `2 KB` here.
 *
 * The health copy is the survivor, on the rule this spec applies everywhere:
 * it is the stricter of the two. A negative byte count renders `—` rather than
 * `NaN undefined`, and a `NaN` renders `—` rather than `0 B`, both of which the
 * `/admin` version got wrong by not asking.
 *
 * Re-exported from `$lib/money/utils/accounts` and `$lib/health/documents` so
 * existing imports keep working; those are the module docs a reader looking for
 * either helper will reach first.
 */

/**
 * A bare decimal figure, two places, grouped for the reader's locale.
 *
 * No currency symbol: the callers put the `$` in the template. A figure that
 * rounds to nothing has no sign, so neither `-0.001` nor `-0` reads `-0.00`.
 */
export function formatDecimal(value: number): string {
  const shown = roundsToZero(value) ? 0 : value;
  return shown.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

function roundsToZero(value: number): boolean {
  return Number(value.toFixed(2)) === 0;
}

/** A statutory dollar figure as the tax forms print it: `$150,000`. */
export function formatWholeDollar(value: number): string {
  return '$' + value.toLocaleString(undefined, { maximumFractionDigits: 0 });
}

const USD_PRICE = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 3,
});

/** A small dollar price, with the third decimal a cheap one needs: `$2.00`, `$0.019`. */
export function formatUsdPrice(value: number): string {
  return USD_PRICE.format(value);
}

/** A share as the tax forms print it: `90%`, `110%`, `17.5%`. */
export function formatShare(share: number): string {
  return `${Number((share * 100).toFixed(1))}%`;
}

/** A whole number with its noun, grouped for the reader: `1,204 points`, `1 point`. */
export function formatCount(n: number, noun: string): string {
  return `${n.toLocaleString()} ${noun}${n === 1 ? '' : 's'}`;
}

/** A signed amount with its currency: `-1,234.56 USD`. */
export function formatAmount(value: number, currency: string): string {
  const sign = value < 0 && !roundsToZero(value) ? '-' : '';
  return `${sign}${formatDecimal(Math.abs(value))} ${currency}`;
}

/**
 * Human file size. Binary units, one decimal above KB.
 *
 * Whole numbers at KB and from 10 upwards in every unit, because the extra
 * digit is noise at that magnitude: `180 KB`, `1.5 MB`, `12 MB`.
 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const rounded = value >= 10 || unit === 0 ? Math.round(value) : Math.round(value * 10) / 10;
  return `${rounded} ${units[unit]}`;
}

/**
 * A distance in metres: whole metres under 1000, else kilometres to one
 * decimal. The unit is chosen on the unrounded value, so 999.6 is `1000 m`.
 */
export function formatDistance(m: number): string {
  if (m < 1000) return `${Math.round(m)} m`;
  const km = m / 1000;
  // A tenth of a kilometre is worth reading across town, noise across a country.
  if (Math.round(km * 10) < 100) {
    const tenths = km.toLocaleString(undefined, {
      minimumFractionDigits: 1,
      maximumFractionDigits: 1,
    });
    return `${tenths} km`;
  }
  return `${Math.round(km).toLocaleString(undefined)} km`;
}
