import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import ImportAccountsCard from './ImportAccountsCard.svelte';
import {
  ApiError,
  createImportAccount,
  deleteImportAccount,
  getImportAccounts,
  getLedgerSettings,
  updateImportAccount,
  type ImportAccount,
  type LedgerSettingsRow,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  createImportAccount: vi.fn(),
  deleteImportAccount: vi.fn(),
  getImportAccounts: vi.fn(),
  getLedgerSettings: vi.fn(),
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
  bookings: { booked: 0, held: 0, removed: 0, diverged: 0 },
};

const LEDGERS: LedgerSettingsRow[] = ['main', 'studio'].map((name, i) => ({
  name,
  file: `${name}.beancount`,
  default: i === 0,
  archived_at: null,
  takes: i === 0 ? 'all' : 'none',
  tag: '',
  default_contra: '',
  hold_model_routing: true,
  counts: COUNTS,
}));

const CARD: ImportAccount = {
  id: 4,
  source: 'fidelity-fullview-csv',
  source_account: 'Travel Card (Example Bank)',
  label: 'Travel card',
  starts_on: '2026-12-01',
  monarch_account: 'Example Travel Card',
  enabled: true,
  ledgers: { main: 'Liabilities:Card:Travel', gone: 'Liabilities:Old' },
  missing_ledgers: ['gone'],
};

const SKIPPED: ImportAccount = {
  id: 5,
  source: 'fidelity-fullview-csv',
  source_account: 'Old Savings (Example Bank)',
  label: '',
  starts_on: null,
  monarch_account: '',
  enabled: false,
  ledgers: {},
  missing_ledgers: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getImportAccounts).mockResolvedValue({
    status: 'ok',
    import_accounts: [CARD, SKIPPED],
  });
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(createImportAccount).mockResolvedValue({ status: 'ok', import_account: CARD });
  vi.mocked(updateImportAccount).mockResolvedValue({ status: 'ok', import_account: CARD });
  vi.mocked(deleteImportAccount).mockResolvedValue({ status: 'ok', removed: true });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount() {
  render(ImportAccountsCard);
  await screen.findByRole('heading', { name: 'Travel card' });
}

async function menuItem(name: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

describe('ImportAccountsCard', () => {
  it('lists each account with its per-ledger accounts and cutover', async () => {
    await mount();
    const card = screen.getByRole('heading', { name: 'Travel card' }).closest('li')!;
    expect(within(card).getByText('Travel Card (Example Bank)')).toBeTruthy();
    expect(within(card).getByText('Liabilities:Card:Travel')).toBeTruthy();
    expect(within(card).getByText('2026-12-01')).toBeTruthy();
    expect(within(card).getByText('Example Travel Card')).toBeTruthy();
    expect(within(card).getByText('No such ledger')).toBeTruthy();
    // No label: the source account names it, and it is marked as skipped.
    const skipped = screen
      .getByRole('heading', { name: 'Old Savings (Example Bank)' })
      .closest('li')!;
    expect(within(skipped).getByText('Not imported')).toBeTruthy();
  });

  it('sends only what an edit changed, and the whole ledger map when it moved', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    await fireEvent.input(within(dialog).getByLabelText(/Account in studio/), {
      target: { value: 'Equity:Owner-Contributions' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([
      4,
      {
        ledgers: {
          main: 'Liabilities:Card:Travel',
          gone: 'Liabilities:Old',
          studio: 'Equity:Owner-Contributions',
        },
      },
    ]);
  });

  it('adds an account and puts a refused ledger account beside its input', async () => {
    vi.mocked(createImportAccount).mockRejectedValueOnce(
      new ApiError(400, { error: 'not an account', field: 'ledgers.main' }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Add account' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add import account' });
    await fireEvent.input(within(dialog).getByLabelText(/^Source account/), {
      target: { value: 'Daily Card (Example Bank)' },
    });
    await fireEvent.input(within(dialog).getByLabelText(/Account in main/), {
      target: { value: 'nope' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add account' }));
    expect(await within(dialog).findByText('not an account')).toBeTruthy();
    expect(vi.mocked(createImportAccount).mock.calls[0][0]).toMatchObject({
      source: 'fidelity-fullview-csv',
      source_account: 'Daily Card (Example Bank)',
      enabled: true,
      ledgers: { main: 'nope' },
      starts_on: null,
    });
  });

  it('deletes after confirming', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Delete'));
    const dialog = await screen.findByRole('dialog', { name: 'Delete import account' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteImportAccount).toHaveBeenCalledWith(4));
  });
});
