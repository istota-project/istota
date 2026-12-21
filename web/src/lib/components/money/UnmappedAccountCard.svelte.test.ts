import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import UnmappedAccountCard from './UnmappedAccountCard.svelte';
import { ApiError, createImportAccount } from '$lib/money/api';
import { notifySuccess } from '@minot/ui/stores/notices';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  createImportAccount: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
}));

const onMapped = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(createImportAccount).mockResolvedValue({ status: 'ok', import_account: {} as never });
});

afterEach(() => cleanup());

function mount() {
  render(UnmappedAccountCard, {
    account: {
      source_account: 'Travel Card (Example Bank)',
      rows: 3,
      first_date: '2026-11-14',
      last_date: '2026-12-09',
    },
    source: 'fidelity-fullview-csv',
    household: 'main',
    otherLedgers: ['studio'],
    accountOptions: ['Liabilities:Card:Travel', 'Assets:Bank:Checking'],
    onMapped,
  });
}

describe('UnmappedAccountCard', () => {
  it('saves the household account, an override and the start date', async () => {
    mount();
    expect(screen.getByText(/3 rows/)).toBeTruthy();
    const save = screen.getByRole('button', { name: 'Save mapping' });
    expect(save).toHaveProperty('disabled', true);
    await fireEvent.input(screen.getByLabelText(/Label/), { target: { value: 'Travel card' } });
    await fireEvent.input(screen.getByLabelText(/^Account in main/), {
      target: { value: 'Liabilities:Card:Travel' },
    });
    await fireEvent.input(screen.getByLabelText(/Account in studio/), {
      target: { value: 'Equity:Owner-Contributions' },
    });
    await fireEvent.input(screen.getByLabelText(/Starts on/), { target: { value: '2026-12-01' } });
    await fireEvent.click(save);
    await waitFor(() => expect(onMapped).toHaveBeenCalled());
    expect(createImportAccount).toHaveBeenCalledWith({
      source: 'fidelity-fullview-csv',
      source_account: 'Travel Card (Example Bank)',
      label: 'Travel card',
      enabled: true,
      ledgers: { main: 'Liabilities:Card:Travel', studio: 'Equity:Owner-Contributions' },
      starts_on: '2026-12-01',
      monarch_account: '',
    });
    expect(notifySuccess).toHaveBeenCalled();
  });

  it("writes the account switched off for Don't import", async () => {
    mount();
    await fireEvent.click(screen.getByRole('button', { name: "Don't import this account" }));
    await waitFor(() => expect(onMapped).toHaveBeenCalled());
    expect(createImportAccount).toHaveBeenCalledWith({
      source: 'fidelity-fullview-csv',
      source_account: 'Travel Card (Example Bank)',
      label: '',
      enabled: false,
    });
  });

  it('puts a refused field beside its input and stays', async () => {
    vi.mocked(createImportAccount).mockRejectedValueOnce(
      new ApiError(400, { error: 'starts_on is a date like 2026-12-01', field: 'starts_on' }),
    );
    mount();
    await fireEvent.input(screen.getByLabelText(/^Account in main/), {
      target: { value: 'Liabilities:Card:Travel' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save mapping' }));
    expect(await screen.findByText('starts_on is a date like 2026-12-01')).toBeTruthy();
    expect(onMapped).not.toHaveBeenCalled();
  });
});

describe('UnmappedAccountCard, an account another source already imports', () => {
  const monarchCard = {
    id: 5,
    source: 'monarch-api',
    source_account: 'acct-1',
    label: 'Rewards Card (…5309)',
    starts_on: null,
    ends_on: null,
    monarch_account: '',
    enabled: true,
    currency: '',
    tags: [],
    ledgers: { main: 'Liabilities:Card:Rewards' },
    missing_ledgers: [],
  };

  it('offers its account and takes over from it on the first date', async () => {
    render(UnmappedAccountCard, {
      account: {
        source_account: 'Example …5309',
        rows: 10,
        first_date: '2026-11-02',
        last_date: '2026-11-26',
      },
      source: 'standard-csv',
      household: 'main',
      otherLedgers: [],
      accountOptions: [],
      importAccounts: [monarchCard],
      onMapped,
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Use its account' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Save mapping' }));
    await waitFor(() =>
      expect(createImportAccount).toHaveBeenCalledWith(
        expect.objectContaining({
          source: 'standard-csv',
          source_account: 'Example …5309',
          ledgers: { main: 'Liabilities:Card:Rewards' },
          starts_on: '2026-11-02',
          replaces: 5,
        }),
      ),
    );
  });

  it('offers nothing for an account whose digits match no other', () => {
    render(UnmappedAccountCard, {
      account: { source_account: 'Example …1234', rows: 1, first_date: '', last_date: '' },
      source: 'standard-csv',
      household: 'main',
      otherLedgers: [],
      accountOptions: [],
      importAccounts: [monarchCard],
      onMapped,
    });
    expect(screen.queryByRole('button', { name: 'Use its account' })).toBeNull();
  });
});
