import type { SignedDirection } from '@minot/ui';
import type { AccountRow } from '$lib/money/api';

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

export function invertAmount(s: string): string {
  return s.replace(/-?([\d,]+\.?\d*)/, (m) => {
    if (m.startsWith('-')) return m.slice(1);
    return '-' + m;
  });
}

export function displayBalance(pos: string, account: string): string {
  if (!pos || pos.trim() === '') return '';
  return shouldInvert(account) ? invertAmount(pos) : pos;
}

/**
 * Extract the numeric value from a beancount position string like "1234.56 USD".
 * For multi-commodity positions (containing commas between amounts), returns NaN.
 */
export function parseAmount(s: string): number {
  if (!s || s.trim() === '') return 0;
  const trimmed = s.trim();
  // Multi-commodity: "100 USD, 10 AAPL" — can't reduce to single number
  if (/\d\s+[A-Z].*,/.test(trimmed)) return NaN;
  const match = trimmed.match(/^-?([\d,]+\.?\d*)/);
  if (!match) return 0;
  const num = parseFloat(match[0].replace(/,/g, ''));
  return num;
}

/**
 * Sum balances for a list of account rows, applying sign inversion where appropriate.
 * Returns the total and the currency string (e.g., "USD").
 */
export function sumBalances(rows: AccountRow[]): { total: number; currency: string } {
  let total = 0;
  let currency = '';
  for (const row of rows) {
    const pos = row['sum(position)'] || '';
    const amount = parseAmount(pos);
    if (isNaN(amount)) continue;
    const inv = shouldInvert(row.account) ? -amount : amount;
    total += inv;
    if (!currency) {
      const m = pos.match(/[A-Z]{2,}/);
      if (m) currency = m[0];
    }
  }
  return { total, currency };
}

/** The raw sum, in ledger sign, of the rows' figures in the operating currency. */
export function sumConverted(rows: AccountRow[]): number {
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
export function unconvertedLines(rows: AccountRow[]): string[] {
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
