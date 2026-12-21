import type { SelectOption } from '@minot/ui';
import {
  ApiError,
  type AccountRow,
  type Category,
  type CategoryKind,
  type Tag,
  type TagColor,
} from './api';

/**
 * Pure helpers for the Categories settings section.
 *
 * `accountComponent`, `suggestAccount` and `deriveFromAccount` are ports of
 * `transactions.account_component` and `core/categories.suggest_account` /
 * `derive_from_account`. The server stays authoritative: the suggestion is an
 * editable prefill and the import derives on the server, so a drift here
 * changes a placeholder or a preview line, never a stored value.
 */

export const KIND_OPTIONS: { value: CategoryKind; label: string }[] = [
  { value: 'expense', label: 'Expense' },
  { value: 'income', label: 'Income' },
  { value: 'transfer', label: 'Transfer' },
];

export const KIND_LABELS: Record<CategoryKind, string> = {
  expense: 'Expense',
  income: 'Income',
  transfer: 'Transfer',
};

/** The fixed `Badge` variants a tag may take, in `core/categories.TAG_COLORS` order. */
export const TAG_COLOR_OPTIONS: { value: TagColor; label: string }[] = [
  { value: 'neutral', label: 'Grey' },
  { value: 'danger', label: 'Red' },
  { value: 'warn', label: 'Amber' },
  { value: 'success', label: 'Green' },
  { value: 'info', label: 'Blue' },
  { value: 'partial', label: 'Purple' },
];

/** A tag's configured colour, by name as a rule or a ledger entry spells it; an unknown one is grey. */
export function tagColor(tags: readonly Pick<Tag, 'name' | 'color'>[], name: string): TagColor {
  const wanted = name.toLowerCase();
  return tags.find((t) => t.name === wanted)?.color ?? 'neutral';
}

const LABEL_SEPARATOR = ' › ';
const KIND_ROOTS: Partial<Record<CategoryKind, string>> = { expense: 'Expenses', income: 'Income' };

/** One account component from free text: letters, digits and dashes, capital first. */
export function accountComponent(name: string): string {
  const slug = name.replace(/[^\p{L}\p{N}-]/gu, '').replace(/^-+/, '');
  if (!slug) return 'Unknown';
  const first = slug[0];
  const isUpperOrDigit = (c: string) => /\p{Lu}|\p{N}/u.test(c);
  if (isUpperOrDigit(first)) return slug;
  const raised = first.toUpperCase() + slug.slice(1);
  if (isUpperOrDigit(raised[0])) return raised;
  return 'X' + slug;
}

/** `Expenses:{Group}:{Name}` or `Income:…`; null for a transfer or an empty name. */
export function suggestAccount(kind: CategoryKind, group: string, name: string): string | null {
  const root = KIND_ROOTS[kind];
  if (!root) return null;
  const components = [root];
  if (group.trim()) components.push(accountComponent(group.trim()));
  for (const segment of name.split(LABEL_SEPARATOR.trim())) {
    if (segment.trim()) components.push(accountComponent(segment.trim()));
  }
  return components.length > 1 ? components.join(':') : null;
}

/** `{group, name, kind}` for a category booking to `account`, as an import derives it. */
export function deriveFromAccount(account: string): {
  group: string;
  name: string;
  kind: CategoryKind;
} {
  const parts = account.split(':');
  const kind: CategoryKind =
    parts[0] === 'Expenses' ? 'expense' : parts[0] === 'Income' ? 'income' : 'transfer';
  if (parts.length <= 2) return { group: '', name: parts[1] ?? '', kind };
  return { group: parts[1], name: parts.slice(2).join(LABEL_SEPARATOR), kind };
}

export function categoryLabel(group: string, name: string): string {
  return group ? `${group}${LABEL_SEPARATOR}${name}` : name;
}

export interface CategoryGroup {
  /** '' for the top-level categories. */
  group: string;
  categories: Category[];
}

/**
 * Categories under their group, groups in the store's order (top level first,
 * then case-insensitively by name) and each group's rows in the order given.
 */
export function groupCategories(categories: Category[]): CategoryGroup[] {
  const byKey = new Map<string, CategoryGroup>();
  for (const category of categories) {
    const key = category.group_name.toLowerCase();
    let entry = byKey.get(key);
    if (!entry) {
      entry = { group: category.group_name, categories: [] };
      byKey.set(key, entry);
    }
    entry.categories.push(category);
  }
  return [...byKey.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([, entry]) => entry);
}

/** Every group name in use, once each, for the form's group suggestions. */
export function groupNames(categories: Category[]): string[] {
  const seen = new Map<string, string>();
  for (const c of categories) {
    if (c.group_name && !seen.has(c.group_name.toLowerCase())) {
      seen.set(c.group_name.toLowerCase(), c.group_name);
    }
  }
  return [...seen.values()].sort((a, b) => a.localeCompare(b));
}

/**
 * The ledger accounts an import can offer: open `Expenses:*` and `Income:*`
 * accounts no category books to, by default or in any ledger.
 *
 * `rows` is `GET /accounts?ledger=` with no year, which lists every opened
 * account (posted to or not). The server skips an account a category already
 * uses as its default; this also leaves out one used as a per-ledger account,
 * since importing it would give that account two categories.
 */
export function importCandidates(rows: AccountRow[], categories: Category[]): string[] {
  const used = new Set<string>();
  for (const c of categories) {
    used.add(c.account);
    for (const account of Object.values(c.ledger_accounts)) used.add(account);
  }
  const out = new Set<string>();
  for (const row of rows) {
    const account = row.account;
    if (!/^(Expenses|Income):/.test(account)) continue;
    if (!used.has(account)) out.add(account);
  }
  return [...out].sort((a, b) => a.localeCompare(b));
}

/** The category picker's "New category…" option, which opens the category form. */
export const NEW_CATEGORY = '\u0000new';

/**
 * The category picker's options, shared by the rule editor and the classify
 * dialog: "No category", the unarchived categories of `kind` (any kind when
 * empty) by label with their account as the description, then "New category…".
 * The selected category stays offered when archived or of another kind, and
 * an id no category has is shown as missing rather than dropped.
 */
export function categorySelectOptions(
  categories: Category[],
  opts: { selectedId: number | null; kind?: '' | CategoryKind; noneLabel?: string },
): SelectOption[] {
  const kind = opts.kind ?? '';
  const offered: SelectOption[] = categories
    .filter((c) => c.id === opts.selectedId || (!c.archived && (!kind || c.kind === kind)))
    .map((c) => ({ value: String(c.id), label: c.label, description: c.account }));
  if (opts.selectedId !== null && !categories.some((c) => c.id === opts.selectedId)) {
    offered.unshift({ value: String(opts.selectedId), label: 'missing category' });
  }
  return [
    { value: '', label: opts.noneLabel ?? 'No category' },
    ...offered,
    { value: NEW_CATEGORY, label: 'New category…' },
  ];
}

/**
 * `categorySelectOptions` as text for the searchable picker, whose
 * `AutocompleteInput` takes strings only. Each option's text maps back to its
 * value; a label two categories share takes its account in brackets, so the
 * text still names one category.
 */
export interface CategoryChoices {
  labels: string[];
  valueOf: Map<string, string>;
  accountOf: Map<string, string>;
}

export function categoryChoices(
  categories: Category[],
  opts: { selectedId: number | null; kind?: '' | CategoryKind; noneLabel?: string },
): CategoryChoices {
  const options = categorySelectOptions(categories, opts);
  const uses = new Map<string, number>();
  for (const o of options) uses.set(o.label, (uses.get(o.label) ?? 0) + 1);
  const labels: string[] = [];
  const valueOf = new Map<string, string>();
  const accountOf = new Map<string, string>();
  for (const o of options) {
    const shared = (uses.get(o.label) ?? 0) > 1 && o.description;
    const text = shared ? `${o.label} (${o.description})` : o.label;
    labels.push(text);
    valueOf.set(text, o.value);
    if (o.description) accountOf.set(text, o.description);
  }
  return { labels, valueOf, accountOf };
}

/**
 * The picker's suggestions for what is typed: every word must appear in the
 * label or the account, so "food groc" finds "Food › Groceries" and
 * "expenses:soft" finds a category by its account. "New category…" is always
 * last. The whole list shows while the field is empty or still holds the
 * selected category's text, so opening the menu on a filled field browses
 * rather than showing that one category.
 */
export function filterCategoryChoices(
  choices: CategoryChoices,
  query: string,
  selectedText: string,
): string[] {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0 || query === selectedText) return choices.labels;
  const found: string[] = [];
  let create: string | null = null;
  for (const text of choices.labels) {
    if (choices.valueOf.get(text) === NEW_CATEGORY) {
      create = text;
      continue;
    }
    const haystack = `${text} ${choices.accountOf.get(text) ?? ''}`.toLowerCase();
    if (words.every((w) => haystack.includes(w))) found.push(text);
  }
  return create === null ? found : [...found, create];
}

/** Ledger pickers: the configured names, as configured. */
export function ledgerOptions(ledgers: string[]): SelectOption[] {
  return ledgers.map((name) => ({ value: name, label: name }));
}

/**
 * A server refusal that names the field it is about, or null.
 *
 * Only a 400 counts: a 409 also carries a message, but it is about the record
 * as a whole (a rule uses it), not about one input.
 */
export function fieldError(e: unknown): { field: string; message: string } | null {
  if (!(e instanceof ApiError) || e.status !== 400) return null;
  const field = e.payload?.field;
  if (typeof field !== 'string' || !field) return null;
  return { field, message: e.message };
}

/** "3 rules", "1 rule". */
export function ruleCount(n: number): string {
  return `${n} ${n === 1 ? 'rule' : 'rules'}`;
}
