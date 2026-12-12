import type { ConversionCase, ConversionEntry, ConversionSkipReason } from './api';

/**
 * The Monarch category conversion's plan, edited on the client before the
 * server checks it. Every edit returns a new list: the page keeps the
 * proposal it read and sends the edited copy.
 */

export const SKIP_REASONS: Record<ConversionSkipReason, string> = {
  disabled: 'it is switched off',
  conditions: 'it matches on more than one Monarch category, or on something else',
  actions: 'it does more than book an account',
  no_ledger: 'a booking in it names no ledger',
};

export function skipReason(reason: string): string {
  return SKIP_REASONS[reason as ConversionSkipReason] ?? reason;
}

/** What the table and the merge picker call an entry. */
export function entryName(entry: ConversionEntry): string {
  return entry.monarch_names.join(', ');
}

export function sameLedgerAccounts(a: Record<string, string>, b: Record<string, string>): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  return [...keys].every((key) => a[key] === b[key]);
}

/**
 * The entries `index` may merge into: those booking the same account in every
 * ledger. The server's structural check refuses any other merge, since the
 * merged category could book only one of the two.
 */
export function mergeTargets(entries: ConversionEntry[], index: number): number[] {
  const from = entries[index];
  if (!from) return [];
  const out: number[] = [];
  entries.forEach((entry, i) => {
    if (i !== index && sameLedgerAccounts(entry.ledger_accounts, from.ledger_accounts)) {
      out.push(i);
    }
  });
  return out;
}

/** `from` folded into `into`, which keeps its category and default account. */
export function mergeEntries(
  entries: ConversionEntry[],
  from: number,
  into: number,
): ConversionEntry[] {
  const source = entries[from];
  const target = entries[into];
  if (!source || !target || from === into) return entries;
  const merged: ConversionEntry = {
    ...target,
    monarch_names: [...target.monarch_names, ...source.monarch_names],
    rule_ids: [...target.rule_ids, ...source.rule_ids],
  };
  return entries.flatMap((entry, i) => (i === from ? [] : i === into ? [merged] : [entry]));
}

/** One entry with `change` applied, the rest as they were. */
export function updateEntry(
  entries: ConversionEntry[],
  index: number,
  change: (entry: ConversionEntry) => ConversionEntry,
): ConversionEntry[] {
  return entries.map((entry, i) => (i === index ? change(entry) : entry));
}

/** A refused case in words, as the server's own message words it. */
export function describeCase(c: ConversionCase): string {
  if (c.reason === 'category_shadowed') {
    return `'${c.monarch_category}': rule ${c.by_rule} sets the category before the converted rule`;
  }
  if (c.reason === 'category_shared') {
    const rules = (c.rule_ids ?? []).join(', ');
    return `category ${c.category_id} in ${c.ledger}: rules ${rules} book ${c.was} there and would book ${c.would_be}`;
  }
  let line = `'${c.monarch_category}' in ${c.ledger}: ${c.was} would become ${c.would_be}`;
  if (c.reason === 'rows' && c.rows !== undefined) {
    line += ` (${c.rows} synced row${c.rows === 1 ? '' : 's'})`;
  }
  return line;
}
