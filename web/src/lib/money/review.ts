import type { BookingState, ImportedTransaction, ReviewFlag, TransactionRule } from './api';
import { DEFAULT_PRIORITY } from './rules';

/**
 * The review queue's groups, in the order the page shows them. A row carrying
 * several flags is listed once, under the first group here that it reaches,
 * so a held row the classifier also tagged reads as held.
 */
export const REVIEW_GROUPS: { flag: ReviewFlag; title: string; note: string }[] = [
  {
    flag: 'possible_duplicate',
    title: 'Possible duplicates',
    note: 'These may be a transaction already booked. They are booked nowhere until you decide.',
  },
  {
    flag: 'held',
    title: 'Held for a ledger',
    note: 'The classifier tagged these into a ledger that waits for you. Accept books them there.',
  },
  {
    flag: 'model_unsure',
    title: 'Classifier unsure',
    note: 'The classifier was not confident, so the category stayed as it was.',
  },
  {
    flag: 'uncategorized',
    title: 'Uncategorized',
    note: 'Booked to the uncategorized account. A rule saves doing this again.',
  },
  {
    flag: 'model',
    title: 'Classified by the classifier',
    note: "Booked with the classifier's answer. Accept confirms it.",
  },
  {
    flag: 'diverged',
    title: 'Edited in the ledger',
    note: 'An entry was changed or removed by hand in a ledger, so Istota leaves it alone.',
  },
];

export function reviewGroupOf(row: ImportedTransaction): ReviewFlag | null {
  for (const group of REVIEW_GROUPS) {
    if (row.review_flags.includes(group.flag)) return group.flag;
  }
  return null;
}

export interface ReviewGroup {
  flag: ReviewFlag;
  title: string;
  note: string;
  rows: ImportedTransaction[];
}

/** The non-empty groups, each row once, rows in the order given. */
export function groupReviewRows(rows: ImportedTransaction[]): ReviewGroup[] {
  const groups: ReviewGroup[] = REVIEW_GROUPS.map((g) => ({ ...g, rows: [] }));
  for (const row of rows) {
    const flag = reviewGroupOf(row);
    if (!flag) continue;
    groups.find((g) => g.flag === flag)!.rows.push(row);
  }
  return groups.filter((g) => g.rows.length > 0);
}

/** The classification as short labels, for the row's chips. */
export function classificationChips(row: ImportedTransaction): string[] {
  if (row.skip) return ['Not imported'];
  const chips: string[] = [];
  if (row.payee) chips.push(row.payee);
  chips.push(row.category_label ?? 'No category');
  for (const tag of row.tags) chips.push(`#${tag}`);
  return chips;
}

export function bookingLedgers(row: ImportedTransaction, state: BookingState): string[] {
  return row.bookings.filter((b) => b.state === state).map((b) => b.ledger);
}

/**
 * A new rule drawn from a reviewed row, for "Always do this": the model's
 * keyword (else the description) as the match, and the row's payee, category
 * and tags as what the rule sets. The editor opens it as a new rule, so
 * nothing here is saved until the user saves it.
 */
export function ruleDraftFromRow(row: ImportedTransaction): TransactionRule {
  const keyword = (row.model?.keyword || row.description).trim();
  const actions: TransactionRule['actions'] = [];
  const payee = row.payee ?? row.model?.payee ?? null;
  if (payee) actions.push({ type: 'rename', payee });
  if (row.category_id !== null) actions.push({ type: 'category', category_id: row.category_id });
  if (row.tags.length > 0) actions.push({ type: 'tags', add: [...row.tags] });
  return {
    id: 0,
    name: '',
    source: row.source,
    priority: DEFAULT_PRIORITY,
    enabled: true,
    origin: 'user',
    note: '',
    conditions: [{ field: 'description', op: 'contains', value: keyword }],
    actions,
    created_at: '',
    updated_at: '',
  };
}
