import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import TransactionRulesCard from './TransactionRulesCard.svelte';
import { ruleApplyResult } from './reviewFixtures';
import { notifyError } from '@minot/ui/stores/notices';
import {
  ApiError,
  applyTransactionRule,
  deleteTransactionRule,
  getCategories,
  getLedgers,
  getTags,
  getTransactionRuleCoverage,
  getTransactionRules,
  previewTransactionRule,
  updateTransactionRule,
  type Category,
  type TransactionRule,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyTransactionRule: vi.fn(),
  getTransactionRules: vi.fn(),
  getCategories: vi.fn(),
  getTags: vi.fn(),
  getLedgers: vi.fn(),
  updateTransactionRule: vi.fn(),
  deleteTransactionRule: vi.fn(),
  createTransactionRule: vi.fn(),
  previewTransactionRule: vi.fn(),
  getTransactionRuleCoverage: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test
// environment and surface as post-teardown errors in whichever file runs next.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

const SOFTWARE: Category = {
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
  label: 'Business › Software',
  rule_count: 1,
  created_at: '',
  updated_at: '',
};

function rule(overrides: Partial<TransactionRule> = {}): TransactionRule {
  return {
    id: 31,
    name: '',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
    actions: [{ type: 'category', category_id: 4 }],
    created_at: '',
    updated_at: '',
    ...overrides,
  };
}

const FIXTURE = [
  rule({ id: 2, priority: 10, conditions: [{ field: 'payee', op: 'iexact', value: 'Acme' }] }),
  rule({ id: 31 }),
  rule({
    id: 40,
    priority: 200,
    source: 'monarch-csv',
    origin: 'migrated',
    conditions: [{ field: 'tag', op: 'iexact', value: 'personal' }],
    actions: [{ type: 'skip', ledger: 'business' }],
  }),
  rule({
    id: 50,
    priority: 900,
    origin: 'seed',
    enabled: false,
    conditions: [{ field: 'category', op: 'iexact', value: 'Groceries' }],
  }),
];

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgers).mockResolvedValue(['Personal', 'Business']);
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: [SOFTWARE] });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: [] });
  vi.mocked(getTransactionRuleCoverage).mockResolvedValue({
    status: 'ok',
    field: 'account',
    values: [],
  });
  vi.mocked(previewTransactionRule).mockResolvedValue({
    status: 'ok',
    matched: 0,
    scanned: 0,
    sample: true,
    total: 0,
    offset: 0,
    limit: 10,
    examples: [],
  });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(rules: TransactionRule[] = FIXTURE, props: Record<string, unknown> = {}) {
  vi.mocked(getTransactionRules).mockResolvedValue({ status: 'ok', rules });
  const utils = render(TransactionRulesCard, props);
  if (rules.length > 0) await screen.findAllByRole('button', { name: /^Edit rule / });
  else await screen.findByText('No rules yet.');
  return utils;
}

function listedIds(): number[] {
  return screen
    .getAllByRole('button', { name: /^Edit rule / })
    .map((b) => Number(b.getAttribute('aria-label')!.replace('Edit rule ', '')));
}

async function openMenu(id: number) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for rule ${id}`), { key: 'Enter' });
}

async function pick(name: RegExp, option: string) {
  const trigger = screen.getByRole('button', { name });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}

describe('TransactionRulesCard', () => {
  it('lists rules in the order the store returned, each as a sentence', async () => {
    await mount();
    expect(listedIds()).toEqual([2, 31, 40, 50]);
    const row = screen.getByRole('button', { name: 'Edit rule 31' });
    expect(row.textContent?.replace(/\s+/g, ' ')).toContain('Description contains GITHUB');
    expect(row.textContent).toContain('Business › Software');
    const seed = screen.getByRole('button', { name: 'Edit rule 50' }).closest('li')!;
    expect(within(seed).getByText('seed')).toBeTruthy();
    expect(within(seed).getByText('disabled')).toBeTruthy();
  });

  it('searches condition values and action targets', async () => {
    await mount();
    await fireEvent.input(screen.getByLabelText('Search rules'), { target: { value: 'software' } });
    expect(listedIds()).toEqual([2, 31, 50]);
    await fireEvent.input(screen.getByLabelText('Search rules'), { target: { value: 'acme' } });
    expect(listedIds()).toEqual([2]);
  });

  it('filters by source and by origin', async () => {
    await mount();
    await pick(/^Filter by source/, 'monarch-csv');
    expect(listedIds()).toEqual([40]);
    await pick(/^Filter by source/, 'All sources');
    await pick(/^Filter by origin/, 'Seed');
    expect(listedIds()).toEqual([50]);
  });

  it('opens the editor for a rule another page links to', async () => {
    await mount(FIXTURE, { openRule: 40 });
    const dialog = await screen.findByRole('dialog', { name: 'Edit transaction rule' });
    expect(within(dialog).getByDisplayValue('personal')).toBeTruthy();
  });

  it('says so when a linked rule is gone', async () => {
    await mount(FIXTURE, { openRule: 999 });
    await waitFor(() =>
      expect(notifyError).toHaveBeenCalledWith('Rule 999 no longer exists', expect.anything()),
    );
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('narrows to the tag skip rules when another card asks', async () => {
    await mount(FIXTURE, { shape: 'tag-skip' });
    expect(listedIds()).toEqual([40]);
    await fireEvent.click(
      screen.getByRole('button', { name: 'Show every rule, not only tag skips' }),
    );
    expect(listedIds()).toEqual([2, 31, 40, 50]);
  });

  it('opens the editor from the row', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit rule 31' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit transaction rule' });
    expect((within(dialog).getByLabelText('Keyword') as HTMLInputElement).value).toBe('GITHUB');
  });

  it('offers to apply a saved rule to the imported transactions it would change', async () => {
    await mount();
    vi.mocked(updateTransactionRule).mockResolvedValue({ status: 'ok', rule: FIXTURE[1] });
    vi.mocked(applyTransactionRule).mockResolvedValue(
      ruleApplyResult({ in_scope: 14, changed: 14 }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Edit rule 31' }));
    const editor = await screen.findByRole('dialog', { name: 'Edit transaction rule' });
    await fireEvent.click(within(editor).getByRole('button', { name: 'Save rule' }));
    expect(await screen.findByText(/Apply to 14 imported transactions\?/)).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenCalledWith(
      31,
      expect.objectContaining({ dryRun: true }),
    );
  });

  it('duplicates into a new rule', async () => {
    await mount();
    await openMenu(31);
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Duplicate' }));
    const dialog = await screen.findByRole('dialog', { name: 'New transaction rule' });
    expect((within(dialog).getByLabelText('Keyword') as HTMLInputElement).value).toBe('GITHUB');
  });

  it('disables a rule by sending it whole with enabled off', async () => {
    await mount();
    vi.mocked(updateTransactionRule).mockResolvedValue({ status: 'ok', rule: FIXTURE[1] });
    await openMenu(31);
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Disable' }));
    expect(updateTransactionRule).toHaveBeenCalledWith(31, {
      name: '',
      source: '',
      priority: 100,
      enabled: false,
      note: '',
      hint: false,
      conditions: FIXTURE[1].conditions,
      actions: FIXTURE[1].actions,
    });
  });

  it('marks a suggestion and keeps it one when switched off', async () => {
    const hinted = rule({ id: 31, hint: true });
    await mount([hinted]);
    expect(screen.getByText('suggestion')).toBeTruthy();
    vi.mocked(updateTransactionRule).mockResolvedValue({ status: 'ok', rule: hinted });
    await openMenu(31);
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Disable' }));
    expect(vi.mocked(updateTransactionRule).mock.calls[0][1].hint).toBe(true);
  });

  it('deletes after confirmation', async () => {
    await mount();
    vi.mocked(deleteTransactionRule).mockResolvedValue({ status: 'ok', removed: true });
    await openMenu(31);
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete rule' });
    expect(deleteTransactionRule).not.toHaveBeenCalled();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteTransactionRule).toHaveBeenCalledWith(31));
    await waitFor(() => expect(getTransactionRules).toHaveBeenCalledTimes(2));
  });

  it('says so before the migration, rather than a load error', async () => {
    vi.mocked(getTransactionRules).mockRejectedValue(
      new ApiError(409, { error: 'transaction rules are not migrated yet' }),
    );
    render(TransactionRulesCard);
    expect(await screen.findByText('Rules are not migrated yet')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Add rule' }).hasAttribute('disabled')).toBe(true);
    expect(screen.queryByText('transaction rules are not migrated yet')).toBeNull();
  });
});
