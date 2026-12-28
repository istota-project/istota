import { formatDecimal } from '$lib/format';

/**
 * The code written after an imported row's amount (`SignedValue`'s `suffix`).
 * None for USD, which every row was before rows had a currency and which a
 * row naming none still is; a ledger entry's position carries its own code.
 */
export function currencySuffix(currency: string | null | undefined): string | undefined {
  return currency && currency !== 'USD' ? ` ${currency}` : undefined;
}

const SYMBOLS: Record<string, string> = { USD: '$', EUR: '€', GBP: '£' };

/** The symbol of a currency that has one of its own here, else nothing. */
export function currencySymbol(currency: string): string {
  return SYMBOLS[currency] ?? '';
}

/**
 * An invoice amount as the invoice prints it: `$1,200.00`, `€1,200.00`, or
 * `CHF 1,200.00`. The client copy of `invoicing.format_money`: a symbol only
 * for the codes where it names one currency, so `$` never stands for CAD.
 * An empty code is USD, what every invoice was before invoices had one.
 */
export function formatMoney(amount: number, currency: string | null | undefined): string {
  const code = (currency || 'USD').toUpperCase();
  const symbol = SYMBOLS[code];
  return symbol ? `${symbol}${formatDecimal(amount)}` : `${code} ${formatDecimal(amount)}`;
}

/**
 * Amounts totalled per currency, in the order each currency first appears.
 * Two currencies are never added together.
 */
export function totalsByCurrency<T>(
  items: readonly T[],
  amount: (item: T) => number,
  currency: (item: T) => string | null | undefined,
): { currency: string; total: number }[] {
  const totals = new Map<string, number>();
  for (const item of items) {
    const code = (currency(item) || 'USD').toUpperCase();
    totals.set(code, (totals.get(code) ?? 0) + amount(item));
  }
  return [...totals].map(([code, total]) => ({
    currency: code,
    total: Math.round(total * 100) / 100,
  }));
}

/** Per-currency totals as one line: `$1,500.00 · CHF 500.00`. */
export function formatTotals(totals: readonly { currency: string; total: number }[]): string {
  return totals.map((t) => formatMoney(t.total, t.currency)).join(' · ');
}
