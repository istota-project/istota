import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import MonarchSwitch from './MonarchSwitch.svelte';
import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
import {
  ApiError,
  applyMonarchSwitch,
  createImportAccount,
  getCategories,
  getLedgerSettings,
  getMonarchIntake,
  getTags,
  getTransactionRules,
  planMonarchSwitch,
  updateImportAccount,
  updateTransactionRule,
  type ImportAccount,
  type LedgerSettingsRow,
  type MonarchIntakeState,
  type SwitchAccountProposal,
  type SwitchPlan,
  type TransactionRule,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchSwitch: vi.fn(),
  createImportAccount: vi.fn(),
  getCategories: vi.fn(),
  getLedgerSettings: vi.fn(),
  getMonarchIntake: vi.fn(),
  getTags: vi.fn(),
  getTransactionRules: vi.fn(),
  planMonarchSwitch: vi.fn(),
  updateImportAccount: vi.fn(),
  updateTransactionRule: vi.fn(),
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

// Named so that a hard-coded "household" or "business" in the text shows.
const LEDGERS: LedgerSettingsRow[] = [
  { name: 'home', takes: 'all' as const, tag: '' },
  { name: 'studio', takes: 'tagged' as const, tag: 'studio' },
].map(({ name, takes, tag }, i) => ({
  name,
  file: `${name}.beancount`,
  default: i === 0,
  archived_at: null,
  takes,
  tag,
  default_contra: '',
  hold_model_routing: true,
  tax_ledger: false,
  show_transfers: false,
  counts: COUNTS,
}));

const LEGACY: MonarchIntakeState = {
  status: 'ok',
  intake_mode: 'profiles',
  connected: true,
  conversion: { applied: false, convertible: 3 },
  backfill_through: null,
};

const CHECKING: SwitchAccountProposal = {
  source_account: 'acc-1',
  label: 'Example Checking',
  seen: true,
  import_account_id: 4,
  enabled: true,
  ledgers: { home: 'Assets:Checking' },
  suggested: [],
  ready: true,
};

const CARD: SwitchAccountProposal = {
  source_account: 'acc-2',
  label: 'Example Card',
  seen: true,
  import_account_id: null,
  enabled: null,
  ledgers: { home: 'Liabilities:ExampleCard', studio: 'Liabilities:Card' },
  suggested: ['home', 'studio'],
  ready: false,
};

function plan(over: Partial<SwitchPlan> = {}): SwitchPlan {
  return {
    status: 'ok',
    dry_run: true,
    ready: true,
    problems: [],
    notices: [],
    cutover: '2026-12-10',
    household: 'home',
    routes: [
      {
        ledger: 'home',
        takes: 'all',
        tag: '',
        default_contra: '',
        hold_model_routing: true,
        books_from: null,
        adopts_profile: '',
        changes: [],
      },
      {
        ledger: 'studio',
        takes: 'tagged',
        tag: 'studio',
        default_contra: 'Equity:Owner-Contributions',
        hold_model_routing: true,
        books_from: '2026-12-10',
        adopts_profile: 'studio',
        changes: [],
      },
    ],
    accounts: [CHECKING],
    include_rules: [{ tag: 'Studio', adds: ['studio'] }],
    rescope: [],
    first_sync: { fetched: 42 },
    resync: { rows: 0 },
    ...over,
  };
}

function importAccount(id: number, account: SwitchAccountProposal): ImportAccount {
  return {
    id,
    source: 'monarch-api',
    source_account: account.source_account ?? '',
    label: account.label,
    starts_on: null,
    ends_on: null,
    monarch_account: '',
    enabled: true,
    currency: '',
    tags: [],
    ledgers: account.ledgers,
    missing_ledgers: [],
  };
}

function rule(over: Partial<TransactionRule> = {}): TransactionRule {
  return {
    id: 7,
    name: 'Studio software',
    source: '',
    priority: 100,
    enabled: true,
    origin: 'user',
    note: '',
    hint: false,
    conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
    actions: [],
    created_at: '',
    updated_at: '',
    ...over,
  };
}

function localToday(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchIntake).mockResolvedValue(LEGACY);
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(planMonarchSwitch).mockResolvedValue(plan());
  vi.mocked(applyMonarchSwitch).mockResolvedValue({
    status: 'ok',
    dry_run: false,
    intake_mode: 'store',
    cutover: '2026-12-10',
    household: 'home',
    notices: [],
  });
  vi.mocked(createImportAccount).mockResolvedValue({
    status: 'ok',
    import_account: importAccount(9, CARD),
  });
  vi.mocked(updateImportAccount).mockResolvedValue({
    status: 'ok',
    import_account: importAccount(4, CHECKING),
  });
  vi.mocked(getTransactionRules).mockResolvedValue({ status: 'ok', rules: [] });
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: [] });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: [] });
  vi.mocked(updateTransactionRule).mockImplementation(async (id, input) => ({
    status: 'ok',
    rule: rule({ ...input, id }),
  }));
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

/** Mounts and waits for the check the page runs on its own. */
async function mount() {
  render(MonarchSwitch);
  await screen.findByText(/The first sync reads 42 recent transactions/);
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

async function confirmSwitch(): Promise<HTMLElement> {
  await fireEvent.click(screen.getByRole('button', { name: 'Switch to the store' }));
  const dialog = await screen.findByRole('dialog', { name: 'Switch Monarch to the store' });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Switch' }));
  return dialog;
}

describe('MonarchSwitch', () => {
  it('checks on arrival with the ledger that takes everything, and names the ledgers', async () => {
    await mount();
    expect(planMonarchSwitch).toHaveBeenCalledTimes(1);
    expect(planMonarchSwitch).toHaveBeenCalledWith({ cutover: localToday(), household: 'home' });
    expect(screen.queryByRole('button', { name: 'Dry run' })).toBeNull();

    expect(screen.getByText(/each book straight into an account in\s+studio/)).toBeTruthy();
    expect(screen.getByText(/so\s+home can book it too/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Review and convert' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers/convert',
    );
    expect(screen.getByText('2. Give each Monarch account its account in home')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/household|business/i);

    expect(screen.getByText('every Monarch transaction', { exact: false })).toBeTruthy();
    expect(
      screen.getByText(
        /transactions tagged #studio from 2026-12-10 on, keeping what it already has/,
      ),
    ).toBeTruthy();
    // Nothing names a ledger, so there is no rules step and the switch is step 3.
    expect(screen.queryByText('3. Pick a ledger for these rules')).toBeNull();
    expect(screen.getByText('3. Switch')).toBeTruthy();
  });

  it('marks the categories done once the conversion is applied', async () => {
    vi.mocked(getMonarchIntake).mockResolvedValue({
      ...LEGACY,
      conversion: { applied: true, convertible: 0 },
    });
    await mount();
    expect(screen.getByText(/are categories now/)).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Review and convert' })).toBeNull();
  });

  it('fills in the suggestions, then creates a new import account, updates one and checks again', async () => {
    vi.mocked(planMonarchSwitch)
      .mockResolvedValueOnce(plan({ ready: false, accounts: [CHECKING, CARD] }))
      .mockResolvedValueOnce(plan({ accounts: [CHECKING, { ...CARD, ready: true }] }));
    await mount();
    expect(screen.getByRole('columnheader', { name: 'In home' })).toBeTruthy();
    expect(screen.getByRole('columnheader', { name: 'In studio' })).toBeTruthy();
    expect((screen.getByLabelText('Example Card in home') as HTMLInputElement).value).toBe(
      'Liabilities:ExampleCard',
    );
    expect((screen.getByLabelText('Example Card in studio') as HTMLInputElement).value).toBe(
      'Liabilities:Card',
    );
    // The stored account is saved already; the suggested one is not.
    expect(screen.getByRole('button', { name: 'Save 1 account' })).toBeTruthy();

    await fireEvent.input(screen.getByLabelText('Example Checking in home'), {
      target: { value: 'Assets:Bank:Checking' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save 2 accounts' }));

    await waitFor(() => expect(planMonarchSwitch).toHaveBeenCalledTimes(2));
    expect(updateImportAccount).toHaveBeenCalledWith(4, {
      label: 'Example Checking',
      ledgers: { home: 'Assets:Bank:Checking' },
    });
    expect(createImportAccount).toHaveBeenCalledWith({
      source: 'monarch-api',
      source_account: 'acc-2',
      label: 'Example Card',
      enabled: true,
      ledgers: { home: 'Liabilities:ExampleCard', studio: 'Liabilities:Card' },
    });
    expect(notifySuccess).toHaveBeenCalledWith('Saved 2 accounts', expect.anything());
    expect(await screen.findByRole('button', { name: 'All saved' })).toBeTruthy();
    expect(screen.getByText('2 of 2 saved')).toBeTruthy();
  });

  it('refuses to save an account with no account in the ledger that takes everything', async () => {
    vi.mocked(planMonarchSwitch).mockResolvedValue(plan({ ready: false, accounts: [CARD] }));
    await mount();
    await fireEvent.input(screen.getByLabelText('Example Card in home'), {
      target: { value: ' ' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save 1 account' }));
    await waitFor(() => expect(planMonarchSwitch).toHaveBeenCalledTimes(2));
    expect(createImportAccount).not.toHaveBeenCalled();
    const row = screen.getByLabelText('Example Card in home').closest('tr')!;
    expect(within(row).getByText('Fill in the home account.')).toBeTruthy();
  });

  it('asks for a ledger for each rule that names none, and scopes its skips and bookings', async () => {
    const ledgerless = plan({
      ready: false,
      problems: [
        {
          precondition: 'ledgerless_rules',
          message: '1 enabled rule(s) name no ledger',
          rule_ids: [7],
        },
      ],
    });
    vi.mocked(planMonarchSwitch).mockResolvedValueOnce(ledgerless).mockResolvedValueOnce(plan());
    vi.mocked(getTransactionRules).mockResolvedValue({
      status: 'ok',
      rules: [
        rule({
          actions: [
            { type: 'skip' },
            { type: 'book', slot: 'posting', account: 'Expenses:Software' },
            { type: 'book', ledger: 'home', slot: 'posting', account: 'Expenses:Apps' },
            { type: 'notes', notes: 'work' },
          ],
        }),
        rule({ id: 8, name: 'Not asked about' }),
      ],
    });
    await mount();
    expect(await screen.findByText('3. Pick a ledger for these rules')).toBeTruthy();
    expect(screen.getByText('4. Switch')).toBeTruthy();
    expect(screen.getByText('Studio software')).toBeTruthy();
    expect(screen.queryByText('Not asked about')).toBeNull();
    // The step handles it, so the switch does not list it as well.
    expect(screen.queryByText('Not ready to switch')).toBeNull();

    const save = screen.getByRole('button', { name: 'Save' });
    expect(save).toHaveProperty('disabled', true);
    await pick(/^Ledger for rule 7/, 'studio');
    await fireEvent.click(save);

    await waitFor(() => expect(updateTransactionRule).toHaveBeenCalled());
    expect(updateTransactionRule).toHaveBeenCalledWith(7, {
      name: 'Studio software',
      source: '',
      priority: 100,
      enabled: true,
      note: '',
      hint: false,
      conditions: [{ field: 'description', op: 'contains', value: 'GITHUB' }],
      actions: [
        { type: 'skip', ledger: 'studio' },
        { type: 'book', slot: 'posting', account: 'Expenses:Software', ledger: 'studio' },
        { type: 'book', ledger: 'home', slot: 'posting', account: 'Expenses:Apps' },
        { type: 'notes', notes: 'work' },
      ],
    });
    await waitFor(() => expect(planMonarchSwitch).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText('3. Pick a ledger for these rules')).toBeNull());
  });

  it('keeps the switch off until the check is clean, and says how to fix what is not', async () => {
    vi.mocked(planMonarchSwitch).mockResolvedValue(
      plan({
        ready: false,
        problems: [
          {
            precondition: 'profiles',
            message: 'each Monarch profile must book into its own ledger',
          },
        ],
      }),
    );
    await mount();
    // The server writes it lowercase-first; shown alone, it starts a sentence.
    expect(screen.getByText('Each Monarch profile must book into its own ledger')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open Ledgers' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers',
    );
    expect(screen.getByText(/Finish the steps above first/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Switch to the store' })).toHaveProperty(
      'disabled',
      true,
    );
  });

  it('checks again for the ledger picked to take everything', async () => {
    await mount();
    await pick(/^Ledger that takes everything/, 'studio');
    await waitFor(() =>
      expect(planMonarchSwitch).toHaveBeenLastCalledWith({
        cutover: localToday(),
        household: 'studio',
      }),
    );
  });

  it('switches after confirming and then says the switch is done', async () => {
    vi.mocked(getMonarchIntake)
      .mockResolvedValueOnce(LEGACY)
      .mockResolvedValueOnce({ ...LEGACY, intake_mode: 'store' });
    await mount();
    const button = screen.getByRole('button', { name: 'Switch to the store' });
    expect(button).toHaveProperty('disabled', false);
    await confirmSwitch();
    await waitFor(() =>
      expect(applyMonarchSwitch).toHaveBeenCalledWith({ cutover: localToday(), household: 'home' }),
    );
    expect(notifySuccess).toHaveBeenCalledWith(
      'Monarch now syncs into the transaction store',
      expect.anything(),
    );
    expect(await screen.findByText('Monarch syncs into the store')).toBeTruthy();
    expect(planMonarchSwitch).toHaveBeenCalledTimes(1);
  });

  it('warns when booking the stored transactions again did not finish', async () => {
    vi.mocked(applyMonarchSwitch).mockResolvedValueOnce({
      status: 'partial',
      error: 'OSError: disk full',
      dry_run: false,
      intake_mode: 'store',
      cutover: '2026-12-10',
      household: 'home',
      notices: [],
    });
    await mount();
    await confirmSwitch();
    await waitFor(() => expect(notifyWarning).toHaveBeenCalled());
    expect(vi.mocked(notifyWarning).mock.calls[0][0]).toMatch(/The next sync finishes it/);
    expect(notifySuccess).not.toHaveBeenCalled();
  });

  it('keeps the dialog open with the problems when the switch is refused', async () => {
    vi.mocked(applyMonarchSwitch).mockRejectedValueOnce(
      new ApiError(409, {
        error: 'refused',
        problems: [{ precondition: 'accounts', message: 'map each Monarch account first' }],
      }),
    );
    await mount();
    const dialog = await confirmSwitch();
    expect(await within(dialog).findByText('Map each Monarch account first')).toBeTruthy();
    expect(
      within(dialog).getByText(/The home ledger books every transaction, so it needs/),
    ).toBeTruthy();
  });

  it('shows a refused start date as a sentence beside its field, and checks a new one', async () => {
    vi.mocked(planMonarchSwitch).mockRejectedValueOnce(
      new ApiError(400, {
        error:
          'cutover must be on or before today: neither the old sync nor the store would book the days in between',
        field: 'cutover',
      }),
    );
    render(MonarchSwitch);
    expect(await screen.findByText(/^Cutover must be on or before today/)).toBeTruthy();
    expect(screen.queryByText('Could not check Monarch')).toBeNull();
    const date = screen.getByLabelText(/Start date/);
    await fireEvent.input(date, { target: { value: '2026-12-01' } });
    await fireEvent.change(date);
    await waitFor(() =>
      expect(planMonarchSwitch).toHaveBeenLastCalledWith({
        cutover: '2026-12-01',
        household: 'home',
      }),
    );
    await waitFor(() =>
      expect(screen.queryByText(/^Cutover must be on or before today/)).toBeNull(),
    );
  });

  it('says the switch is done once Monarch syncs into the store, and checks nothing', async () => {
    vi.mocked(getMonarchIntake).mockResolvedValue({
      ...LEGACY,
      intake_mode: 'store',
      conversion: { applied: true, convertible: 0 },
      backfill_through: '2025-06-30',
    });
    render(MonarchSwitch);
    expect(await screen.findByText('Monarch syncs into the store')).toBeTruthy();
    expect(planMonarchSwitch).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Switch to the store' })).toBeNull();
  });
});
