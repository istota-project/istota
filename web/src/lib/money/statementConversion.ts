import type { Conversion, ConversionChecks, ConversionRow, ImportAccount } from './api';

/** The source every converted statement is staged as; its import accounts are the Account field's choices. */
export const STANDARD_SOURCE = 'standard-csv';

/** The Account field's choice for an account no import account has yet. */
export const NEW_ACCOUNT = '__new__';

/** A conversion the daemon has not finished with: the page polls it. */
export function conversionOpen(conversion: Conversion): boolean {
  return conversion.state === 'pending' || conversion.state === 'running';
}

/** How the rows were read, for the line under the card's title. */
export function methodLabel(conversion: Conversion): string {
  switch (conversion.method) {
    case 'layout':
      return conversion.label
        ? `Read with your saved layout “${conversion.label}”`
        : 'Read with your saved layout';
    case 'model_layout':
      return 'Layout written by the model';
    case 'ofx':
      return 'OFX';
    case 'pdf': {
      const pages = conversion.checks.pages ?? 0;
      return pages > 0 ? `PDF, ${pages} ${pages === 1 ? 'page' : 'pages'}` : 'PDF';
    }
    default:
      return '';
  }
}

/** A decimal string with its sign turned over; zero stays unsigned. */
export function negateAmount(amount: string): string {
  const text = amount.trim();
  if (!text) return text;
  if (text.startsWith('-')) return text.slice(1);
  if (Number(text) === 0) return text;
  return `-${text.replace(/^\+/, '')}`;
}

export interface ConversionTotals {
  outflowCount: number;
  outflowTotal: string;
  inflowCount: number;
  inflowTotal: string;
}

/** The outflow and inflow figures, swapped and negated when the amounts are reversed. */
export function conversionTotals(checks: ConversionChecks, flip: boolean): ConversionTotals {
  const outflowCount = checks.outflow_count ?? 0;
  const outflowTotal = checks.outflow_total ?? '0.00';
  const inflowCount = checks.inflow_count ?? 0;
  const inflowTotal = checks.inflow_total ?? '0.00';
  if (!flip) return { outflowCount, outflowTotal, inflowCount, inflowTotal };
  return {
    outflowCount: inflowCount,
    outflowTotal: negateAmount(inflowTotal),
    inflowCount: outflowCount,
    inflowTotal: negateAmount(outflowTotal),
  };
}

/** The sample rows as the table shows them, amounts reversed when asked. */
export function shownRows(rows: ConversionRow[], flip: boolean): ConversionRow[] {
  if (!flip) return rows;
  return rows.map((row) => ({ ...row, amount: negateAmount(row.amount) }));
}

/** The `standard-csv` import accounts, by their account string, for the Account field. */
export function standardAccounts(accounts: ImportAccount[]): string[] {
  const names = accounts.filter((a) => a.source === STANDARD_SOURCE).map((a) => a.source_account);
  return [...new Set(names)].sort((a, b) => a.localeCompare(b));
}

/**
 * The Account field's starting choice: the existing account the hint names,
 * else a new account with the hint as its text.
 */
export function initialAccount(
  hint: string,
  existing: string[],
): { choice: string; newAccount: string } {
  const named = hint.trim();
  if (named && existing.includes(named)) return { choice: named, newAccount: '' };
  return { choice: NEW_ACCOUNT, newAccount: named };
}

/** The first `limit` lines of a list, and how many more there are. */
export function firstLines<T>(items: T[], limit = 10): { shown: T[]; more: number } {
  return { shown: items.slice(0, limit), more: Math.max(0, items.length - limit) };
}
