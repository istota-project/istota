import type { SelectOption } from '@minot/ui';
import type {
  AmountRange,
  BookSlot,
  Category,
  CategoryKind,
  LedgerRoutesView,
  RuleAction,
  RuleCondition,
  SplitPart,
  Tag,
  TagColor,
  TransactionRule,
  TransactionRuleInput,
} from './api';
import { tagColor } from './categories';
import { formToParts, partsToForm, type SplitPartForm } from './splits';

/**
 * Transaction rules v2 for the Transactions settings section: the vocabulary,
 * the one sentence a rule reads as, and the editor's form model.
 *
 * The vocabulary mirrors `core/rules.py` (`FIELDS_V2`, `OPS_BY_FIELD` and the
 * rest), which `GET /config/transaction-rules/vocabulary` also serves;
 * `rulesVocabulary.parity.test.ts` holds the two in step. The server
 * validates every rule, so a drift here changes what the editor offers,
 * never what is stored.
 */

export const STRING_OPS = ['exact', 'iexact', 'contains', 'starts_with'];
export const AMOUNT_OPS = ['eq', 'gt', 'gte', 'lt', 'lte', 'between'];
export const DIRECTIONS = ['debit', 'credit'];
export const ACTION_TYPES = ['skip', 'rename', 'category', 'notes', 'tags', 'book', 'split'];
export const BOOK_SLOTS: BookSlot[] = ['posting', 'contra'];

export const OPS_BY_FIELD: Record<string, string[]> = {
  description: STRING_OPS,
  payee: STRING_OPS,
  category: STRING_OPS,
  subcategory: STRING_OPS,
  type: ['exact', 'iexact'],
  account: STRING_OPS,
  notes: STRING_OPS,
  tag: STRING_OPS,
  amount: AMOUNT_OPS,
  direction: ['is'],
  ledger_account: STRING_OPS,
};

export const FIELDS = Object.keys(OPS_BY_FIELD);

export const FIELD_LABELS: Record<string, string> = {
  description: 'Description',
  payee: 'Payee',
  category: 'Source category',
  subcategory: 'Source subcategory',
  type: 'Source type',
  account: 'Account',
  notes: 'Notes',
  tag: 'Tag',
  amount: 'Amount',
  direction: 'Direction',
  ledger_account: 'Ledger account',
};

/** `exact` is the case-sensitive one; every other string op ignores case. */
export const OP_LABELS: Record<string, string> = {
  exact: 'is exactly',
  iexact: 'is',
  contains: 'contains',
  starts_with: 'starts with',
  eq: 'is',
  gt: 'over',
  gte: 'at least',
  lt: 'under',
  lte: 'at most',
  between: 'between',
  is: 'is',
};

/** Amount conditions compare the absolute value; the direction says which way it moved. */
export const DIRECTION_LABELS: Record<string, string> = {
  debit: 'expense',
  credit: 'income',
};

export const FIELD_OPTIONS: SelectOption[] = FIELDS.map((f) => ({
  value: f,
  label: FIELD_LABELS[f],
}));

export function opOptions(field: string): SelectOption[] {
  return (OPS_BY_FIELD[field] ?? STRING_OPS).map((op) => ({ value: op, label: OP_LABELS[op] }));
}

export const ORIGIN_OPTIONS: SelectOption[] = [
  { value: '', label: 'Any origin' },
  { value: 'user', label: 'User' },
  { value: 'seed', label: 'Seed' },
  { value: 'migrated', label: 'Migrated' },
];

/** A decimal with at most two places, the shape the server takes for an amount. */
const AMOUNT_RE = /^\d{1,12}(\.\d{1,2})?$/;

export function isAmount(value: string): boolean {
  return AMOUNT_RE.test(value.trim());
}

/** `$20`, `$19.99`, `$5.50`; anything that is not an amount as written. */
export function formatAmount(value: string): string {
  const text = value.trim();
  if (!AMOUNT_RE.test(text)) return text;
  const [whole, cents] = text.split('.');
  return cents === undefined ? `$${whole}` : `$${whole}.${cents.padEnd(2, '0')}`;
}

/**
 * The ledger a `ledger_account` condition reads: the route taking everything,
 * or the first ledger when nothing routes (`intake.household_ledger`).
 */
export function householdLedger(view: LedgerRoutesView): string | null {
  const route = view.routes.find((r) => r.takes === 'all' && !r.archived_at && !r.missing);
  return route?.ledger ?? (view.default_route?.takes === 'all' ? view.default_route.ledger : null);
}

// -----------------------------------------------------------------------------
// The sentence a rule reads as
// -----------------------------------------------------------------------------

/**
 * One chip of a rule's sentence. `RuleChip` draws it; `text` is the same chip
 * as plain words, for search and for the sentence as a string.
 */
export interface RulePart {
  /** The words before the value: `Description contains`, `Payee`, `Post to`. */
  label: string;
  value: string;
  /**
   * How the value is set: `mono` for statement text and accounts, `tag` as a
   * tag, `prose` for words that wrap as a sentence does (a split's parts).
   */
  style: 'mono' | 'emphasis' | 'plain' | 'tag' | 'prose';
  /** A ledger an effect is limited to. */
  scope: string;
  /** A tag's colour. */
  color?: TagColor;
  tone?: 'warn' | 'danger';
  /** A badge after the chip: `archived category`. */
  note?: string;
  text: string;
}

export interface RuleDescription {
  conditions: RulePart[];
  actions: RulePart[];
  text: string;
}

type CategoryLookup = Category[] | ReadonlyMap<number, Category>;

function part(fields: Omit<RulePart, 'text' | 'scope'> & { scope?: string }): RulePart {
  const scope = fields.scope ?? '';
  const words = [fields.label, fields.value, scope ? `in ${scope}` : ''].filter(Boolean);
  return { ...fields, scope, text: words.join(' ') };
}

function asMap(categories: CategoryLookup): ReadonlyMap<number, Category> {
  return Array.isArray(categories) ? new Map(categories.map((c) => [c.id, c])) : categories;
}

export function describeCondition(condition: RuleCondition): RulePart {
  const fieldLabel = FIELD_LABELS[condition.field] ?? condition.field;
  const opLabel = OP_LABELS[condition.op] ?? condition.op;
  const label = `${fieldLabel} ${opLabel}`;
  const value = condition.value;
  if (condition.field === 'amount') {
    if (typeof value === 'object' && value !== null) {
      const range = value as AmountRange;
      return part({
        label,
        value: `${formatAmount(String(range.min))} and ${formatAmount(String(range.max))}`,
        style: 'plain',
      });
    }
    return part({ label, value: formatAmount(String(value)), style: 'plain' });
  }
  if (condition.field === 'direction') {
    const text = String(value);
    return part({ label, value: DIRECTION_LABELS[text] ?? text, style: 'plain' });
  }
  return part({ label, value: String(value ?? ''), style: 'mono' });
}

/** A share as words: `50%`, `$40.00`, `the rest`. */
function shareWords(part: SplitPart): string {
  if (part.rest) return 'the rest';
  if (part.percent !== undefined) return `${part.percent}%`;
  return formatAmount(String(part.amount ?? ''));
}

/** One part of a split as words: `50% tagged business`, `the rest to Food › Groceries`. */
export function describeSplitPart(part: SplitPart, categories: CategoryLookup): string {
  const words = [shareWords(part)];
  if (part.category_id !== undefined && part.category_id !== null) {
    const category = asMap(categories).get(part.category_id);
    words.push(category ? `to ${category.label}` : 'to a missing category');
  }
  if (part.tags && part.tags.length > 0) words.push(`tagged ${part.tags.join(' and ')}`);
  if (part.skip_ledgers && part.skip_ledgers.length > 0) {
    words.push(`kept out of ${part.skip_ledgers.join(' and ')}`);
  }
  return words.join(' ');
}

export function describeAction(
  action: RuleAction,
  categories: CategoryLookup,
  tags: Tag[] = [],
): RulePart[] {
  switch (action.type) {
    case 'rename':
      return [part({ label: 'Payee', value: action.payee, style: 'emphasis' })];
    case 'notes':
      return [part({ label: 'Notes', value: action.notes, style: 'emphasis' })];
    case 'category': {
      const category = asMap(categories).get(action.category_id);
      if (!category) {
        return [part({ label: '', value: 'missing category', style: 'plain', tone: 'danger' })];
      }
      if (category.archived) {
        return [
          part({
            label: '',
            value: category.label,
            style: 'plain',
            tone: 'warn',
            note: 'archived category',
          }),
        ];
      }
      return [part({ label: '', value: category.label, style: 'plain' })];
    }
    case 'tags':
      return (action.add ?? []).map((name) =>
        part({
          label: '',
          value: `#${name}`,
          style: 'tag',
          color: tagColor(tags, name),
        }),
      );
    case 'skip':
      return action.ledger
        ? [part({ label: 'Skip in', value: action.ledger, style: 'plain' })]
        : [part({ label: 'Skip', value: '', style: 'plain' })];
    case 'book':
      return [
        part({
          label: action.slot === 'contra' ? 'Contra' : 'Post to',
          value: action.account,
          style: 'mono',
          scope: action.ledger ?? '',
        }),
      ];
    case 'split': {
      const parts = Array.isArray(action.parts) ? action.parts : [];
      return [
        part({
          label: 'Split it:',
          value: parts.map((p) => describeSplitPart(p, categories)).join(', '),
          style: 'prose',
        }),
      ];
    }
    default: {
      const type = String((action as { type?: unknown }).type ?? 'unknown action');
      return [part({ label: type, value: '', style: 'plain', tone: 'warn' })];
    }
  }
}

/**
 * A rule as chips: its conditions, then its effects. The rule list, the
 * editor and the test card all render a rule through this, so a rule reads
 * the same everywhere.
 */
export function describeRule(
  rule: { conditions: RuleCondition[]; actions: RuleAction[] },
  categories: CategoryLookup,
  tags: Tag[] = [],
): RuleDescription {
  const lookup = asMap(categories);
  const conditions = (Array.isArray(rule.conditions) ? rule.conditions : []).map(describeCondition);
  const actions = (Array.isArray(rule.actions) ? rule.actions : []).flatMap((a) =>
    describeAction(a, lookup, tags),
  );
  const text = [conditions.map((p) => p.text).join(' · '), actions.map((p) => p.text).join(' · ')]
    .filter(Boolean)
    .join(' → ');
  return { conditions, actions, text };
}

/**
 * A classification slot as words: `category` is Category, `skip:business` is
 * Skip in business, `book::posting` is Posting account.
 */
export function slotLabel(slot: string | null): string {
  if (!slot) return 'Unknown action';
  const simple: Record<string, string> = {
    payee: 'Payee',
    category: 'Category',
    notes: 'Notes',
    tags: 'Tags',
    skip: 'Skip',
    split: 'Split',
  };
  if (simple[slot]) return simple[slot];
  if (slot.startsWith('skip:')) return `Skip in ${slot.slice('skip:'.length)}`;
  const book = /^book:([^:]*):(posting|contra)$/.exec(slot);
  if (book) {
    const what = book[2] === 'posting' ? 'Posting account' : 'Contra account';
    return book[1] ? `${what} in ${book[1]}` : what;
  }
  return slot;
}

// -----------------------------------------------------------------------------
// List helpers
// -----------------------------------------------------------------------------

/** Name, note and the rule's sentence, matched case-insensitively. */
export function matchesSearch(
  rule: TransactionRule,
  query: string,
  categories: CategoryLookup,
): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const haystack = [rule.name, rule.note, describeRule(rule, categories).text]
    .join('\n')
    .toLowerCase();
  return haystack.includes(q);
}

/** A rule that skips on a source tag: what a profile's exclude tags became. */
export function isTagSkip(rule: { conditions: RuleCondition[]; actions: RuleAction[] }): boolean {
  return (
    (rule.conditions ?? []).some((c) => c.field === 'tag') &&
    (rule.actions ?? []).some((a) => a.type === 'skip')
  );
}

/** Every ledger a rule's actions name, lowercased, once each. */
export function ledgersInRules(rules: { actions: RuleAction[] }[]): string[] {
  const seen = new Set<string>();
  for (const rule of rules) {
    for (const action of rule.actions ?? []) {
      if ((action.type === 'skip' || action.type === 'book') && action.ledger) {
        seen.add(action.ledger.toLowerCase());
      }
      if (action.type === 'split') {
        for (const part of action.parts ?? []) {
          for (const ledger of part.skip_ledgers ?? []) seen.add(ledger.toLowerCase());
        }
      }
    }
  }
  return [...seen].sort((a, b) => a.localeCompare(b));
}

// -----------------------------------------------------------------------------
// The editor's form
// -----------------------------------------------------------------------------
//
// Basic shows one `description` condition matched by `contains`, `starts_with`
// or `iexact` as the keyword (with `keywordOp`), and the
// rename, category and tags actions. Optional shows the amount, the direction,
// one account condition, every other condition as a row, the notes action,
// the split, the ledger effects and the rule's own fields. A condition or action neither
// tab can show is kept in `extraActions` or as a row, so opening a rule and
// saving it never drops part of it.

export type KeywordOp = 'contains' | 'starts_with' | 'iexact';

export const KEYWORD_OP_OPTIONS: { value: KeywordOp; label: string }[] = [
  { value: 'contains', label: 'Contains' },
  { value: 'starts_with', label: 'Starts with' },
  { value: 'iexact', label: 'Is exactly' },
];

function isKeywordOp(op: string): op is KeywordOp {
  return op === 'contains' || op === 'starts_with' || op === 'iexact';
}

export interface ConditionRow {
  field: string;
  op: string;
  value: string;
  min: string;
  max: string;
}

export type EffectKind = 'skip' | BookSlot;

export interface EffectRow {
  kind: EffectKind;
  /** '' is every ledger. */
  ledger: string;
  account: string;
}

export interface RuleForm {
  name: string;
  source: string;
  /** Text, so a half-typed number is held as typed. */
  priority: string;
  enabled: boolean;
  /** What the rule sets is a suggestion the classifier may replace. */
  hint: boolean;
  note: string;
  keyword: string;
  /** How the keyword matches the description: anywhere, at the start, or all of it. Case is ignored. */
  keywordOp: KeywordOp;
  rename: string;
  /** Filters the category picker; '' shows every kind. */
  kind: '' | CategoryKind;
  categoryId: number | null;
  tags: string[];
  notes: string;
  direction: '' | 'debit' | 'credit';
  amountOp: string;
  amountValue: string;
  amountMin: string;
  amountMax: string;
  accountOp: string;
  accountValue: string;
  more: ConditionRow[];
  effects: EffectRow[];
  /** The split action's parts; empty when the rule does not split. */
  split: SplitPartForm[];
  /** Actions of a type this editor has no field for, sent back as they came. */
  extraActions: RuleAction[];
}

export const DEFAULT_PRIORITY = 100;
/** `rules.MIN_PRIORITY`: the server refuses a priority below it. */
export const MIN_PRIORITY = 0;

export function emptyForm(): RuleForm {
  return {
    name: '',
    source: '',
    priority: String(DEFAULT_PRIORITY),
    enabled: true,
    hint: false,
    note: '',
    keyword: '',
    keywordOp: 'contains',
    rename: '',
    kind: '',
    categoryId: null,
    tags: [],
    notes: '',
    direction: '',
    amountOp: 'gt',
    amountValue: '',
    amountMin: '',
    amountMax: '',
    accountOp: 'iexact',
    accountValue: '',
    more: [],
    effects: [],
    split: [],
    extraActions: [],
  };
}

export function emptyConditionRow(): ConditionRow {
  return { field: 'payee', op: 'contains', value: '', min: '', max: '' };
}

function rowFromCondition(c: RuleCondition): ConditionRow {
  if (typeof c.value === 'object' && c.value !== null) {
    const range = c.value as AmountRange;
    return { field: c.field, op: c.op, value: '', min: String(range.min), max: String(range.max) };
  }
  return { field: c.field, op: c.op, value: String(c.value ?? ''), min: '', max: '' };
}

/** A stored ledger, lowercased by the server, in the spelling the configuration uses. */
function configuredSpelling(ledger: string, ledgers: string[]): string {
  return ledgers.find((l) => l.toLowerCase() === ledger.toLowerCase()) ?? ledger;
}

export function ruleToForm(
  rule: {
    name: string;
    source: string;
    priority: number;
    enabled: boolean;
    hint?: boolean;
    note: string;
    conditions: RuleCondition[];
    actions: RuleAction[];
  },
  categories: Category[],
  ledgers: string[],
): RuleForm {
  const form = emptyForm();
  form.name = rule.name ?? '';
  form.source = rule.source ?? '';
  form.priority = String(rule.priority ?? DEFAULT_PRIORITY);
  form.enabled = rule.enabled !== false;
  form.hint = rule.hint === true;
  form.note = rule.note ?? '';

  let keyword = false;
  let direction = false;
  let amount = false;
  let account = false;
  for (const c of Array.isArray(rule.conditions) ? rule.conditions : []) {
    const text = typeof c.value === 'string' ? c.value : null;
    if (!keyword && c.field === 'description' && isKeywordOp(c.op) && text !== null && text) {
      form.keyword = text;
      form.keywordOp = c.op;
      keyword = true;
    } else if (
      !direction &&
      c.field === 'direction' &&
      c.op === 'is' &&
      (text === 'debit' || text === 'credit')
    ) {
      form.direction = text;
      direction = true;
    } else if (!amount && c.field === 'amount' && AMOUNT_OPS.includes(c.op)) {
      const row = rowFromCondition(c);
      form.amountOp = c.op;
      form.amountValue = row.value;
      form.amountMin = row.min;
      form.amountMax = row.max;
      amount = true;
    } else if (
      !account &&
      c.field === 'account' &&
      STRING_OPS.includes(c.op) &&
      text !== null &&
      text
    ) {
      form.accountOp = c.op;
      form.accountValue = text;
      account = true;
    } else {
      form.more.push(rowFromCondition(c));
    }
  }

  for (const a of Array.isArray(rule.actions) ? rule.actions : []) {
    if (a.type === 'rename' && !form.rename) form.rename = a.payee;
    else if (a.type === 'category' && form.categoryId === null) form.categoryId = a.category_id;
    else if (a.type === 'tags' && form.tags.length === 0) form.tags = [...(a.add ?? [])];
    else if (a.type === 'notes' && !form.notes) form.notes = a.notes;
    else if (a.type === 'split' && form.split.length === 0 && Array.isArray(a.parts)) {
      form.split = partsToForm(a.parts);
    } else if (a.type === 'skip') {
      form.effects.push({
        kind: 'skip',
        ledger: configuredSpelling(a.ledger ?? '', ledgers),
        account: '',
      });
    } else if (a.type === 'book' && (a.slot === 'posting' || a.slot === 'contra')) {
      form.effects.push({
        kind: a.slot,
        ledger: configuredSpelling(a.ledger ?? '', ledgers),
        account: a.account,
      });
    } else form.extraActions.push(a);
  }

  const category = categories.find((c) => c.id === form.categoryId);
  if (category) form.kind = category.kind;
  return form;
}

function conditionFromRow(row: ConditionRow): RuleCondition {
  if (row.field === 'amount' && row.op === 'between') {
    return { field: row.field, op: row.op, value: { min: row.min.trim(), max: row.max.trim() } };
  }
  return { field: row.field, op: row.op, value: row.value };
}

export interface BuiltRule {
  input: TransactionRuleInput;
  /** For each condition sent, the form field it came from, so a refusal lands beside it. */
  conditionKeys: string[];
  actionKeys: string[];
}

export function formToRule(form: RuleForm): BuiltRule {
  const conditions: RuleCondition[] = [];
  const conditionKeys: string[] = [];
  const actions: RuleAction[] = [];
  const actionKeys: string[] = [];

  if (form.keyword.trim()) {
    conditions.push({ field: 'description', op: form.keywordOp, value: form.keyword });
    conditionKeys.push('keyword');
  }
  if (form.direction) {
    conditions.push({ field: 'direction', op: 'is', value: form.direction });
    conditionKeys.push('direction');
  }
  if (
    form.amountOp === 'between'
      ? form.amountMin.trim() || form.amountMax.trim()
      : form.amountValue.trim()
  ) {
    conditions.push(
      conditionFromRow({
        field: 'amount',
        op: form.amountOp,
        value: form.amountValue.trim(),
        min: form.amountMin,
        max: form.amountMax,
      }),
    );
    conditionKeys.push('amount');
  }
  if (form.accountValue.trim()) {
    conditions.push({ field: 'account', op: form.accountOp, value: form.accountValue });
    conditionKeys.push('account');
  }
  form.more.forEach((row, i) => {
    conditions.push(conditionFromRow(row));
    conditionKeys.push(`more.${i}`);
  });

  if (form.rename.trim()) {
    actions.push({ type: 'rename', payee: form.rename.trim() });
    actionKeys.push('rename');
  }
  if (form.categoryId !== null) {
    actions.push({ type: 'category', category_id: form.categoryId });
    actionKeys.push('category');
  }
  if (form.tags.length > 0) {
    actions.push({ type: 'tags', add: [...form.tags] });
    actionKeys.push('tags');
  }
  if (form.notes.trim()) {
    actions.push({ type: 'notes', notes: form.notes.trim() });
    actionKeys.push('notes');
  }
  if (form.split.length > 0) {
    actions.push({ type: 'split', parts: formToParts(form.split) });
    actionKeys.push('split');
  }
  form.effects.forEach((effect, i) => {
    actions.push(
      effect.kind === 'skip'
        ? { type: 'skip', ledger: effect.ledger }
        : {
            type: 'book',
            ledger: effect.ledger,
            slot: effect.kind,
            account: effect.account.trim(),
          },
    );
    actionKeys.push(`effect.${i}`);
  });
  form.extraActions.forEach((action, i) => {
    actions.push(action);
    actionKeys.push(`extra.${i}`);
  });

  const priority = /^-?\d+$/.test(form.priority.trim())
    ? Number.parseInt(form.priority.trim(), 10)
    : DEFAULT_PRIORITY;
  return {
    input: {
      name: form.name.trim(),
      source: form.source,
      priority,
      enabled: form.enabled,
      hint: form.hint,
      note: form.note.trim(),
      conditions,
      actions,
    },
    conditionKeys,
    actionKeys,
  };
}

export function isIntegerText(value: string): boolean {
  return /^-?\d+$/.test(value.trim());
}

/**
 * The form field a server refusal's `field` path names, or null when it names
 * the rule as a whole (`conditions`, a duplicate) or nothing the form holds.
 */
export function errorKey(
  path: string,
  conditionKeys: string[],
  actionKeys: string[],
): string | null {
  const m = /^(conditions|actions)\[(\d+)\]/.exec(path);
  if (m) {
    const keys = m[1] === 'conditions' ? conditionKeys : actionKeys;
    return keys[Number(m[2])] ?? null;
  }
  if (['name', 'source', 'priority', 'enabled', 'hint', 'note'].includes(path)) return path;
  return null;
}

/**
 * A refusal inside the split action, `actions[3].parts[1].percent`, as the
 * parts editor reads it with its `split` prefix: `split[1].percent`, or
 * `split` for the split as a whole.
 */
export function splitErrorPath(path: string): string {
  const m = /^actions\[\d+\](?:\.parts(.*))?$/.exec(path);
  return m && m[1] ? `split${m[1]}` : 'split';
}

/** The error keys the editor's collapsed "Rule settings" section holds. */
export function isRuleSettingKey(key: string): boolean {
  return ['priority', 'name', 'note', 'enabled', 'hint'].includes(key);
}

/** Whether the rule's own settings differ from a new rule's, so the editor opens them. */
export function hasRuleSettings(form: RuleForm): boolean {
  return (
    form.priority.trim() !== String(DEFAULT_PRIORITY) ||
    !form.enabled ||
    form.hint ||
    !!form.name.trim() ||
    !!form.note.trim()
  );
}

function conditionComplete(c: RuleCondition): boolean {
  if (c.field === 'amount') {
    if (typeof c.value === 'object' && c.value !== null) {
      return isAmount(c.value.min) && isAmount(c.value.max);
    }
    return isAmount(String(c.value));
  }
  return typeof c.value === 'string' && c.value.trim() !== '';
}

/**
 * The conditions a preview can run: the complete ones. A half-typed amount
 * or an empty row would be refused, and the preview answers while the rule
 * is still being written.
 */
export function previewConditions(form: RuleForm): RuleCondition[] {
  return formToRule(form).input.conditions.filter(conditionComplete);
}
