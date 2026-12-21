import type { LedgerSettingsRow, SplitPart } from './api';

export type { SplitPart };

/**
 * A split as the parts editor holds it, and the arithmetic for the figure
 * its `rest` row shows. The figure is display only: the server resolves the
 * split (`core/splits.resolve`) and its preview is what counts, so this
 * follows the same rule (integer cents, percentages rounded toward zero, the
 * rest takes what is left) only so the two agree.
 *
 * No `$lib` import: the mock API reads it too.
 */

export const MAX_SPLIT_PARTS = 10;

// `categories.AMOUNT_RE` on the server: ASCII digits, at most two places.
const SHARE_RE = /^[0-9]{1,12}(?:\.[0-9]{1,2})?$/;

export type SplitShareKind = 'percent' | 'amount' | 'rest';

export interface SplitPartForm {
  kind: SplitShareKind;
  /** The share as typed; '' for the rest. */
  value: string;
  category_id: number | null;
  tags: string[];
  skip_ledgers: string[];
}

export function emptyPart(kind: SplitShareKind = 'percent', value = ''): SplitPartForm {
  return { kind, value, category_id: null, tags: [], skip_ledgers: [] };
}

/** A new split: one part to fill in and the rest. */
export function newSplit(): SplitPartForm[] {
  return [emptyPart(), emptyPart('rest')];
}

/** "Business share": `percent` of it tagged `tag`, the rest booked as the row is. */
export function businessShare(tag: string, percent = ''): SplitPartForm[] {
  return [{ ...emptyPart('percent', percent), tags: [tag] }, emptyPart('rest')];
}

export function partsToForm(parts: readonly SplitPart[]): SplitPartForm[] {
  return parts.map((part) => {
    const kind: SplitShareKind = part.rest
      ? 'rest'
      : part.percent !== undefined
        ? 'percent'
        : 'amount';
    return {
      kind,
      value: kind === 'rest' ? '' : ((kind === 'percent' ? part.percent : part.amount) ?? ''),
      category_id: part.category_id ?? null,
      tags: [...(part.tags ?? [])],
      skip_ledgers: [...(part.skip_ledgers ?? [])],
    };
  });
}

/** What the form sends, in the server's stored shape; values are sent as typed, trimmed. */
export function formToParts(form: readonly SplitPartForm[]): SplitPart[] {
  return form.map((p) => {
    const part: SplitPart =
      p.kind === 'rest'
        ? { rest: true }
        : p.kind === 'percent'
          ? { percent: p.value.trim() }
          : { amount: p.value.trim() };
    if (p.category_id !== null) part.category_id = p.category_id;
    if (p.tags.length > 0) part.tags = [...p.tags];
    if (p.skip_ledgers.length > 0) part.skip_ledgers = [...p.skip_ledgers].sort();
    return part;
  });
}

/** A share or an amount in hundredths, or null for text the server would refuse. */
export function hundredths(text: string): number | null {
  const value = text.trim().replace(/^-/, '');
  if (!SHARE_RE.test(value)) return null;
  const [whole, fraction = ''] = value.split('.');
  return Number(whole) * 100 + Number(fraction.padEnd(2, '0'));
}

/**
 * Each part's share of `amount` in unsigned cents, in order: null while any
 * share is incomplete. The rest's is negative when the other parts take more
 * than the whole, which the server refuses (`SplitUnfit`).
 */
export function shareCents(form: readonly SplitPartForm[], amount: string): number[] | null {
  const total = hundredths(amount);
  if (total === null) return null;
  const cents: number[] = [];
  let taken = 0;
  for (const part of form) {
    if (part.kind === 'rest') {
      cents.push(0);
      continue;
    }
    const share = hundredths(part.value);
    if (share === null || share === 0) return null;
    const value = part.kind === 'amount' ? share : Math.floor((total * share) / 10000);
    cents.push(value);
    taken += value;
  }
  return cents.map((value, i) => (form[i].kind === 'rest' ? total - taken : value));
}

/** What the rest takes of `amount`, as `shareCents` gives it; null without a rest part. */
export function restCents(form: readonly SplitPartForm[], amount: string): number | null {
  const cents = shareCents(form, amount);
  const at = form.findIndex((p) => p.kind === 'rest');
  return cents === null || at === -1 ? null : cents[at];
}

/** Cents as the amounts read, `40.00`. */
export function formatCents(cents: number): string {
  const sign = cents < 0 ? '-' : '';
  const abs = Math.abs(cents);
  return `${sign}${Math.floor(abs / 100)}.${String(abs % 100).padStart(2, '0')}`;
}

/** An amount as the amounts read, unsigned: `-80` is `80.00`. */
export function unsignedAmount(amount: string): string {
  const cents = hundredths(amount);
  return cents === null ? amount.replace(/^-/, '') : formatCents(cents);
}

/** `splits[2].percent` as the part's index and the key after it (`''` for the part itself). */
export function splitFieldPath(
  field: string,
  prefix = 'splits',
): { index: number; key: string } | null {
  if (!field.startsWith(`${prefix}[`)) return null;
  const match = /^\[(\d+)\](?:\.(.*))?$/.exec(field.slice(prefix.length));
  if (!match) return null;
  return { index: Number(match[1]), key: match[2] ?? '' };
}

/**
 * The tag a "Business share" adds: the tax ledger's route tag, when the tax
 * ledger takes tagged transactions. Null otherwise, and the shortcut hides.
 */
export function taxLedgerTag(ledgers: readonly LedgerSettingsRow[]): string | null {
  const tax = ledgers.find((l) => l.tax_ledger && !l.archived_at);
  if (!tax || tax.takes !== 'tagged' || !tax.tag) return null;
  return tax.tag;
}
