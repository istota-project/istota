import type {
  BookingReason,
  BookingState,
  ImportedBooking,
  ImportedTransaction,
  ResetPreviewLedger,
  ReviewFlag,
  SourceChangeReason,
  TransactionRule,
} from './api';
import { DEFAULT_PRIORITY } from './rules';

/**
 * A review group is a flag, except `replaced`: the possible duplicates that
 * are a transaction Monarch re-created under a new id, which are decided
 * differently (use the new one, or keep both).
 */
export type ReviewGroupKey = ReviewFlag | 'replaced';

/**
 * The review queue's groups, in the order the page shows them. A row carrying
 * several flags is listed once, under the first group here that it reaches,
 * so a held row the classifier also tagged reads as held.
 */
export const REVIEW_GROUPS: { key: ReviewGroupKey; title: string; note: string }[] = [
  {
    key: 'possible_duplicate',
    title: 'Possible duplicates',
    note: 'These may be a transaction already booked. They are booked nowhere until you decide.',
  },
  {
    key: 'replaced',
    title: 'Replaced by Monarch',
    note: 'Monarch re-created these under a new id. Use the new one to remove the old, or keep both. Neither books twice in the meantime.',
  },
  {
    key: 'unmapped_account',
    title: 'Unmapped account',
    note: 'These came from a Monarch account no import account maps yet. They are stored and booked nowhere until you map the account.',
  },
  {
    key: 'source_changed',
    title: 'Changed in Monarch',
    note: 'Monarch changed these after they were imported, and the change needs you. Accept once you have dealt with it.',
  },
  {
    key: 'source_missing',
    title: 'Missing from Monarch',
    note: 'Monarch no longer returns these. Remove one to take its entries out, or keep it. A transaction split in Monarch shows here as its parent, and its parts as new transactions, so remove the parent.',
  },
  {
    key: 'held',
    title: 'Held for a ledger',
    note: 'These wait before booking into a ledger, or are in one it would not take them into now. Book into books or keeps them there; Leave out takes them out of it for good.',
  },
  {
    key: 'model_unsure',
    title: 'Classifier unsure',
    note: 'The classifier was not confident, so the category stayed as it was.',
  },
  {
    key: 'uncategorized',
    title: 'Uncategorized',
    note: 'Booked to the uncategorized account. A rule saves doing this again.',
  },
  {
    key: 'model',
    title: 'Classified by the classifier',
    note: "Booked with the classifier's answer. Accept confirms it.",
  },
  {
    key: 'diverged',
    title: 'Edited in the ledger',
    note: 'An entry was changed or removed by hand in a ledger, so Istota leaves it alone. Each row says what it booked and what the ledger holds now. Accept keeps the edit. Reset the ledger entry books it again from the category and tags shown here, which describe the transaction, not the edited entry, and shows what it would write first.',
  },
];

/** A possible duplicate that is a row Monarch re-created under a new id. */
export function isReplacement(row: ImportedTransaction): boolean {
  return (
    row.review_detail?.possible_duplicate?.kind === 'replaced' ||
    row.duplicate_of?.kind === 'replaced'
  );
}

export function reviewGroupOf(row: ImportedTransaction): ReviewGroupKey | null {
  const duplicate = row.review_flags.includes('possible_duplicate');
  for (const group of REVIEW_GROUPS) {
    if (group.key === 'replaced') {
      if (duplicate && isReplacement(row)) return 'replaced';
    } else if (group.key === 'possible_duplicate') {
      if (duplicate && !isReplacement(row)) return 'possible_duplicate';
    } else if (row.review_flags.includes(group.key)) {
      return group.key;
    }
  }
  return null;
}

export interface ReviewGroup {
  key: ReviewGroupKey;
  title: string;
  note: string;
  rows: ImportedTransaction[];
}

/** The non-empty groups, each row once, rows in the order given. */
export function groupReviewRows(rows: ImportedTransaction[]): ReviewGroup[] {
  const groups: ReviewGroup[] = REVIEW_GROUPS.map((g) => ({ ...g, rows: [] }));
  for (const row of rows) {
    const key = reviewGroupOf(row);
    if (!key) continue;
    groups.find((g) => g.key === key)!.rows.push(row);
  }
  return groups.filter((g) => g.rows.length > 0);
}

/**
 * Groups whose rows can be accepted together. A duplicate or a replacement
 * is decided one at a time, and accepting a row on an unmapped account
 * changes nothing until the account is mapped.
 */
export const SELECTABLE_GROUPS: ReviewGroupKey[] = REVIEW_GROUPS.map((g) => g.key).filter(
  (key) => !['possible_duplicate', 'replaced', 'unmapped_account'].includes(key),
);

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
 * The bookings that wait on the user for a ledger: held ones, and booked
 * ones carrying a reason, which are in the ledger though it would not take
 * them now (booked before its cutover, or near an old Monarch entry).
 */
export function heldBookings(row: ImportedTransaction): ImportedBooking[] {
  return row.bookings.filter(
    (b) => b.state === 'held' || (b.state === 'booked' && b.reason !== ''),
  );
}

/** The account as a person reads it: its label, else the source's name for it, else its id. */
export function accountName(row: ImportedTransaction): string {
  return row.account_label || row.source_account_name || row.source_account;
}

/** Why a booking waits, in a few words that finish "Held for <ledger>: …". */
export function heldReasonText(reason: BookingReason, ledger: string): string {
  switch (reason) {
    case 'before_books_from':
      return `dated just before ${ledger}'s cutover`;
    case 'possible_legacy_duplicate':
      return `may already be in ${ledger}`;
    case 'model_tag':
      return 'proposed by the classifier';
    default:
      return 'waiting for you';
  }
}

/** Why a booked entry is flagged, in a few words that finish "Booked in <ledger>, though …". */
function bookedReasonText(reason: BookingReason, ledger: string): string {
  switch (reason) {
    case 'before_books_from':
      return `dated before ${ledger}'s cutover`;
    case 'possible_legacy_duplicate':
      return 'the old Monarch sync may have booked it there already';
    case 'model_tag':
      return 'only the classifier sent it there';
    default:
      return 'it needs a look';
  }
}

/** The line under a row for one of its `heldBookings`. */
export function heldLine(booking: ImportedBooking): string {
  if (booking.state === 'booked') {
    return `Booked in ${booking.ledger}, though ${bookedReasonText(booking.reason, booking.ledger)}.`;
  }
  return `Held for ${booking.ledger}: ${heldReasonText(booking.reason, booking.ledger)}.`;
}

function joinAccounts(accounts: string[]): string {
  return accounts.join(' and ');
}

function storedAccounts(booking: {
  posting_account: string | null;
  contra_account: string | null;
}): string[] {
  return [booking.posting_account, booking.contra_account].filter((a): a is string => !!a);
}

/**
 * The line under a row for one diverged booking: what Istota booked beside
 * what the ledger holds now, naming only the accounts that differ.
 */
export function divergedLine(booking: ImportedBooking): string {
  const view = booking.in_ledger;
  const stored = storedAccounts(booking);
  if (view?.status === 'missing') {
    return `Removed from ${booking.ledger} by hand; it was booked to ${joinAccounts(stored)}.`;
  }
  if (view?.status !== 'present') return `Edited in ${booking.ledger} by hand.`;
  const was = stored.filter((a) => !view.accounts.includes(a));
  const now = view.accounts.filter((a) => !stored.includes(a));
  if (was.length === 0 && now.length === 0) {
    return `Edited in ${booking.ledger}, on the accounts it was booked to.`;
  }
  if (was.length === 0)
    return `Edited in ${booking.ledger}: the ledger now also has ${joinAccounts(now)}.`;
  if (now.length === 0)
    return `Edited in ${booking.ledger}: the ledger no longer has ${joinAccounts(was)}.`;
  return `Edited in ${booking.ledger}: booked to ${joinAccounts(was)}, the ledger now has ${joinAccounts(now)}.`;
}

/** What Reset would do in one ledger, as one sentence for its confirmation. */
export function resetLine(item: ResetPreviewLedger): string {
  const { ledger } = item;
  const writes = storedAccounts(item);
  switch (item.action) {
    case 'replace': {
      const replaced = item.in_ledger.accounts.filter((a) => !writes.includes(a));
      const same =
        replaced.length === 0 && writes.every((a) => item.in_ledger.accounts.includes(a));
      const tail = same
        ? 'the accounts it has now'
        : replaced.length > 0
          ? `replacing ${joinAccounts(replaced)}`
          : `where it has ${joinAccounts(item.in_ledger.accounts)}`;
      return `${ledger}: rewrites the entry to ${joinAccounts(writes)}, ${tail}.`;
    }
    case 'remove':
      return `${ledger}: removes the entry, since the transaction no longer books into ${ledger}.`;
    case 'book':
      return `${ledger}: books it again under a new id, to ${joinAccounts(writes)}.`;
    case 'legacy':
      return `${ledger}: writes nothing, since the old Monarch sync already booked it there.`;
    case 'held':
    case 'excluded':
      return `${ledger}: writes nothing, since ${ledger} would not take it now (${heldReasonText(item.reason as BookingReason, ledger)}).`;
  }
  switch (item.reason) {
    case 'no_contra':
      return `${ledger}: writes nothing; there is no contra account to book it against.`;
    case 'gone':
      return `${ledger}: writes nothing; the entry is gone and the transaction no longer books there.`;
    case 'ambiguous':
      return `${ledger}: writes nothing; more than one entry carries its id, so fix it there by hand.`;
    case 'unreadable':
      return `${ledger}: could not be read, so Reset would fail there.`;
    default:
      return `${ledger}: writes nothing while the transaction waits on another decision.`;
  }
}

/** Only the classifier's hold is released by Accept; the others need Book into. */
export function acceptBooks(booking: ImportedBooking): boolean {
  return booking.reason === 'model_tag' || booking.reason === '';
}

/**
 * The ledgers the given rows are held for, each with the ids held there:
 * what the bulk Book into and Leave out act on.
 */
export function heldLedgers(rows: ImportedTransaction[]): { ledger: string; ids: number[] }[] {
  const byLedger = new Map<string, number[]>();
  for (const row of rows) {
    for (const b of heldBookings(row)) {
      const ids = byLedger.get(b.ledger) ?? [];
      ids.push(row.id);
      byLedger.set(b.ledger, ids);
    }
  }
  return [...byLedger.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([ledger, ids]) => ({ ledger, ids }));
}

const CHANGED_FIELD_LABELS: Record<string, string> = {
  txn_date: 'Date',
  amount: 'Amount',
  description: 'Description',
  src_payee: 'Merchant',
  src_category: 'Category',
  src_notes: 'Notes',
  src_tags_json: 'Tags',
  source_account: 'Account',
};

function changedValue(field: string, value: string | null): string {
  if (field === 'src_tags_json') {
    try {
      const tags = JSON.parse(value ?? '[]');
      if (Array.isArray(tags)) return tags.length > 0 ? tags.join(', ') : 'none';
    } catch {
      // Not JSON: shown as it came.
    }
  }
  return value === null || value === '' ? 'none' : value;
}

/** Each field Monarch changed, as "Amount: -12.50 → -14.00". */
export function sourceChangeLines(row: ImportedTransaction): string[] {
  const changes = row.review_detail?.source_changed?.changes ?? {};
  return Object.entries(changes).map(([field, change]) => {
    const label = CHANGED_FIELD_LABELS[field] ?? field;
    return `${label}: ${changedValue(field, change.old)} → ${changedValue(field, change.new)}`;
  });
}

function reasonText(reason: SourceChangeReason): string {
  switch (reason.reason) {
    case 'user_classified':
      return 'You had classified it, so your classification stays.';
    case 'diverged_entry':
      return `The ${reason.ledger} entry was edited by hand, so it was left as it is; correct it there.`;
    case 'legacy_entry':
      return `Booked by the old Monarch sync; correct ${reason.ledger} by hand.`;
  }
}

/** Why a change from Monarch was left to the user, one sentence per reason. */
export function sourceChangeReasons(row: ImportedTransaction): string[] {
  return (row.review_detail?.source_changed?.reasons ?? []).map(reasonText);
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
    hint: false,
    conditions: [{ field: 'description', op: 'contains', value: keyword }],
    actions,
    created_at: '',
    updated_at: '',
  };
}
