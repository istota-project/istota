import type { SignedDirection } from '@minot/ui';
import type { AccountRow, PositionRow } from '$lib/money/api';

export interface AccountNode {
  name: string;
  fullName: string;
  balance: string;
  /** The account's own figure in the operating currency, when the answer carries one. */
  converted: string | null;
  unconverted: string[];
  children: AccountNode[];
  depth: number;
}

export function buildTree(rows: AccountRow[]): AccountNode[] {
  const root: AccountNode[] = [];
  const nodeMap = new Map<string, AccountNode>();

  for (const row of rows) {
    const parts = row.account.split(':');
    let current = root;
    let path = '';

    for (let i = 0; i < parts.length; i++) {
      path = path ? `${path}:${parts[i]}` : parts[i];
      let node = nodeMap.get(path);
      if (!node) {
        node = {
          name: parts[i],
          fullName: path,
          balance: '',
          converted: null,
          unconverted: [],
          children: [],
          depth: i,
        };
        nodeMap.set(path, node);
        current.push(node);
      }
      if (i === parts.length - 1) {
        node.balance = row['sum(position)'] || '';
        node.converted = row.converted ?? null;
        node.unconverted = row.unconverted ?? [];
      }
      current = node.children;
    }
  }

  return root;
}

/**
 * The direction of an `Income:` or `Expenses:` amount, which is income or
 * expense by kind whatever its sign; none for any other account.
 */
export function accountDirection(account: string): SignedDirection | undefined {
  if (account.startsWith('Income:')) return 'positive';
  if (account.startsWith('Expenses:')) return 'negative';
  return undefined;
}

export function shouldInvert(account: string): boolean {
  return /^(Income|Liabilities|Equity):/.test(account);
}

/** Each amount of a position with its sign turned round; a lot's cost in braces keeps its own. */
export function invertAmount(s: string): string {
  return s.replace(/(^\s*|,\s+)(-?)(?=\d)/g, (_, before, sign) => before + (sign ? '' : '-'));
}

export function displayBalance(pos: string, account: string): string {
  if (!pos || pos.trim() === '') return '';
  return shouldInvert(account) ? invertAmount(pos) : pos;
}

/**
 * Nothing posted, and nothing in a total. Amounts booked and reversed at two
 * rates sum to nothing natively and still leave a converted figure.
 */
export function isEmptyRow(row: PositionRow): boolean {
  return (
    (row['sum(position)'] || '').trim() === '' &&
    !Number(row.converted ?? 0) &&
    (row.unconverted ?? []).length === 0
  );
}

/** The number and currency of a position holding one plain amount; null for anything else. */
export function singleAmount(position: string): { value: number; currency: string } | null {
  const match = position.trim().match(/^(-?[\d,]*\.?\d+)\s+(\S+)$/);
  if (!match) return null;
  return { value: parseFloat(match[1].replace(/,/g, '')), currency: match[2] };
}

export interface Figures<T extends PositionRow> {
  /** Every row with `converted` and `unconverted` set. */
  rows: T[];
  currency: string;
  /** The server converted them, each amount at a rate or at cost. */
  fromServer: boolean;
}

/**
 * The rows with a figure each in one currency, so a total never adds two.
 *
 * The server sends the figures when the ledger holds anything besides its
 * operating currency. Without them the amounts are that currency's already,
 * except in a ledger that sets none: there the currency held most often is
 * counted, and any other amount is listed as unconverted.
 */
export function withFigures<T extends PositionRow>(
  rows: T[],
  operating: string | null | undefined,
): Figures<T> {
  if (rows.some((row) => row.converted !== undefined)) {
    return { rows, currency: operating ?? '', fromServer: true };
  }
  const held = rows.map((row) =>
    (row['sum(position)'] || '').split(/,\s+/).filter((p) => p.trim()),
  );
  const codes = held.flat().flatMap((part) => singleAmount(part)?.currency ?? []);
  const currency = operating || mostCommon(codes);
  return {
    currency,
    fromServer: false,
    rows: rows.map((row, i) => {
      let converted: string | null = null;
      const unconverted: string[] = [];
      for (const part of held[i]) {
        const amount = singleAmount(part);
        // A position holds each plain currency once.
        if (amount && amount.currency === currency) converted = String(amount.value);
        else unconverted.push(part.trim());
      }
      return { ...row, converted, unconverted };
    }),
  };
}

function mostCommon(codes: string[]): string {
  const counts = new Map<string, number>();
  for (const code of codes) counts.set(code, (counts.get(code) ?? 0) + 1);
  let best = '';
  for (const [code, count] of counts) {
    if (count > (counts.get(best) ?? 0)) best = code;
  }
  return best;
}

/** The raw sum, in ledger sign, of the rows' figures in the operating currency. */
export function sumConverted(rows: PositionRow[]): number {
  let total = 0;
  for (const row of rows) {
    if (row.converted != null) total += Number(row.converted);
  }
  return total;
}

/** A row's figure in the operating currency, signed as `displayBalance` signs the native one. */
export function displayConverted(converted: string, account: string): number {
  const value = Number(converted);
  return shouldInvert(account) ? -value : value;
}

/** Each account's native amounts the conversion left out, as `Account: amount` lines. */
export function unconvertedLines(rows: PositionRow[]): string[] {
  const lines: string[] = [];
  for (const row of rows) {
    for (const amount of row.unconverted ?? []) lines.push(`${row.account}: ${amount}`);
  }
  return lines;
}

// Lives in `$lib/format` now, beside the bare `formatDecimal` the six
// components that re-implemented this one were actually after. Re-exported
// here because every money surface imports it from this module.
export { formatAmount, formatDecimal } from '$lib/format';
