import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import TransactionRuleEditor from './TransactionRuleEditor.svelte';
import {
  ApiError,
  createCategory,
  createTransactionRule,
  getAccounts,
  getLedgerRoutes,
  getTransactionRuleCoverage,
  previewTransactionRule,
  updateTransactionRule,
  type Category,
  type Tag,
  type TransactionRule,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  createTransactionRule: vi.fn(),
  updateTransactionRule: vi.fn(),
  previewTransactionRule: vi.fn(),
  getTransactionRuleCoverage: vi.fn(),
  getLedgerRoutes: vi.fn(),
  getAccounts: vi.fn(),
  createCategory: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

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

const CATEGORIES = [
  category(),
  category({
    id: 6,
    group_name: 'Income',
    name: 'Consulting',
    kind: 'income',
    account: 'Income:Consulting',
  }),
  category({ id: 7, group_name: 'Food', name: 'Old Diner', archived: true }),
];

const TAGS: Tag[] = [
  {
    id: 1,
    name: 'business',
    color: 'info',
    description: 'For the business',
    archived: false,
    origin: 'seed',
    rule_count: 0,
    created_at: '',
    updated_at: '',
  },
];

function stored(overrides: Partial<TransactionRule> = {}): TransactionRule {
  return {
    id: 12,
    name: '',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [],
    actions: [],
    created_at: '',
    updated_at: '',
    ...overrides,
  };
}

const onSaved = vi.fn();
const onCancel = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getTransactionRuleCoverage).mockResolvedValue({
    status: 'ok',
    field: 'account',
    values: [],
  });
  vi.mocked(previewTransactionRule).mockResolvedValue({
    status: 'ok',
    matched: 3,
    scanned: 500,
    sample: true,
    total: 3,
    offset: 0,
    limit: 10,
    examples: [],
  });
});

afterEach(async () => {
  vi.useRealTimers();
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

function mount(props: { rule?: TransactionRule | null; mode?: 'new' | 'edit' } = {}) {
  return render(TransactionRuleEditor, {
    rule: props.rule ?? null,
    mode: props.mode ?? (props.rule ? 'edit' : 'new'),
    categories: CATEGORIES,
    tags: TAGS,
    ledgers: ['Personal', 'Business'],
    rules: [],
    onSaved,
    onCancel,
  });
}

async function type(label: string | RegExp, value: string) {
  await fireEvent.input(screen.getByLabelText(label), { target: { value } });
}

async function openSelect(name: RegExp) {
  const trigger = screen.getByRole('button', { name });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
}

async function pick(name: RegExp, option: string) {
  await openSelect(name);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}

function categoryField(): HTMLInputElement {
  return screen.getByRole('combobox', { name: /^Category/ }) as HTMLInputElement;
}

async function openCategories() {
  await fireEvent.focus(categoryField());
}

async function pickCategory(typed: string, option: string) {
  await openCategories();
  await fireEvent.input(categoryField(), { target: { value: typed } });
  await fireEvent.mouseDown(await screen.findByRole('option', { name: option }));
}

async function save() {
  await fireEvent.click(screen.getByRole('button', { name: 'Save rule' }));
}

describe('TransactionRuleEditor', () => {
  it('builds a description-contains condition and the Basic actions', async () => {
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: stored() });
    mount();
    await type('Keyword', 'GITHUB');
    await type(/^Rename payee to/, 'GitHub');
    await pickCategory('soft', 'Business › Software');
    const tagInput = screen.getByLabelText('Add a tag');
    await fireEvent.input(tagInput, { target: { value: 'Work' } });
    await fireEvent.keyDown(tagInput, { key: 'Enter' });
    await fireEvent.click(screen.getByRole('button', { name: '#business' }));
    await save();

    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    expect(createTransactionRule).toHaveBeenCalledWith({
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
        { type: 'tags', add: ['work', 'business'] },
      ],
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it('saves a tag typed but not entered with the rule', async () => {
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: stored() });
    mount();
    await type('Keyword', 'GITHUB');
    await type(/^Rename payee to/, 'GitHub');
    await fireEvent.input(screen.getByLabelText('Add a tag'), { target: { value: 'work' } });
    await save();
    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    expect(vi.mocked(createTransactionRule).mock.calls[0][0].actions).toEqual([
      { type: 'rename', payee: 'GitHub' },
      { type: 'tags', add: ['work'] },
    ]);
  });

  it('filters the categories by type, leaving archived ones out', async () => {
    mount();
    await openCategories();
    expect(await screen.findByRole('option', { name: 'Business › Software' })).toBeTruthy();
    expect(screen.getByRole('option', { name: 'Income › Consulting' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Food › Old Diner' })).toBeNull();
    await fireEvent.keyDown(categoryField(), { key: 'Escape' });
    await fireEvent.blur(categoryField());

    await fireEvent.click(screen.getByRole('radio', { name: 'Income' }));
    await openCategories();
    expect(await screen.findByRole('option', { name: 'Income › Consulting' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Business › Software' })).toBeNull();
  });

  it('creates a category inline and selects it', async () => {
    vi.mocked(createCategory).mockResolvedValue({
      status: 'ok',
      category: category({ id: 30, group_name: 'Business', name: 'Hosting' }),
    });
    mount();
    await pickCategory('', 'New category…');
    const dialog = await screen.findByRole('dialog', { name: 'Add category' });
    await fireEvent.input(within(dialog).getByLabelText('Name'), { target: { value: 'Hosting' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(createCategory).toHaveBeenCalled());
    expect(vi.mocked(createCategory).mock.calls[0][0]).toMatchObject({ name: 'Hosting' });
    await waitFor(() => expect(categoryField().value).toBe('Business › Hosting'));
  });

  it('debounces the preview and reports the count', async () => {
    vi.useFakeTimers();
    mount();
    await type('Keyword', 'GIT');
    await type('Keyword', 'GITHUB');
    await vi.advanceTimersByTimeAsync(299);
    expect(previewTransactionRule).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(previewTransactionRule).toHaveBeenCalledTimes(1);
    expect(previewTransactionRule).toHaveBeenCalledWith({
      source: '',
      conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
    });
    vi.useRealTimers();
    expect(await screen.findByText('Matches 3 of the last 500 imported transactions')).toBeTruthy();
  });

  it('says so when there is nothing to preview against', async () => {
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
    mount();
    await type('Keyword', 'GITHUB');
    expect(
      await screen.findByText(
        'No imported transactions to preview against yet',
        {},
        { timeout: 2000 },
      ),
    ).toBeTruthy();
  });

  it('puts a refusal beside the field it names', async () => {
    vi.mocked(createTransactionRule).mockRejectedValue(
      new ApiError(400, {
        status: 'error',
        error: 'amount between needs min <= max',
        field: 'conditions[1].value',
      }),
    );
    mount();
    await type('Keyword', 'GITHUB');
    await type(/^Rename payee to/, 'GitHub');
    await fireEvent.input(screen.getByRole('textbox', { name: 'Amount' }), {
      target: { value: '20' },
    });
    await save();

    const message = await screen.findByText('amount between needs min <= max');
    expect(message.closest('.field')?.textContent).toContain('Amount');
    expect(onSaved).not.toHaveBeenCalled();
  });

  it('opens the collapsed rule settings for a refusal inside them', async () => {
    vi.mocked(createTransactionRule).mockRejectedValue(
      new ApiError(400, { status: 'error', error: 'name is too long', field: 'name' }),
    );
    mount();
    const settings = screen.getByText('Rule settings').closest('details') as HTMLDetailsElement;
    expect(settings.open).toBe(false);
    await type('Keyword', 'GITHUB');
    await type(/^Rename payee to/, 'GitHub');
    await save();

    const message = await screen.findByText('name is too long');
    expect(settings.open).toBe(true);
    expect(message.closest('.field')?.textContent).toContain('Name');
  });

  it('saves a rule as a suggestion when asked', async () => {
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: stored() });
    mount();
    await type('Keyword', 'GITHUB');
    await type(/^Rename payee to/, 'GitHub');
    await fireEvent.click(screen.getByRole('checkbox', { name: /^Suggestion only/ }));
    await save();

    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    expect(vi.mocked(createTransactionRule).mock.calls[0][0].hint).toBe(true);
  });

  it('opens the rule settings on a suggestion and sends it back unchanged', async () => {
    const rule = stored({
      hint: true,
      conditions: [{ field: 'description', op: 'contains', value: 'ACME' }],
      actions: [{ type: 'rename', payee: 'Acme' }],
    });
    vi.mocked(updateTransactionRule).mockResolvedValue({ status: 'ok', rule });
    mount({ rule });
    const settings = screen.getByText('Rule settings').closest('details') as HTMLDetailsElement;
    expect(settings.open).toBe(true);
    await save();

    await waitFor(() => expect(updateTransactionRule).toHaveBeenCalled());
    expect(vi.mocked(updateTransactionRule).mock.calls[0][1].hint).toBe(true);
  });

  it('matches the description exactly when asked', async () => {
    const created = stored({ id: 30 });
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: created });
    mount();
    await pick(/^Description match/, 'Is exactly');
    await type('Keyword', 'GITHUB INC');
    await type(/^Rename payee to/, 'GitHub');
    await save();

    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    expect(vi.mocked(createTransactionRule).mock.calls[0][0].conditions).toEqual([
      { field: 'description', op: 'iexact', value: 'GITHUB INC' },
    ]);
  });

  it('round-trips a migrated rule without losing a condition', async () => {
    const rule = stored({
      origin: 'migrated',
      priority: 900,
      conditions: [
        { field: 'category', op: 'iexact', value: 'Software' },
        { field: 'description', op: 'contains', value: 'ACME' },
      ],
      actions: [
        { type: 'book', ledger: 'business', slot: 'posting', account: 'Expenses:Software' },
      ],
    });
    vi.mocked(updateTransactionRule).mockResolvedValue({ status: 'ok', rule });
    mount({ rule });

    expect((screen.getByLabelText('Keyword') as HTMLInputElement).value).toBe('ACME');
    expect(
      (screen.getByRole('textbox', { name: 'Condition 1 value' }) as HTMLInputElement).value,
    ).toBe('Software');
    const settings = screen.getByText('Rule settings').closest('details') as HTMLDetailsElement;
    expect(settings.open).toBe(true);
    await save();

    await waitFor(() => expect(updateTransactionRule).toHaveBeenCalled());
    const [id, body] = vi.mocked(updateTransactionRule).mock.calls[0];
    expect(id).toBe(12);
    expect(body.conditions).toEqual([
      { field: 'description', op: 'contains', value: 'ACME' },
      { field: 'category', op: 'iexact', value: 'Software' },
    ]);
    expect(body.actions).toEqual([
      { type: 'book', ledger: 'Business', slot: 'posting', account: 'Expenses:Software' },
    ]);
    expect(body.priority).toBe(900);
  });
});

describe('a ledger account condition', () => {
  it('offers the household ledger accounts as it is typed', async () => {
    vi.mocked(getLedgerRoutes).mockResolvedValue({
      status: 'ok',
      routes: [
        {
          ledger: 'Business',
          takes: 'tagged',
          tag: 'business',
          default_contra: '',
          hold_model_routing: true,
          archived_at: null,
          missing: false,
          tag_archived: false,
        },
        {
          ledger: 'Personal',
          takes: 'all',
          tag: '',
          default_contra: '',
          hold_model_routing: true,
          archived_at: null,
          missing: false,
          tag_archived: false,
        },
      ],
      default_route: null,
    });
    vi.mocked(getAccounts).mockResolvedValue({
      status: 'ok',
      accounts: [
        { account: 'Assets:Example-Bank:Savings', 'sum(position)': '' },
        { account: 'Assets:Example-Bank:Checking', 'sum(position)': '' },
        { account: 'Expenses:Food', 'sum(position)': '' },
      ],
    });
    mount({
      rule: stored({
        conditions: [{ field: 'ledger_account', op: 'starts_with', value: '' }],
        actions: [{ type: 'tags', add: ['business'] }],
      }),
    });
    await waitFor(() => expect(getAccounts).toHaveBeenCalledWith({ ledger: 'Personal' }));
    const input = screen.getByRole('combobox', { name: 'Condition 1 value' });
    await fireEvent.focus(input);
    await fireEvent.input(input, { target: { value: 'example' } });
    expect(
      await screen.findByRole('option', { name: 'Assets:Example-Bank:Checking' }),
    ).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Expenses:Food' })).toBeNull();
  });
});

describe('a split action', () => {
  const part = (name: string) => screen.getByRole('group', { name });

  it('adds a split, fills a part and saves it after the other actions', async () => {
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: stored() });
    mount();
    await type('Keyword', 'LANTERN MOBILE');
    await type(/^Rename payee to/, 'Lantern Mobile');
    await fireEvent.click(screen.getByRole('button', { name: 'Split' }));
    expect(within(part('The rest')).getByText('What is left')).toBeTruthy();
    await fireEvent.input(within(part('Part 1')).getByLabelText('Part 1 share'), {
      target: { value: '50' },
    });
    const partCategory = within(part('Part 1')).getByRole('combobox', { name: 'Part 1 category' });
    await fireEvent.focus(partCategory);
    await fireEvent.input(partCategory, { target: { value: 'soft' } });
    await fireEvent.mouseDown(await screen.findByRole('option', { name: 'Business › Software' }));
    await save();

    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    expect(vi.mocked(createTransactionRule).mock.calls[0][0].actions).toEqual([
      { type: 'rename', payee: 'Lantern Mobile' },
      { type: 'split', parts: [{ percent: '50', category_id: 4 }, { rest: true }] },
    ]);
  });

  it('disables "Suggestion only" while the rule splits', async () => {
    mount();
    const hint = () => screen.getByRole('checkbox', { name: /^Suggestion only/ });
    expect(hint()).toHaveProperty('disabled', false);
    await fireEvent.click(screen.getByRole('button', { name: 'Split' }));
    expect(hint()).toHaveProperty('disabled', true);
    expect(screen.getByText(/Not for a rule that splits/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Remove split' }));
    expect(hint()).toHaveProperty('disabled', false);
  });

  it('leaves a suggestion that gained a split able to be turned off, and says why', async () => {
    mount({
      rule: stored({
        hint: true,
        conditions: [{ field: 'description', op: 'contains', value: 'ACME' }],
        actions: [{ type: 'rename', payee: 'Acme' }],
      }),
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Split' }));
    const hint = screen.getByRole('checkbox', { name: /^Suggestion only/ });
    expect(hint).toHaveProperty('disabled', false);
    expect(screen.getByText(/A rule that splits cannot be a suggestion/)).toBeTruthy();
  });

  it('opens a stored split and puts a refusal beside the part it names', async () => {
    vi.mocked(updateTransactionRule).mockRejectedValue(
      new ApiError(400, {
        status: 'error',
        error: 'the percentages add up to more than 100',
        field: 'actions[1].parts[0].percent',
      }),
    );
    mount({
      rule: stored({
        conditions: [{ field: 'description', op: 'contains', value: 'ACME' }],
        actions: [
          { type: 'rename', payee: 'Acme' },
          { type: 'split', parts: [{ percent: '50', tags: ['business'] }, { rest: true }] },
        ],
      }),
    });
    const share = within(part('Part 1')).getByLabelText('Part 1 share') as HTMLInputElement;
    expect(share.value).toBe('50');
    await save();

    expect(
      await within(part('Part 1')).findByText('the percentages add up to more than 100'),
    ).toBeTruthy();
    expect(share.getAttribute('aria-invalid')).toBe('true');
    expect(onSaved).not.toHaveBeenCalled();
  });
});
