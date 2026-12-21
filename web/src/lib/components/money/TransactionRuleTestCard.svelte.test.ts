import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent } from '@testing-library/svelte';
import TransactionRuleTestCard from './TransactionRuleTestCard.svelte';
import {
  ApiError,
  getCategories,
  getLedgers,
  getTags,
  getTransactionRules,
  testTransactionRule,
  type Classification,
  type RuleTestReport,
  type RuleTraceEntry,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getLedgers: vi.fn(),
  getTransactionRules: vi.fn(),
  getCategories: vi.fn(),
  getTags: vi.fn(),
  testTransactionRule: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

const mockedTest = vi.mocked(testTransactionRule);

function trace(overrides: Partial<RuleTraceEntry> = {}): RuleTraceEntry {
  return {
    rule_id: 31,
    name: '',
    priority: 100,
    source: '',
    origin: 'user',
    hint: false,
    conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
    actions: [{ type: 'category', category_id: 4 }],
    outcome: 'applied',
    slots: [{ slot: 'category', outcome: 'applied', shadowed_by: null }],
    ...overrides,
  };
}

function classification(overrides: Partial<Classification> = {}): Classification {
  return {
    skip: false,
    skip_ledgers: [],
    payee: 'GitHub',
    category_id: 4,
    category_label: 'Business › Software',
    notes: null,
    tags: ['business'],
    considered: 3,
    hits: [{ rule_id: 31, slot: 'category', value: 4, hint: false }],
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgers).mockResolvedValue(['personal']);
  vi.mocked(getTransactionRules).mockResolvedValue({ status: 'ok', rules: [] });
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: [] });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: [] });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mountAndRun(
  body: Partial<RuleTestReport> = {},
  fill: Record<string, string> = { Description: 'GITHUB INC' },
) {
  render(TransactionRuleTestCard);
  await screen.findByRole('button', { name: 'Run' });
  for (const [label, value] of Object.entries(fill)) {
    await fireEvent.input(screen.getByLabelText(new RegExp(`^${label}`)), { target: { value } });
  }
  mockedTest.mockResolvedValue({
    status: 'ok',
    classification: body.classification ?? classification(),
    booking:
      body.booking === undefined
        ? { posting: 'Expenses:Business:Software', contra: null }
        : body.booking,
    trace: body.trace ?? [trace()],
    dropped: body.dropped ?? [],
    shares: body.shares ?? null,
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Run' }));
  await screen.findByText('Classification');
}

describe('TransactionRuleTestCard', () => {
  it('posts every input with an explicit scope', async () => {
    await mountAndRun(
      {},
      {
        Description: ' GITHUB INC ',
        Payee: 'GitHub',
        Amount: '-19.99',
        Category: 'Software',
        Subcategory: 'Dev',
        Type: 'debit',
        Account: 'Business Checking',
        'Ledger account': 'Assets:Bank:Checking',
        Notes: 'n',
        Tags: 'a, b',
      },
    );
    expect(mockedTest).toHaveBeenCalledWith({
      ledger: 'personal',
      source: 'monarch-api',
      description: 'GITHUB INC',
      payee: 'GitHub',
      amount: '-19.99',
      category: 'Software',
      subcategory: 'Dev',
      type: 'debit',
      account: 'Business Checking',
      ledger_account: 'Assets:Bank:Checking',
      notes: 'n',
      tags: ['a', 'b'],
    });
  });

  it('renders the classification, then the booking for the ledger', async () => {
    await mountAndRun();
    expect(screen.getByText('GitHub')).toBeTruthy();
    expect(screen.getAllByText('Business › Software').length).toBeGreaterThan(0);
    expect(screen.getByText('#business')).toBeTruthy();
    expect(screen.getByText('Expenses:Business:Software')).toBeTruthy();
    expect(screen.getByText("the import's default account")).toBeTruthy();
  });

  it('reports a skip everywhere, and a skip in this ledger', async () => {
    await mountAndRun({ classification: classification({ skip: true }), booking: null });
    expect(screen.getByText(/not imported anywhere/)).toBeTruthy();
    cleanup();
    await mountAndRun({
      classification: classification({ skip_ledgers: ['personal'] }),
      booking: null,
    });
    expect(screen.getByText(/Skipped in this ledger/)).toBeTruthy();
  });

  it('draws each rule as its sentence and names the rule that shadowed a slot', async () => {
    await mountAndRun({
      trace: [
        trace({ rule_id: 31 }),
        trace({
          rule_id: 44,
          priority: 900,
          outcome: 'partly_applied',
          actions: [
            { type: 'category', category_id: 9 },
            { type: 'tags', add: ['travel'] },
          ],
          slots: [
            { slot: 'category', outcome: 'shadowed', shadowed_by: 31 },
            { slot: 'tags', outcome: 'applied', shadowed_by: null },
          ],
        }),
      ],
    });
    const row = screen.getByText('rule 44').closest('li')!;
    expect(row.textContent).toContain('partly applied');
    expect(row.textContent).toContain('Category: rule 31 already filled it');
    expect(row.textContent).toContain('#travel');
    expect(screen.getByText('rule 31').closest('li')!.textContent).toContain(
      'Description contains',
    );
  });

  it('tells a discarded rule apart from a shadowed one', async () => {
    await mountAndRun({
      classification: classification({ skip: true }),
      booking: null,
      trace: [
        trace({ rule_id: 31, outcome: 'superseded_by_skip', slots: [] }),
        trace({ rule_id: 44, priority: 900, outcome: 'not_evaluated', slots: [] }),
      ],
    });
    const discarded = screen.getByText('rule 31').closest('li')!;
    expect(discarded.textContent).toMatch(/discarded/);
    expect(discarded.textContent).not.toMatch(/shadowed/);
    expect(screen.getByText('rule 44').closest('li')!.textContent).toMatch(/not reached/);
  });

  it('reports the rules the engine could not read', async () => {
    await mountAndRun({ dropped: [77] });
    expect(screen.getByText(/rules 77/)).toBeTruthy();
  });

  it('puts a refused input beside its field', async () => {
    render(TransactionRuleTestCard);
    await screen.findByRole('button', { name: 'Run' });
    await fireEvent.input(screen.getByLabelText(/^Amount/), { target: { value: '1.234' } });
    mockedTest.mockRejectedValue(
      new ApiError(400, { error: 'amount is a number with at most two places', field: 'amount' }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Run' }));
    const message = await screen.findByText('amount is a number with at most two places');
    expect(message.closest('.field')?.textContent).toContain('Amount');
  });

  it('explains a 409 as a migration that has not completed', async () => {
    render(TransactionRuleTestCard);
    await screen.findByRole('button', { name: 'Run' });
    mockedTest.mockRejectedValue(new ApiError(409, { error: 'not migrated' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Run' }));
    expect(await screen.findByText(/migration has not completed/)).toBeTruthy();
  });

  it("shows each ledger's share of a split, and a ledger no part reaches", async () => {
    vi.mocked(getLedgers).mockResolvedValue(['main', 'business', 'studio']);
    await mountAndRun({
      classification: classification({
        splits: [{ percent: '50', tags: ['business'] }, { rest: true }],
      }),
      shares: {
        amount: '-100.00',
        amount_assumed: true,
        split_unfit: false,
        ledgers: [
          {
            ledger: 'main',
            postings: [{ account: 'Expenses:Utilities:Phone', amount: '100.00' }],
            amount: '100.00',
            contra: null,
            contra_source: 'import_default',
          },
          {
            ledger: 'business',
            postings: [{ account: 'Expenses:Phone', amount: '50.00' }],
            amount: '50.00',
            contra: 'Equity:Owner-Contributions',
            contra_source: 'rule',
          },
        ],
        archived: [],
        missing: [],
      },
    });
    expect(screen.getByText('50% tagged business, the rest')).toBeTruthy();
    expect(screen.getByText("Each ledger's share")).toBeTruthy();
    expect(screen.getByText('Worked out on 100.00, since the test has no amount.')).toBeTruthy();
    expect(screen.getByText('Expenses:Phone')).toBeTruthy();
    expect(screen.getByText('50.00 of 100.00')).toBeTruthy();
    expect(screen.getByText('Equity:Owner-Contributions')).toBeTruthy();
    expect(screen.getByText('no entry: no part goes there')).toBeTruthy();
  });

  it('says a split that does not fit books nowhere, and why a suggestion did not split', async () => {
    await mountAndRun({
      classification: classification({
        splits: [{ amount: '40.00', category_id: 4 }, { rest: true }],
      }),
      shares: {
        amount: '-19.99',
        amount_assumed: false,
        split_unfit: true,
        ledgers: [],
        archived: [],
        missing: [],
      },
      trace: [
        trace({
          rule_id: 44,
          hint: true,
          outcome: 'shadowed',
          actions: [{ type: 'split', parts: [{ percent: '10', tags: ['gift'] }, { rest: true }] }],
          slots: [{ slot: 'split', outcome: 'ignored', shadowed_by: null, reason: 'hint' }],
        }),
      ],
    });
    expect(screen.getByText(/fixed amounts add up to more than 19.99/)).toBeTruthy();
    expect(screen.getByText('Split: ignored, since a suggestion rule cannot split')).toBeTruthy();
  });

  it('keeps the amount guidance behind the label, so every field lines up', async () => {
    render(TransactionRuleTestCard);
    await screen.findByRole('button', { name: 'Run' });
    expect(screen.getByRole('button', { name: 'About Amount' })).toBeTruthy();
    expect(screen.queryByText('Negative for money out.')).toBeNull();
  });
});
