import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { HeaderSave } from '@minot/ui';
import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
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

// The app bar's Save is rendered by the money layout, so it is mounted beside.
async function mount(name = 'studio') {
  render(HeaderSave);
  render(LedgerDetail, { name });
  await screen.findByRole('heading', { name: 'What it takes' });
}

const saveButton = () => screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement;

async function type(field: HTMLElement, value: string) {
  await fireEvent.input(field, { target: { value } });
}

async function saveChanges() {
  await waitFor(() => expect(saveButton().disabled).toBe(false));
  await fireEvent.click(saveButton());
}

async function pick(within_: HTMLElement, label: RegExp, optionName: string) {
  await fireEvent.keyDown(within(within_).getByRole('button', { name: label }), { key: 'Enter' });
  // bits-ui select items commit on pointerup, not click.
  const option = await screen.findByRole('option', { name: optionName });
  await fireEvent.pointerDown(option, { pointerType: 'mouse' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse' });
  await fireEvent.click(option);
}

function section(title: string): HTMLElement {
  return screen.getByRole('heading', { name: title }).closest('section')!;
}

describe('LedgerDetail', () => {
  it('shows what the ledger takes, its cutover and the profile it adopts', async () => {
    await mount();
    const takes = section('What it takes');
    expect(within(takes).getByText('Transactions with a tag')).toBeTruthy();
    expect(within(takes).getByText('#business')).toBeTruthy();
    expect(within(takes).getByLabelText(/Books from/)).toHaveProperty('value', '2026-12-01');
    expect(within(takes).getByText('studio-monarch')).toBeTruthy();
    expect(within(takes).getByLabelText(/Default contra account/)).toHaveProperty(
      'value',
      'Equity:Owner-Contributions',
    );
    expect(saveButton().disabled).toBe(true);
  });

  it('still loads before the rule migration has run', async () => {
    vi.mocked(getTransactionRules).mockRejectedValue(
      new ApiError(409, { error: 'transaction rules are not migrated yet' }),
    );
    await mount();
    expect(within(section('What it takes')).getByText('Transactions with a tag')).toBeTruthy();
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

  it('shows the account each row books here, with what a blank one books in grey', async () => {
    await mount();
    const mapping = within(section('Account mapping'));
    expect(mapping.getByLabelText('Software')).toHaveProperty('value', 'Expenses:Studio:Software');
    const groceries = mapping.getByLabelText('Food › Groceries') as HTMLInputElement;
    expect(groceries.value).toBe('');
    expect(groceries.placeholder).toBe('Expenses:Food:Groceries');
    // Archived categories are left out.
    expect(mapping.queryByLabelText('Old')).toBeNull();
    const daily = mapping.getByLabelText('Daily card') as HTMLInputElement;
    expect(daily.value).toBe('');
    expect(daily.placeholder).toBe('Equity:Owner-Contributions');
  });

  it('saves every changed account at once, keeping the accounts of other ledgers', async () => {
    await mount();
    const mapping = within(section('Account mapping'));
    await type(mapping.getByLabelText('Food › Groceries'), 'Expenses:Personal-Expense');
    await type(mapping.getByLabelText('Software'), '');
    await type(mapping.getByLabelText('Daily card'), 'Liabilities:Card:Daily');
    expect(updateCategory).not.toHaveBeenCalled();
    await saveChanges();
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(updateCategory).toHaveBeenCalledWith(2, {
      ledger_accounts: { other: 'Expenses:Other', studio: 'Expenses:Personal-Expense' },
    });
    expect(updateCategory).toHaveBeenCalledWith(1, { ledger_accounts: {} });
    expect(updateCategory).toHaveBeenCalledTimes(2);
    expect(updateImportAccount).toHaveBeenCalledWith(5, {
      ledgers: { household: 'Liabilities:Card:Daily', studio: 'Liabilities:Card:Daily' },
    });
    expect(replaceLedgerRoutes).not.toHaveBeenCalled();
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
    await type(screen.getByLabelText(/Books from/), '2026-11-15');
    await saveChanges();
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
    const sent = vi.mocked(replaceLedgerRoutes).mock.calls[0][0];
    expect(sent.find((r) => r.ledger === 'studio')).toMatchObject({
      takes: 'tagged',
      books_from: '2026-11-15',
    });
    expect(sent.find((r) => r.ledger === 'household')).not.toHaveProperty('books_from');
  });

  it('cannot save a tagged ledger until it has a tag and a contra', async () => {
    vi.mocked(getTags).mockResolvedValue({
      status: 'ok',
      tags: [{ id: 1, name: 'business', archived: false } as never],
    });
    await mount('household');
    const takes = section('What it takes');
    await pick(takes, /^Takes/, 'Transactions with a tag');
    await within(takes).findByText('Pick a tag to save.');
    expect(saveButton().disabled).toBe(true);
    await pick(takes, /^Tag/, '#business');
    expect(saveButton().disabled).toBe(true);
    await type(within(takes).getByLabelText(/Default contra account/), 'Equity:Owner');
    await saveChanges();
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
  });

  it('keeps a refused part unsaved, beside its field, and saves the rest', async () => {
    vi.mocked(replaceLedgerRoutes).mockRejectedValue(
      new ApiError(400, { error: 'not an account', field: 'routes[1].default_contra' }),
    );
    vi.mocked(setShowTransfers).mockImplementation(async () => {
      const ledgers = LEDGERS.map((l) => ({ ...l, show_transfers: l.name === 'studio' }));
      vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers });
      return { status: 'ok', ledgers };
    });
    await mount();
    const contra = screen.getByLabelText(/Default contra account/) as HTMLInputElement;
    await type(contra, 'nope');
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Show transfers in Transactions' }));
    await saveChanges();
    expect(await screen.findByText('not an account')).toBeTruthy();
    await waitFor(() =>
      expect(notifyError).toHaveBeenCalledWith(
        'Some changes to studio were not saved. What it takes: not an account',
        expect.anything(),
      ),
    );
    expect(contra.value).toBe('nope');
    expect(saveButton().disabled).toBe(false);
    // The transfers setting landed, so a second save sends only the route.
    await saveChanges();
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalledTimes(2));
    expect(setShowTransfers).toHaveBeenCalledTimes(1);
  });

  it('says so for a ledger that does not exist', async () => {
    render(LedgerDetail, { name: 'nowhere' });
    expect(await screen.findByText(/No ledger is named nowhere/)).toBeTruthy();
  });
});

describe('LedgerDetail saving over changes made elsewhere', () => {
  it("sends every other ledger's route, and its own unchanged fields, as stored now", async () => {
    await mount();
    vi.mocked(getLedgerRoutes).mockResolvedValue({
      ...ROUTES,
      routes: [
        { ...ROUTES.routes[0], default_contra: 'Equity:Changed' },
        { ...ROUTES.routes[1], default_contra: 'Equity:Also-Changed' },
      ],
    });
    await type(screen.getByLabelText(/Books from/), '2026-11-15');
    await saveChanges();
    await waitFor(() => expect(replaceLedgerRoutes).toHaveBeenCalled());
    const sent = vi.mocked(replaceLedgerRoutes).mock.calls[0][0];
    expect(sent.map((r) => r.default_contra)).toEqual(['Equity:Changed', 'Equity:Also-Changed']);
    expect(sent[1].books_from).toBe('2026-11-15');
  });

  it("keeps a row's accounts in other ledgers as stored now", async () => {
    await mount();
    vi.mocked(getCategories).mockResolvedValue({
      status: 'ok',
      categories: [CATEGORIES[0], { ...CATEGORIES[1], ledger_accounts: { other: 'Expenses:New' } }],
    });
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [ACCOUNTS[0], { ...ACCOUNTS[1], ledgers: { household: 'Assets:New' } }],
    });
    await type(screen.getByLabelText('Food › Groceries'), 'Expenses:Here');
    await type(screen.getByLabelText('Daily card'), 'Liabilities:Here');
    await saveChanges();
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(updateCategory).toHaveBeenCalledWith(2, {
      ledger_accounts: { other: 'Expenses:New', studio: 'Expenses:Here' },
    });
    expect(updateImportAccount).toHaveBeenCalledWith(5, {
      ledgers: { household: 'Assets:New', studio: 'Liabilities:Here' },
    });
  });

  it('keeps what is typed while a save runs', async () => {
    let finish = () => {};
    vi.mocked(updateCategory).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = () => resolve({ status: 'ok', category: CATEGORIES[1] });
        }),
    );
    await mount();
    const contra = screen.getByLabelText(/Default contra account/) as HTMLInputElement;
    const groceries = screen.getByLabelText('Food › Groceries') as HTMLInputElement;
    await type(screen.getByLabelText(/Books from/), '2026-11-15');
    await type(groceries, 'Expenses:First');
    await saveChanges();
    await waitFor(() => expect(updateCategory).toHaveBeenCalled());
    await type(contra, 'Equity:Typed-Later');
    await type(groceries, 'Expenses:Second');
    finish();
    await waitFor(() => expect(notifySuccess).toHaveBeenCalled());
    expect(contra.value).toBe('Equity:Typed-Later');
    expect(groceries.value).toBe('Expenses:Second');
    expect(saveButton().disabled).toBe(false);
  });
});

describe('LedgerDetail limits', () => {
  it('does not let the first ledger take nothing while no other ledger routes', async () => {
    vi.mocked(getLedgerRoutes).mockResolvedValue({ ...ROUTES, routes: [ROUTES.routes[0]] });
    await mount('household');
    await pick(section('What it takes'), /^Takes/, 'Nothing');
    expect(await screen.findByText(/Set another one first/)).toBeTruthy();
    expect(saveButton().disabled).toBe(true);
  });

  it('shows a cutover kept from when the ledger took something', async () => {
    vi.mocked(getLedgerSettings).mockResolvedValue({
      status: 'ok',
      ledgers: [LEDGERS[0], { ...LEDGERS[1], takes: 'none', tag: '', books_from: '2026-12-01' }],
    });
    vi.mocked(getLedgerRoutes).mockResolvedValue({ ...ROUTES, routes: [ROUTES.routes[0]] });
    await mount();
    await pick(section('What it takes'), /^Takes/, 'Everything');
    expect(await screen.findByLabelText(/Books from/)).toHaveProperty('value', '2026-12-01');
  });

  it('names every part that failed', async () => {
    vi.mocked(setShowTransfers).mockRejectedValue(new Error('server error'));
    vi.mocked(setTaxLedger).mockRejectedValue(new Error('server error'));
    vi.mocked(updateCategory).mockRejectedValue(new Error('not an account'));
    await mount();
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Show transfers in Transactions' }));
    await fireEvent.click(screen.getByRole('checkbox', { name: 'Use for tax calculations' }));
    await type(screen.getByLabelText('Food › Groceries'), 'nope');
    await saveChanges();
    await waitFor(() =>
      expect(notifyError).toHaveBeenCalledWith(
        'Some changes to studio were not saved. Show transfers, Use for tax calculations: server error; Food › Groceries: not an account',
        expect.anything(),
      ),
    );
  });
});

describe('LedgerDetail tax ledger', () => {
  it('moves "use for tax calculations" from another ledger on save', async () => {
    const before = LEDGERS.map((l) => ({ ...l, tax_ledger: l.name === 'household' }));
    vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: before });
    vi.mocked(setTaxLedger).mockImplementation(async () => {
      const ledgers = LEDGERS.map((l) => ({ ...l, tax_ledger: l.name === 'studio' }));
      vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers });
      return { status: 'ok', ledgers };
    });
    await mount();
    const taxes = section('Taxes');
    const box = within(taxes).getByRole('checkbox', {
      name: 'Use for tax calculations',
    }) as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(within(taxes).getByText('Now household. Turning this on moves it here.')).toBeTruthy();
    await fireEvent.click(box);
    expect(within(taxes).getByText('Saving moves it here from household.')).toBeTruthy();
    expect(setTaxLedger).not.toHaveBeenCalled();
    await saveChanges();
    expect(
      await within(taxes).findByRole('link', { name: /Choose which of its accounts/ }),
    ).toBeTruthy();
    expect(setTaxLedger).toHaveBeenCalledWith('studio', true);
    expect(box.checked).toBe(true);
    await waitFor(() => expect(saveButton().disabled).toBe(true));
  });
});
