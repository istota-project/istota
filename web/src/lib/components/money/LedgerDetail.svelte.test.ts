import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import LedgerDetail from './LedgerDetail.svelte';
import {
  ApiError,
  getCategories,
  getImportAccounts,
  getLedgerRoutes,
  getLedgerSettings,
  getLedgers,
  getTags,
  getTransactionRuleCoverage,
  getTransactionRules,
  replaceLedgerRoutes,
  setShowTransfers,
  setTaxLedger,
  updateCategory,
  updateImportAccount,
  type Category,
  type ImportAccount,
  type LedgerRoutesView,
  type LedgerSettingsRow,
  type TransactionRule,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getCategories: vi.fn(),
  getImportAccounts: vi.fn(),
  getLedgerRoutes: vi.fn(),
  getLedgerSettings: vi.fn(),
  getLedgers: vi.fn(),
  getTags: vi.fn(),
  getTransactionRuleCoverage: vi.fn(),
  getTransactionRules: vi.fn(),
  previewTransactionRule: vi.fn(),
  replaceLedgerRoutes: vi.fn(),
  setShowTransfers: vi.fn(),
  setTaxLedger: vi.fn(),
  updateCategory: vi.fn(),
  updateImportAccount: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const COUNTS = {
  monarch_profiles: 0,
  import_accounts: 0,
  category_overrides: 0,
  bookings: { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 },
};

const LEDGERS: LedgerSettingsRow[] = [
  {
    name: 'household',
    file: 'household.beancount',
    default: true,
    archived_at: null,
    takes: 'all',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    tax_ledger: false,
    show_transfers: false,
    counts: COUNTS,
  },
  {
    name: 'studio',
    file: 'studio.beancount',
    default: false,
    archived_at: null,
    takes: 'tagged',
    tag: 'business',
    default_contra: 'Equity:Owner-Contributions',
    hold_model_routing: true,
    tax_ledger: false,
    show_transfers: false,
    counts: COUNTS,
  },
];

const ROUTES: LedgerRoutesView = {
  status: 'ok',
  routes: [
    {
      ledger: 'household',
      takes: 'all',
      tag: '',
      default_contra: '',
      hold_model_routing: true,
      books_from: null,
      adopts_profile: '',
      archived_at: null,
      missing: false,
      tag_archived: false,
    },
    {
      ledger: 'studio',
      takes: 'tagged',
      tag: 'business',
      default_contra: 'Equity:Owner-Contributions',
      hold_model_routing: true,
      books_from: '2026-12-01',
      adopts_profile: 'studio-monarch',
      archived_at: null,
      missing: false,
      tag_archived: false,
    },
  ],
  default_route: null,
};

function category(over: Partial<Category>): Category {
  return {
    id: 1,
    name: 'Software',
    group_name: '',
    kind: 'expense',
    account: 'Expenses:Software',
    archived: false,
    origin: 'user',
    sort: 0,
    note: '',
    ledger_accounts: {},
    label: 'Software',
    rule_count: 0,
    created_at: '',
    updated_at: '',
    ...over,
  };
}

const CATEGORIES: Category[] = [
  category({ id: 1, ledger_accounts: { studio: 'Expenses:Studio:Software' } }),
  category({
    id: 2,
    name: 'Groceries',
    group_name: 'Food',
    label: 'Food › Groceries',
    account: 'Expenses:Food:Groceries',
    ledger_accounts: { other: 'Expenses:Other' },
  }),
  category({ id: 3, name: 'Old', label: 'Old', archived: true }),
];

const ACCOUNTS: ImportAccount[] = [
  {
    id: 4,
    source: 'fidelity-fullview-csv',
    source_account: 'Studio Card (Example Bank)',
    label: 'Studio card',
    starts_on: null,
    ends_on: null,
    monarch_account: '',
    enabled: true,
    currency: '',
    tags: ['business'],
    ledgers: { household: 'Liabilities:Card:Studio', studio: 'Liabilities:Card' },
    missing_ledgers: [],
  },
  {
    id: 5,
    source: 'fidelity-fullview-csv',
    source_account: 'Daily Card (Example Bank)',
    label: 'Daily card',
    starts_on: null,
    ends_on: null,
    monarch_account: '',
    enabled: true,
    currency: '',
    tags: [],
    ledgers: { household: 'Liabilities:Card:Daily' },
    missing_ledgers: [],
  },
];

function rule(over: Partial<TransactionRule>): TransactionRule {
  return {
    id: 1,
    name: '',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [{ field: 'payee', op: 'iexact', value: 'Example Hosting' }],
    actions: [],
    created_at: '',
    updated_at: '',
    ...over,
  };
}

const RULES: TransactionRule[] = [
  rule({
    id: 21,
    name: 'Hosting into studio',
    actions: [{ type: 'book', ledger: 'studio', slot: 'posting', account: 'Expenses:Hosting' }],
  }),
  rule({
    id: 22,
    name: 'Skip refunds in household',
    actions: [{ type: 'skip', ledger: 'household' }],
  }),
  rule({ id: 23, name: 'Coffee', actions: [{ type: 'category', category_id: 2 }] }),
  rule({ id: 24, name: 'Tag studio', actions: [{ type: 'tags', add: ['business'] }] }),
];

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(getLedgerRoutes).mockResolvedValue(ROUTES);
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: CATEGORIES });
  vi.mocked(getImportAccounts).mockResolvedValue({ status: 'ok', import_accounts: ACCOUNTS });
  vi.mocked(getTransactionRules).mockResolvedValue({ status: 'ok', rules: RULES });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: [] });
  vi.mocked(getLedgers).mockResolvedValue(['household', 'studio']);
  vi.mocked(getTransactionRuleCoverage).mockResolvedValue({
    status: 'ok',
    field: 'account',
    values: [],
  } as never);
  vi.mocked(updateCategory).mockResolvedValue({ status: 'ok', category: CATEGORIES[0] });
  vi.mocked(updateImportAccount).mockResolvedValue({ status: 'ok', import_account: ACCOUNTS[1] });
  vi.mocked(replaceLedgerRoutes).mockResolvedValue(ROUTES);
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(name = 'studio') {
  render(LedgerDetail, { name });
  await screen.findByRole('heading', { name: 'What it takes' });
}

function section(title: string): HTMLElement {
  return screen.getByRole('heading', { name: title }).closest('section')!;
}

describe('LedgerDetail', () => {
  it('shows what the ledger takes, its cutover and the profile it adopts', async () => {
    await mount();
    const takes = section('What it takes');
    expect(within(takes).getByText('Transactions tagged #business')).toBeTruthy();
    expect(within(takes).getByText('2026-12-01')).toBeTruthy();
    expect(within(takes).getByText('studio-monarch')).toBeTruthy();
    expect(within(takes).getByText('Equity:Owner-Contributions')).toBeTruthy();
  });

  it('still loads before the rule migration has run', async () => {
    vi.mocked(getTransactionRules).mockRejectedValue(
      new ApiError(409, { error: 'transaction rules are not migrated yet' }),
    );
    await mount();
    expect(
      within(section('What it takes')).getByText('Transactions tagged #business'),
    ).toBeTruthy();
  });

  it('says what uses the ledger, linking to where each is set', async () => {
    vi.mocked(getLedgerSettings).mockResolvedValue({
      status: 'ok',
      ledgers: [
        LEDGERS[0],
        {
          ...LEDGERS[1],
          counts: {
            ...COUNTS,
            monarch_profiles: 1,
            import_accounts: 2,
            bookings: { ...COUNTS.bookings, booked: 12 },
          },
        },
      ],
    });
    await mount();
    const used = screen.getByText('Used by', { selector: 'dt' }).nextElementSibling as HTMLElement;
    expect(within(used).getByRole('link', { name: '1 Monarch profile' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers#monarch',
    );
    expect(within(used).getByRole('link', { name: '2 import accounts' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers#import-accounts',
    );
    expect(within(used).getByText('12 booked')).toBeTruthy();
  });

  it('lists every category with its account in this ledger, marking the defaults', async () => {
    await mount();
    const mapping = section('Account mapping');
    const software = within(mapping).getByText('Software').closest('tr')!;
    expect(within(software).getByText('Expenses:Studio:Software')).toBeTruthy();
    expect(within(software).queryByText('default')).toBeNull();
    const groceries = within(mapping).getByText('Food › Groceries').closest('tr')!;
    expect(within(groceries).getByText('Expenses:Food:Groceries')).toBeTruthy();
    expect(within(groceries).getByText('default')).toBeTruthy();
    // Archived categories are left out.
    expect(within(mapping).queryByText('Old')).toBeNull();
    const daily = within(mapping).getByText('Daily card').closest('tr')!;
    expect(within(daily).getByText('Equity:Owner-Contributions')).toBeTruthy();
    expect(within(daily).getByText('route default')).toBeTruthy();
  });

  it("sets a category's account here, keeping its accounts in other ledgers", async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit Food › Groceries' }));
    const dialog = await screen.findByRole('dialog', { name: 'Food › Groceries in studio' });
    await fireEvent.input(within(dialog).getByLabelText(/Account in studio/), {
      target: { value: 'Expenses:Personal-Expense' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(updateCategory).toHaveBeenCalledWith(2, {
        ledger_accounts: { other: 'Expenses:Other', studio: 'Expenses:Personal-Expense' },
      }),
    );
  });

  it('clears a category account back to the default', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit Software' }));
    const dialog = await screen.findByRole('dialog', { name: 'Software in studio' });
    await fireEvent.input(within(dialog).getByLabelText(/Account in studio/), {
      target: { value: '' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateCategory).toHaveBeenCalledWith(1, { ledger_accounts: {} }));
  });

  it("sets an import account's contra here, keeping the other ledgers", async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit Daily card' }));
    const dialog = await screen.findByRole('dialog', { name: 'Daily card in studio' });
    await fireEvent.input(within(dialog).getByLabelText(/Account in studio/), {
      target: { value: 'Liabilities:Card:Daily' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(updateImportAccount).toHaveBeenCalledWith(5, {
        ledgers: { household: 'Liabilities:Card:Daily', studio: 'Liabilities:Card:Daily' },
      }),
    );
  });

  it('lists only the rules scoped to this ledger, and counts the shared ones', async () => {
    await mount();
    const rules = section('Rules that act only here');
    expect(within(rules).getByText('Hosting into studio')).toBeTruthy();
    expect(within(rules).queryByText('Skip refunds in household')).toBeNull();
    expect(within(rules).getByText(/2 shared rules classify every transaction/)).toBeTruthy();
    expect(within(rules).getByRole('link', { name: 'Rules' }).getAttribute('href')).toBe(
      '/istota/money/settings/transactions',
    );
  });

  it('opens the rule editor for a new rule scoped to this ledger', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Add a rule for this ledger' }));
    expect(await screen.findByRole('dialog', { name: 'New transaction rule' })).toBeTruthy();
  });

  it('edits what the ledger takes, sending the cutover it changed', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Edit what studio takes' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit studio' });
    expect(within(dialog).getByText(/studio-monarch/)).toBeTruthy();
    await fireEvent.input(within(dialog).getByLabelText(/Books from/), {
      target: { value: '2026-11-15' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
    const sent = vi.mocked(replaceLedgerRoutes).mock.calls[0][0];
    expect(sent.find((r) => r.ledger === 'studio')).toMatchObject({
      takes: 'tagged',
      books_from: '2026-11-15',
    });
    expect(sent.find((r) => r.ledger === 'household')).not.toHaveProperty('books_from');
  });

  it('says so for a ledger that does not exist', async () => {
    render(LedgerDetail, { name: 'nowhere' });
    expect(await screen.findByText(/No ledger is named nowhere/)).toBeTruthy();
  });
});

describe('LedgerDetail tax ledger', () => {
  it('turns "use for tax calculations" on, moving it from another ledger', async () => {
    const before = LEDGERS.map((l) => ({ ...l, tax_ledger: l.name === 'household' }));
    vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: before });
    const after = LEDGERS.map((l) => ({ ...l, tax_ledger: l.name === 'studio' }));
    vi.mocked(setTaxLedger).mockResolvedValue({ status: 'ok', ledgers: after });
    await mount();
    const taxes = section('Taxes');
    const box = within(taxes).getByRole('checkbox', {
      name: 'Use for tax calculations',
    }) as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(within(taxes).getByText('Now household. Turning this on moves it here.')).toBeTruthy();
    await fireEvent.click(box);
    expect(setTaxLedger).toHaveBeenCalledWith('studio', true);
    await waitFor(() => expect(box.checked).toBe(true));
    expect(within(taxes).getByRole('link', { name: /Choose which of its accounts/ })).toBeTruthy();
  });
});

describe('LedgerDetail transfers', () => {
  it('turns transfers on for this ledger', async () => {
    vi.mocked(setShowTransfers).mockResolvedValue({
      status: 'ok',
      ledgers: LEDGERS.map((l) => ({ ...l, show_transfers: l.name === 'studio' })),
    });
    await mount();
    const box = screen.getByRole('checkbox', {
      name: 'Show transfers in Transactions',
    }) as HTMLInputElement;
    expect(box.checked).toBe(false);
    await fireEvent.click(box);
    expect(setShowTransfers).toHaveBeenCalledWith('studio', true);
    await waitFor(() => expect(box.disabled).toBe(false));
    expect(box.checked).toBe(true);
  });

  it('puts the box back when the change is refused', async () => {
    vi.mocked(setShowTransfers).mockRejectedValue(new Error('no'));
    await mount();
    const box = screen.getByRole('checkbox', {
      name: 'Show transfers in Transactions',
    }) as HTMLInputElement;
    await fireEvent.click(box);
    await waitFor(() => expect(box.disabled).toBe(false));
    expect(box.checked).toBe(false);
  });
});
