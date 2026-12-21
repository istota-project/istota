import type {
  BookingReason,
  BookingState,
  Category,
  ImportedBooking,
  ImportedTransaction,
  LedgerEntryDifference,
  ResetPreviewLedger,
  ReviewFlag,
  RuleAction,
  RuleCondition,
  SourceChangeReason,
  TransactionRule,
} from './api';
import { DEFAULT_PRIORITY, MIN_PRIORITY } from './rules';
import { unsignedAmount } from './splits';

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
    key: 'split_unfit',
    title: 'Split does not fit',
    note: 'The fixed amounts in these splits add up to more than the transaction, so nothing new is booked for them and their entries stay as they were. Change or remove the split, or change the rule that set it.',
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
    note: 'These wait before booking into a ledger, or are in one it would not take them into now. Accept books or keeps them there; Leave out takes them out of it for good.',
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
 * changes nothing until the account is mapped, as accepting a split that does
 * not fit changes nothing until the split does.
 */
export const SELECTABLE_GROUPS: ReviewGroupKey[] = REVIEW_GROUPS.map((g) => g.key).filter(
  (key) => !['possible_duplicate', 'replaced', 'unmapped_account', 'split_unfit'].includes(key),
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

/** Why a row's split waits: what its fixed parts take against the whole, or null. */
export function splitUnfitLine(row: ImportedTransaction): string | null {
  const detail = row.review_detail?.split_unfit;
  if (!detail) return null;
  return `The split's shares take ${unsignedAmount(detail.fixed)} of a ${unsignedAmount(detail.total)} transaction.`;
}

/**
 * How much of a split row one ledger books, when that is less than the whole
 * (`business: 40.00 of 80.00`). Null for a ledger that books the whole
 * amount, and for a row booked whole: the full entries are in the Classify
 * dialog's preview, and account names in a list cell wrap mid-word.
 */
export function splitShareLine(row: ImportedTransaction, booking: ImportedBooking): string | null {
  if (!booking.postings || booking.postings.length === 0 || !booking.amount) return null;
  const whole = unsignedAmount(row.amount);
  const share = unsignedAmount(booking.amount);
  if (share === whole) return null;
  return `${booking.ledger}: ${share} of ${whole}`;
}

/** Where a row's category lists its transactions: a ledger account and a year. */
export interface CategoryLink {
  ledger: string;
  account: string;
  year: number;
}

/**
 * The ledger account a row's category books to, for a link to its other
 * transactions that year. The account a booking actually wrote is the
 * truth, the household ledger's first; a hand-edited entry is not followed,
 * since it may no longer be the category. With nothing booked, the
 * category's own account in the household ledger. Null for a row with no
 * category or left out.
 */
export function categoryLink(
  row: ImportedTransaction,
  categories: Pick<Category, 'id' | 'account' | 'ledger_accounts'>[],
  household: string,
): CategoryLink | null {
  if (row.skip || row.category_id === null) return null;
  const year = Number(row.date.slice(0, 4));
  const booked = row.bookings.filter((b) => b.state === 'booked' && b.posting_account);
  const pick = booked.find((b) => b.ledger === household) ?? booked[0];
  if (pick?.posting_account) return { ledger: pick.ledger, account: pick.posting_account, year };
  if (!household) return null;
  const category = categories.find((c) => c.id === row.category_id);
  if (!category) return null;
  const account = category.ledger_accounts[household.toLowerCase()] ?? category.account;
  return account ? { ledger: household, account, year } : null;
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
    case 'currency_not_allowed':
      return `in a currency ${ledger} does not take`;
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
    case 'currency_not_allowed':
      return `${ledger} no longer takes its currency`;
    default:
      return 'it needs a look';
  }
}

/**
 * A currency hold with its detail: which account's `open` leaves the row's
 * currency out, or the missing `commodity` directive, and what fixing it
 * takes. Null without the detail.
 */
function currencyHoldText(booking: ImportedBooking, row?: ImportedTransaction): string | null {
  if (booking.reason !== 'currency_not_allowed') return null;
  const refusal = row?.review_detail?.currency_not_allowed?.[booking.ledger];
  if (!refusal) return null;
  if ('directive' in refusal) {
    const missing = `the ledger has no commodity directive for ${refusal.currency}`;
    if (booking.state === 'booked') {
      return `${missing}, which its check_commodity plugin now requires`;
    }
    return `${missing}, which its check_commodity plugin requires. Add commodity ${refusal.currency} to it, then Accept books it`;
  }
  const allowed = refusal.allowed.join(', ');
  if (booking.state === 'booked') {
    return `${refusal.account} is now opened for ${allowed} only and the row is in ${refusal.currency}`;
  }
  return `${refusal.account} is opened for ${allowed} only and the row is in ${refusal.currency}. Add ${refusal.currency} to its open directive, then Accept books it`;
}

/** The line under a row for one of its `heldBookings`. */
export function heldLine(booking: ImportedBooking, row?: ImportedTransaction): string {
  const currency = currencyHoldText(booking, row);
  if (booking.state === 'booked') {
    const why = currency ?? bookedReasonText(booking.reason, booking.ledger);
    return `Booked in ${booking.ledger}, though ${why}.`;
  }
  return `Held for ${booking.ledger}: ${currency ?? heldReasonText(booking.reason, booking.ledger)}.`;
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
  const header = (view.differs ?? []).map(differenceText);
  const was = stored.filter((a) => !view.accounts.includes(a));
  const now = view.accounts.filter((a) => !stored.includes(a));
  let accounts: string;
  if (was.length === 0 && now.length === 0) {
    if (header.length > 0) return `Edited in ${booking.ledger}: ${header.join('; ')}.`;
    return `Edited in ${booking.ledger}, on the accounts it was booked to.`;
  }
  if (was.length === 0) accounts = `the ledger now also has ${joinAccounts(now)}`;
  else if (now.length === 0) accounts = `the ledger no longer has ${joinAccounts(was)}`;
  else accounts = `booked to ${joinAccounts(was)}, the ledger now has ${joinAccounts(now)}`;
  return `Edited in ${booking.ledger}: ${[accounts, ...header].join('; ')}.`;
}

function tagList(tags: string[]): string {
  return tags.length === 0 ? 'no tags' : tags.map((t) => `#${t}`).join(' ');
}

/**
 * One header field where the ledger's entry and the transaction disagree.
 * The stored side is the transaction as classified now, which is what Reset
 * would write, not necessarily what was booked.
 */
function differenceText(difference: LedgerEntryDifference): string {
  if (difference.field === 'tags') {
    return `the ledger has ${tagList(difference.ledger)}, the transaction ${tagList(difference.stored)}`;
  }
  return `the ledger's ${difference.field} is "${difference.ledger}", the transaction's "${difference.stored}"`;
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

/**
 * Only the classifier's hold is released by the accept call; the others need
 * a book-into, which the page's Accept sends first (`heldLedgers`).
 */
export function acceptBooks(booking: ImportedBooking): boolean {
  return booking.reason === 'model_tag' || booking.reason === '';
}

/**
 * The ledgers the given rows are held for, each with the ids held there:
 * what the bulk Leave out acts on. `beyond_accept` keeps only the holds
 * Accept does not release, which Accept books into first, so the one Accept
 * books a row where its held line says it goes.
 */
export function heldLedgers(
  rows: ImportedTransaction[],
  which: 'all' | 'beyond_accept' = 'all',
): { ledger: string; ids: number[] }[] {
  const byLedger = new Map<string, number[]>();
  for (const row of rows) {
    for (const b of heldBookings(row)) {
      if (which === 'beyond_accept' && acceptBooks(b)) continue;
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
 * What a rule drawn from a row matches on. The source's payee when it is not
 * just the description again (Monarch's merchant, which a card statement such
 * as "POS PURCHASE 03/14 #4417" does not contain), else the model's keyword,
 * else the whole description.
 */
function draftCondition(row: ImportedTransaction): RuleCondition {
  // Untrimmed: `iexact` compares the stored value as it is.
  const srcPayee = row.src_payee ?? '';
  if (srcPayee.trim() && srcPayee.toLowerCase() !== row.description.toLowerCase()) {
    return { field: 'payee', op: 'iexact', value: srcPayee };
  }
  const keyword = (row.model?.keyword || row.description).trim();
  return { field: 'description', op: 'contains', value: keyword };
}

/**
 * A new rule drawn from a reviewed row, for "Always do this": `draftCondition`
 * as the match, and the row's payee, category, tags and split as what the
 * rule sets. The editor opens it, so nothing here is saved until the user
 * saves it.
 */
export function ruleDraftFromRow(row: ImportedTransaction): TransactionRule {
  const actions: TransactionRule['actions'] = [];
  const payee = row.payee ?? row.model?.payee ?? null;
  if (payee) actions.push({ type: 'rename', payee });
  if (row.category_id !== null) actions.push({ type: 'category', category_id: row.category_id });
  if (row.tags.length > 0) actions.push({ type: 'tags', add: [...row.tags] });
  if (row.splits && row.splits.length > 0) {
    actions.push({ type: 'split', parts: row.splits.map((p) => ({ ...p })) });
  }
  return {
    id: 0,
    name: '',
    source: row.source,
    priority: DEFAULT_PRIORITY,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [draftCondition(row)],
    actions,
    created_at: '',
    updated_at: '',
  };
}

export interface RuleProposal {
  mode: 'new' | 'edit';
  rule: TransactionRule;
  /** The rule that set the row's category, which a new rule is put ahead of. */
  decidedBy: TransactionRule | null;
  /** `decidedBy` still runs first: it is at the lowest priority already. */
  shadowed: boolean;
}

/**
 * The rule that set the row's category: classification fills each slot from
 * the first matching rule in (priority, id) order, so it is the first of the
 * row's hits that carries a category action. Read from the rules as they are
 * now, so a rule edited since the row was classified can be named wrongly; the
 * editor's preview is what the user checks.
 */
function categoryRule(row: ImportedTransaction, rules: TransactionRule[]): TransactionRule | null {
  const hits = rules
    .filter((r) => row.rule_ids.includes(r.id) && r.actions.some((a) => a.type === 'category'))
    .sort((a, b) => a.priority - b.priority || a.id - b.id);
  return hits[0] ?? null;
}

function sameMatch(a: TransactionRule, b: TransactionRule): boolean {
  return a.source === b.source && JSON.stringify(a.conditions) === JSON.stringify(b.conditions);
}

/**
 * The deciding rule's actions changed the way the row was: its category, its
 * rename where it already renames (a row's payee may be another rule's rename),
 * the row's tags added to what it tags, and the row's split in place of the
 * rule's.
 */
function mergedActions(rule: TransactionRule, draft: TransactionRule): RuleAction[] {
  const category = draft.actions.find((a) => a.type === 'category');
  const rename = draft.actions.find((a) => a.type === 'rename');
  const tags = draft.actions.find((a) => a.type === 'tags');
  const split = draft.actions.find((a) => a.type === 'split');
  const out: RuleAction[] = rule.actions.map((a) => {
    if (a.type === 'category' && category) return category;
    if (a.type === 'rename' && rename) return rename;
    if (a.type === 'split' && split) return split;
    if (a.type === 'tags' && tags?.type === 'tags') {
      return { type: 'tags', add: [...new Set([...a.add, ...tags.add])] };
    }
    return a;
  });
  if (category && !out.some((a) => a.type === 'category')) out.push(category);
  if (tags && !out.some((a) => a.type === 'tags')) out.push(tags);
  if (split && !out.some((a) => a.type === 'split')) out.push(split);
  return out;
}

/**
 * What "Always do this" opens for a row. A rule whose category another rule
 * set would lose to that rule (first fill wins), so: when the deciding rule
 * matches exactly as the draft would, edit it rather than add a second copy;
 * when it matches some other way (a category map, a wider keyword), put the new
 * rule just ahead of it rather than change what it does to every other row.
 * A deciding rule at the lowest priority leaves no room ahead: the new rule
 * goes in at that priority with `shadowed` set, and the caller says so.
 */
export function ruleProposal(row: ImportedTransaction, rules: TransactionRule[]): RuleProposal {
  const draft = ruleDraftFromRow(row);
  const decidedBy = categoryRule(row, rules);
  if (!decidedBy) return { mode: 'new', rule: draft, decidedBy: null, shadowed: false };
  if (sameMatch(decidedBy, draft)) {
    return {
      mode: 'edit',
      rule: { ...decidedBy, actions: mergedActions(decidedBy, draft) },
      decidedBy,
      shadowed: false,
    };
  }
  if (decidedBy.priority <= MIN_PRIORITY) {
    return { mode: 'new', rule: { ...draft, priority: MIN_PRIORITY }, decidedBy, shadowed: true };
  }
  return {
    mode: 'new',
    rule: { ...draft, priority: decidedBy.priority - 1 },
    decidedBy,
    shadowed: false,
  };
}
