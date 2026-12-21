import { describe, expect, it } from 'vitest';
import type { Category, RuleAction, RuleCondition, Tag, TransactionRule } from './api';
import {
  describeRule,
  emptyForm,
  errorKey,
  formToRule,
  hasRuleSettings,
  householdLedger,
  isTagSkip,
  ledgersInRules,
  matchesSearch,
  previewConditions,
  ruleToForm,
  slotLabel,
  splitErrorPath,
} from './rules';

function category(overrides: Partial<Category> = {}): Category {
  const c: Category = {
    id: 4,
    name: 'Software',
    group_name: 'Business',
    kind: 'expense',
    account: 'Expenses:Business:Software',
    archived: false,
    origin: 'user',
    sort: 0,
    note: '',
    ledger_accounts: {},
    label: '',
    rule_count: 0,
    created_at: '',
    updated_at: '',
    ...overrides,
  };
  c.label = c.group_name ? `${c.group_name} › ${c.name}` : c.name;
  return c;
}

const CATEGORIES = [category(), category({ id: 5, name: 'Old', archived: true })];
const TAGS: Tag[] = [
  {
    id: 1,
    name: 'business',
    color: 'info',
    description: '',
    archived: false,
    origin: 'seed',
    rule_count: 1,
    created_at: '',
    updated_at: '',
  },
];

function rule(conditions: RuleCondition[], actions: RuleAction[]): TransactionRule {
  return {
    id: 9,
    name: '',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions,
    actions,
    created_at: '',
    updated_at: '',
  };
}

function texts(parts: { text: string }[]) {
  return parts.map((p) => p.text);
}

describe('describeRule', () => {
  it('describes every string field and operator', () => {
    const d = describeRule(
      rule(
        [
          { field: 'description', op: 'contains', value: 'ACME APP' },
          { field: 'payee', op: 'iexact', value: 'Acme' },
          { field: 'category', op: 'exact', value: 'Software' },
          { field: 'subcategory', op: 'starts_with', value: 'Sub' },
          { field: 'type', op: 'iexact', value: 'debit' },
          { field: 'account', op: 'contains', value: 'Checking' },
          { field: 'notes', op: 'contains', value: 'lunch' },
          { field: 'tag', op: 'iexact', value: 'work' },
        ],
        [{ type: 'skip', ledger: '' }],
      ),
      CATEGORIES,
    );
    expect(texts(d.conditions)).toEqual([
      'Description contains ACME APP',
      'Payee is Acme',
      'Source category is exactly Software',
      'Source subcategory starts with Sub',
      'Source type is debit',
      'Account contains Checking',
      'Notes contains lunch',
      'Tag is work',
    ]);
  });

  it('describes amounts and the direction', () => {
    const d = describeRule(
      rule(
        [
          { field: 'amount', op: 'gt', value: '20' },
          { field: 'amount', op: 'gte', value: '19.99' },
          { field: 'amount', op: 'lt', value: '5' },
          { field: 'amount', op: 'lte', value: '5.5' },
          { field: 'amount', op: 'eq', value: '9.99' },
          { field: 'amount', op: 'between', value: { min: '10', max: '20' } },
          { field: 'direction', op: 'is', value: 'debit' },
          { field: 'direction', op: 'is', value: 'credit' },
        ],
        [{ type: 'skip' }],
      ),
      CATEGORIES,
    );
    expect(texts(d.conditions)).toEqual([
      'Amount over $20',
      'Amount at least $19.99',
      'Amount under $5',
      'Amount at most $5.50',
      'Amount is $9.99',
      'Amount between $10 and $20',
      'Direction is expense',
      'Direction is income',
    ]);
  });

  it('describes every action type', () => {
    const d = describeRule(
      rule(
        [{ field: 'payee', op: 'contains', value: 'x' }],
        [
          { type: 'rename', payee: 'Monarch Money' },
          { type: 'category', category_id: 4 },
          { type: 'tags', add: ['business', 'travel'] },
          { type: 'notes', notes: 'Subscription' },
          { type: 'skip', ledger: 'business' },
          { type: 'book', ledger: '', slot: 'posting', account: 'Assets:Prepaid' },
          { type: 'book', ledger: 'business', slot: 'contra', account: 'Liabilities:Card' },
        ],
      ),
      CATEGORIES,
      TAGS,
    );
    expect(texts(d.actions)).toEqual([
      'Payee Monarch Money',
      'Business › Software',
      '#business',
      '#travel',
      'Notes Subscription',
      'Skip in business',
      'Post to Assets:Prepaid',
      'Contra Liabilities:Card in business',
    ]);
    expect(d.actions[2].color).toBe('info');
    expect(d.actions[3].color).toBe('neutral');
    expect(d.text).toBe(
      'Payee contains x → Payee Monarch Money · Business › Software · #business · #travel · ' +
        'Notes Subscription · Skip in business · Post to Assets:Prepaid · ' +
        'Contra Liabilities:Card in business',
    );
  });

  it('reads a split as its parts, in order', () => {
    const d = describeRule(
      rule(
        [],
        [
          {
            type: 'split',
            parts: [
              { percent: '50', tags: ['business'] },
              { amount: '18.9', category_id: 4, skip_ledgers: ['business'] },
              { rest: true, category_id: 77 },
            ],
          },
        ],
      ),
      CATEGORIES,
    );
    expect(texts(d.actions)).toEqual([
      'Split it: 50% tagged business, $18.90 to Business › Software kept out of business, ' +
        'the rest to a missing category',
    ]);
    expect(d.actions[0].style).toBe('prose');
  });

  it('says skip everywhere plainly', () => {
    const d = describeRule(rule([], [{ type: 'skip', ledger: '' }]), CATEGORIES);
    expect(texts(d.actions)).toEqual(['Skip']);
  });

  it('marks an archived category and a missing one', () => {
    const d = describeRule(
      rule(
        [],
        [
          { type: 'category', category_id: 5 },
          { type: 'category', category_id: 77 },
        ],
      ),
      CATEGORIES,
    );
    expect(d.actions[0].text).toBe('Business › Old');
    expect(d.actions[0].note).toBe('archived category');
    expect(d.actions[0].tone).toBe('warn');
    expect(d.actions[1].text).toBe('missing category');
    expect(d.actions[1].tone).toBe('danger');
  });

  it('renders an action it does not know as its type rather than dropping it', () => {
    const d = describeRule(rule([], [{ type: 'share' } as unknown as RuleAction]), CATEGORIES);
    expect(texts(d.actions)).toEqual(['share']);
    expect(d.actions[0].tone).toBe('warn');
  });
});

describe('the editor form', () => {
  it('builds a description-contains condition and the Basic actions', () => {
    const form = emptyForm();
    form.keyword = 'GITHUB';
    form.rename = 'GitHub';
    form.categoryId = 4;
    form.tags = ['business'];
    const { input, conditionKeys, actionKeys } = formToRule(form);
    expect(input).toEqual({
      name: '',
      source: '',
      priority: 100,
      enabled: true,
      hint: false,
      note: '',
      conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
      actions: [
        { type: 'rename', payee: 'GitHub' },
        { type: 'category', category_id: 4 },
        { type: 'tags', add: ['business'] },
      ],
    });
    expect(conditionKeys).toEqual(['keyword']);
    expect(actionKeys).toEqual(['rename', 'category', 'tags']);
  });

  it('round-trips a migrated rule without losing a condition or an action', () => {
    const migrated = rule(
      [
        { field: 'category', op: 'iexact', value: 'Software' },
        { field: 'description', op: 'contains', value: 'ACME' },
        { field: 'description', op: 'contains', value: 'SECOND' },
        { field: 'amount', op: 'between', value: { min: '1', max: '2' } },
        { field: 'direction', op: 'is', value: 'debit' },
        { field: 'account', op: 'iexact', value: 'Visa' },
        { field: 'amount', op: 'gt', value: '50' },
      ],
      [
        { type: 'book', ledger: 'business', slot: 'posting', account: 'Expenses:Software' },
        { type: 'skip', ledger: 'personal' },
        { type: 'notes', notes: 'n' },
        { type: 'mystery', x: 1 } as unknown as RuleAction,
      ],
    );
    migrated.priority = 900;
    migrated.origin = 'migrated';
    const form = ruleToForm(migrated, CATEGORIES, ['Business']);
    expect(form.keyword).toBe('ACME');
    expect(form.effects[0]).toEqual({
      kind: 'posting',
      ledger: 'Business',
      account: 'Expenses:Software',
    });
    expect(hasRuleSettings(form)).toBe(true);

    const back = formToRule(form).input;
    const sortKey = (c: RuleCondition) => JSON.stringify(c);
    expect([...back.conditions].map(sortKey).sort()).toEqual(
      migrated.conditions.map(sortKey).sort(),
    );
    expect(back.actions).toHaveLength(4);
    expect(back.actions).toContainEqual({
      type: 'book',
      ledger: 'Business',
      slot: 'posting',
      account: 'Expenses:Software',
    });
    expect(back.actions).toContainEqual({ type: 'skip', ledger: 'personal' });
    expect(back.actions).toContainEqual({ type: 'notes', notes: 'n' });
    expect(back.actions).toContainEqual({ type: 'mystery', x: 1 });
    expect(back.priority).toBe(900);
  });

  it('takes the type filter from the rule category', () => {
    const form = ruleToForm(
      rule([{ field: 'payee', op: 'iexact', value: 'x' }], [{ type: 'category', category_id: 4 }]),
      CATEGORIES,
      [],
    );
    expect(form.kind).toBe('expense');
  });

  it('a rule at the defaults has no rule settings to open', () => {
    const form = ruleToForm(
      rule(
        [{ field: 'description', op: 'contains', value: 'x' }],
        [{ type: 'rename', payee: 'X' }],
      ),
      CATEGORIES,
      [],
    );
    expect(hasRuleSettings(form)).toBe(false);
    form.enabled = false;
    expect(hasRuleSettings(form)).toBe(true);
  });

  it('keeps an exact description match as the keyword, round trip', () => {
    const exact = rule(
      [{ field: 'description', op: 'iexact', value: 'GITHUB INC' }],
      [{ type: 'rename', payee: 'GitHub' }],
    );
    const form = ruleToForm(exact, CATEGORIES, []);
    expect(form.keyword).toBe('GITHUB INC');
    expect(form.keywordOp).toBe('iexact');
    expect(form.more).toEqual([]);
    expect(formToRule(form).input.conditions).toEqual([
      { field: 'description', op: 'iexact', value: 'GITHUB INC' },
    ]);
  });

  it('maps a server field path to the input it is about', () => {
    const form = emptyForm();
    form.keyword = 'x';
    form.amountValue = '5';
    form.more = [{ field: 'payee', op: 'iexact', value: '', min: '', max: '' }];
    form.effects = [{ kind: 'posting', ledger: '', account: 'bad' }];
    form.rename = 'R';
    const { conditionKeys, actionKeys } = formToRule(form);
    expect(errorKey('conditions[1].value', conditionKeys, actionKeys)).toBe('amount');
    expect(errorKey('conditions[2].value', conditionKeys, actionKeys)).toBe('more.0');
    expect(errorKey('conditions[1].value.min', conditionKeys, actionKeys)).toBe('amount');
    expect(errorKey('actions[1].account', conditionKeys, actionKeys)).toBe('effect.0');
    expect(errorKey('source', conditionKeys, actionKeys)).toBe('source');
    expect(errorKey('conditions', conditionKeys, actionKeys)).toBeNull();
    expect(errorKey('conditions[9].value', conditionKeys, actionKeys)).toBeNull();
  });

  it('round-trips a split and sends it after the notes', () => {
    const parts = [
      { percent: '50', tags: ['business'] },
      { rest: true as const, category_id: 4 },
    ];
    const form = ruleToForm(
      rule(
        [{ field: 'description', op: 'contains', value: 'VERIZON' }],
        [
          { type: 'split', parts },
          { type: 'notes', notes: 'Phone' },
        ],
      ),
      CATEGORIES,
      [],
    );
    expect(form.split.map((p) => p.kind)).toEqual(['percent', 'rest']);
    expect(form.extraActions).toEqual([]);
    const built = formToRule(form);
    expect(built.input.actions).toEqual([
      { type: 'notes', notes: 'Phone' },
      { type: 'split', parts },
    ]);
    expect(built.actionKeys).toEqual(['notes', 'split']);
    expect(errorKey('actions[1].parts[0].percent', built.conditionKeys, built.actionKeys)).toBe(
      'split',
    );
  });

  it('keeps a second split action as it came', () => {
    const second = { type: 'split' as const, parts: [{ percent: '10' }, { rest: true as const }] };
    const form = ruleToForm(
      rule(
        [],
        [{ type: 'split', parts: [{ percent: '50', tags: ['a'] }, { rest: true }] }, second],
      ),
      CATEGORIES,
      [],
    );
    expect(form.extraActions).toEqual([second]);
  });

  it('points a refusal inside a split at the part it names', () => {
    expect(splitErrorPath('actions[2].parts[1].percent')).toBe('split[1].percent');
    expect(splitErrorPath('actions[2].parts[0]')).toBe('split[0]');
    expect(splitErrorPath('actions[2].parts')).toBe('split');
    expect(splitErrorPath('actions[2]')).toBe('split');
  });

  it('previews only the complete conditions', () => {
    const form = emptyForm();
    form.keyword = 'x';
    form.amountValue = '5.';
    form.accountValue = 'Visa';
    form.more = [{ field: 'payee', op: 'iexact', value: ' ', min: '', max: '' }];
    expect(previewConditions(form)).toEqual([
      { field: 'description', op: 'contains', value: 'x' },
      { field: 'account', op: 'iexact', value: 'Visa' },
    ]);
  });
});

describe('slotLabel', () => {
  it('names the split slot', () => {
    expect(slotLabel('split')).toBe('Split');
  });

  it('names every slot the trace reports', () => {
    expect(slotLabel('payee')).toBe('Payee');
    expect(slotLabel('category')).toBe('Category');
    expect(slotLabel('tags')).toBe('Tags');
    expect(slotLabel('notes')).toBe('Notes');
    expect(slotLabel('skip')).toBe('Skip');
    expect(slotLabel('skip:business')).toBe('Skip in business');
    expect(slotLabel('book::posting')).toBe('Posting account');
    expect(slotLabel('book:business:contra')).toBe('Contra account in business');
    expect(slotLabel(null)).toBe('Unknown action');
  });
});

describe('the list helpers', () => {
  const rules = [
    rule(
      [{ field: 'tag', op: 'iexact', value: 'personal' }],
      [{ type: 'skip', ledger: 'Business' }],
    ),
    rule(
      [{ field: 'description', op: 'contains', value: 'GITHUB' }],
      [{ type: 'category', category_id: 4 }],
    ),
  ];

  it('finds a rule by a condition value or an action target', () => {
    expect(matchesSearch(rules[1], 'github', CATEGORIES)).toBe(true);
    expect(matchesSearch(rules[1], 'software', CATEGORIES)).toBe(true);
    expect(matchesSearch(rules[1], 'nope', CATEGORIES)).toBe(false);
  });

  it('tells a tag skip rule apart', () => {
    expect(isTagSkip(rules[0])).toBe(true);
    expect(isTagSkip(rules[1])).toBe(false);
  });

  it('lists the ledgers rules name', () => {
    expect(ledgersInRules(rules)).toEqual(['business']);
  });

  it("lists a ledger a split's part is kept out of", () => {
    const split = rule(
      [],
      [{ type: 'split', parts: [{ percent: '20', skip_ledgers: ['Studio'] }, { rest: true }] }],
    );
    expect(ledgersInRules([...rules, split])).toEqual(['business', 'studio']);
  });
});

describe('householdLedger', () => {
  const route = (ledger: string, takes: 'all' | 'tagged' | 'none', over = {}) => ({
    ledger,
    takes,
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    archived_at: null,
    missing: false,
    tag_archived: false,
    ...over,
  });

  it('is the live route that takes everything', () => {
    expect(
      householdLedger({
        status: 'ok',
        routes: [
          route('old', 'all', { archived_at: '2026-01-01' }),
          route('studio', 'tagged'),
          route('home', 'all'),
        ],
        default_route: null,
      }),
    ).toBe('home');
  });

  it('is the default route when nothing routes, and null when nothing takes everything', () => {
    const fallback = route('first', 'all');
    expect(householdLedger({ status: 'ok', routes: [], default_route: fallback })).toBe('first');
    expect(
      householdLedger({ status: 'ok', routes: [route('studio', 'tagged')], default_route: null }),
    ).toBeNull();
  });
});
