import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  commitTransactionImport,
  createImportAccount,
  getAccounts,
  getImportAccounts,
  getLedgerSettings,
  getRecentTransactionImports,
  getTransactionImport,
  stageTransactionImport,
  undoTransactionImport,
  type BookingResult,
  type ImportAccount,
  type ImportBatch,
  type ImportCommitResult,
  type LedgerSettingsRow,
} from '$lib/money/api';
import { preview } from '$lib/components/money/importFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  commitTransactionImport: vi.fn(),
  createImportAccount: vi.fn(),
  getAccounts: vi.fn(),
  getImportAccounts: vi.fn(),
  getLedgerSettings: vi.fn(),
  getRecentTransactionImports: vi.fn(),
  getTransactionImport: vi.fn(),
  retryTransactionImport: vi.fn(),
  stageTransactionImport: vi.fn(),
  undoTransactionImport: vi.fn(),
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
    name: 'main',
    file: 'main.beancount',
    default: true,
    archived_at: null,
    takes: 'all',
    tag: '',
    default_contra: '',
    hold_model_routing: true,
    counts: COUNTS,
  },
];

const BOOKING: BookingResult = {
  appended: 3,
  replaced: 0,
  unchanged: 0,
  removed: 0,
  held: 0,
  adopted: 0,
  diverged: 0,
  waiting_duplicates: 1,
  archived: {},
  missing: {},
  failed: {},
  warnings: [],
};

const COMMITTED_AT = '2026-12-12T10:00:00Z';

function batch(over: Partial<ImportBatch> = {}): ImportBatch {
  return {
    id: 7,
    source: 'fidelity-fullview-csv',
    source_label: 'Fidelity Full View',
    kind: 'file',
    filename: 'Transactions_example.csv',
    sha256: 'abc',
    state: 'staged',
    model_state: '',
    created_at: COMMITTED_AT,
    committed_at: null,
    counts: {},
    model: null,
    ...over,
  };
}

const RESULT: ImportCommitResult = {
  batch_id: 7,
  inserted: 4,
  already_imported: 0,
  before_start: 0,
  not_imported: 0,
  possible_duplicates: 1,
  uncategorized: 1,
  by_method: { rule: 1, seed: 2, none: 1 },
  parse_errors: [],
  booking: BOOKING,
};

function committed(model_state: ImportBatch['model_state'], model: ImportBatch['model']) {
  return batch({ state: 'committed', committed_at: COMMITTED_AT, model_state, model });
}

const MONARCH_CARD: ImportAccount = {
  id: 5,
  source: 'monarch-api',
  source_account: 'acct-101',
  label: 'Example Daily Card',
  starts_on: null,
  ends_on: null,
  monarch_account: '',
  enabled: true,
  business: false,
  ledgers: { main: 'Liabilities:Card:Daily' },
  missing_ledgers: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(getRecentTransactionImports).mockResolvedValue({ status: 'ok', batches: [] });
  vi.mocked(getImportAccounts).mockResolvedValue({
    status: 'ok',
    import_accounts: [MONARCH_CARD],
  });
  vi.mocked(getAccounts).mockResolvedValue({
    status: 'ok',
    accounts: [{ account: 'Liabilities:Card:Daily', 'sum(position)': '' }],
  });
  // Every account in the batch already mapped, so the commit is offered.
  vi.mocked(stageTransactionImport).mockResolvedValue({
    status: 'ok',
    batch_id: 7,
    batch: batch(),
    preview: preview({ unmapped_accounts: [] }),
  });
  vi.mocked(undoTransactionImport).mockResolvedValue({
    status: 'ok',
    result: { batch_id: 7, state: 'undone', deleted: 4, kept: [], failed: {} },
  });
});

afterEach(async () => {
  vi.useRealTimers();
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
});

async function dropFile() {
  const input = document.querySelector('input[type="file"]') as HTMLInputElement;
  const file = new File(['Description,Date\n'], 'Transactions_example.csv', { type: 'text/csv' });
  Object.defineProperty(input, 'files', { value: [file], configurable: true });
  await fireEvent.change(input);
}

describe('the transaction import page', () => {
  it('stages a dropped file and shows its preview', async () => {
    render(Page);
    await dropFile();
    expect(await screen.findByText('CODEHOST INC')).toBeTruthy();
    expect(stageTransactionImport).toHaveBeenCalledTimes(1);
    // 4 new and 1 possible duplicate are what a commit would store.
    expect(screen.getByRole('button', { name: 'Import 5 transactions' })).toBeTruthy();
  });

  it('holds the commit while an account is unmapped', async () => {
    vi.mocked(stageTransactionImport).mockResolvedValue({
      status: 'ok',
      batch_id: 7,
      batch: batch(),
      preview: preview(),
    });
    render(Page);
    await dropFile();
    expect(await screen.findByText('Travel Card (Example Bank)')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Import 5 transactions' })).toHaveProperty(
      'disabled',
      true,
    );
  });

  it('follows the classifier every two seconds and stops once it is done', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date(Date.parse(COMMITTED_AT) + 60_000));
    vi.mocked(commitTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: committed('pending', { pending: 3, done: 0, failed: 0, updated: 0 }),
      result: RESULT,
      mapped_accounts: [],
      classifier_queued: true,
    });
    vi.mocked(getTransactionImport)
      .mockResolvedValueOnce({
        status: 'ok',
        batch: committed('running', { pending: 1, done: 2, failed: 0, updated: 1 }),
        preview: null,
      })
      .mockResolvedValueOnce({
        status: 'ok',
        batch: committed('done', { pending: 0, done: 3, failed: 0, updated: 2 }),
        preview: null,
      });

    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    expect(await screen.findByText('4 imported · 2 to review')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain('Classifier refining 3 transactions…');
    expect(getTransactionImport).not.toHaveBeenCalled();

    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(getTransactionImport).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.getByRole('status').textContent).toContain('Classified 2 of 3; continuing…'),
    );

    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(getTransactionImport).toHaveBeenCalledTimes(2);
    await waitFor(() =>
      expect(screen.getByRole('status').textContent).toContain(
        'Classifier updated 2 transactions.',
      ),
    );

    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(getTransactionImport).toHaveBeenCalledTimes(2);
  });

  it('shows no classifier line when none was queued', async () => {
    vi.mocked(commitTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: committed('', null),
      result: RESULT,
      mapped_accounts: [],
      classifier_queued: false,
    });
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    expect(await screen.findByText('4 imported · 2 to review')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
    expect(getTransactionImport).not.toHaveBeenCalled();
  });

  it('names the accounts a refused commit still needs mapped', async () => {
    vi.mocked(commitTransactionImport).mockRejectedValue(
      new ApiError(409, {
        error: 'unmapped accounts',
        unmapped_accounts: ['Travel Card (Example Bank)'],
      }),
    );
    vi.mocked(getTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: batch(),
      preview: preview({ unmapped_accounts: [] }),
    });
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    expect(
      await screen.findByText('Map these accounts first: Travel Card (Example Bank).'),
    ).toBeTruthy();
  });

  it('undoes a committed import after confirming', async () => {
    vi.mocked(commitTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: committed('', null),
      result: RESULT,
      mapped_accounts: [],
      classifier_queued: false,
    });
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Undo import' }));
    const dialog = await screen.findByRole('dialog', { name: 'Undo import' });
    await fireEvent.click(
      Array.from(dialog.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Undo import',
      )!,
    );
    await waitFor(() => expect(undoTransactionImport).toHaveBeenCalledWith(7));
  });

  it('lists recent imports, with Undo only for a file', async () => {
    vi.mocked(getRecentTransactionImports).mockResolvedValue({
      status: 'ok',
      batches: [
        batch({
          id: 12,
          kind: 'sync',
          source: 'monarch-api',
          source_label: 'Monarch',
          filename: '',
          state: 'committed',
          committed_at: COMMITTED_AT,
          counts: { inserted: 9 },
        }),
        batch({
          id: 11,
          state: 'committed',
          committed_at: COMMITTED_AT,
          counts: { inserted: 4, uncategorized: 1 },
        }),
      ],
    });
    render(Page);
    expect(await screen.findByText(/Monarch sync ·/)).toBeTruthy();
    expect(screen.getByText(/9 imported/)).toBeTruthy();
    expect(screen.queryByLabelText('More for Monarch')).toBeNull();
    expect(screen.getByText(/A Monarch sync or backfill cannot be undone/)).toBeTruthy();
    await fireEvent.keyDown(screen.getByLabelText('More for Transactions_example.csv'), {
      key: 'Enter',
    });
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Undo import' }));
    const dialog = await screen.findByRole('dialog', { name: 'Undo import' });
    await fireEvent.click(
      Array.from(dialog.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Undo import',
      )!,
    );
    await waitFor(() => expect(undoTransactionImport).toHaveBeenCalledWith(11));
    await waitFor(() => expect(getRecentTransactionImports).toHaveBeenCalledTimes(2));
  });

  it('maps a new account that replaces a Monarch account from its start date', async () => {
    vi.mocked(createImportAccount).mockResolvedValue({
      status: 'ok',
      import_account: { ...MONARCH_CARD, id: 9, source: 'fidelity-fullview-csv' },
    });
    vi.mocked(stageTransactionImport).mockResolvedValue({
      status: 'ok',
      batch_id: 7,
      batch: batch(),
      preview: preview(),
    });
    vi.mocked(getTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: batch(),
      preview: preview({ unmapped_accounts: [] }),
    });
    render(Page);
    await dropFile();
    const account = await screen.findByLabelText(/Account in main/);
    await fireEvent.input(account, { target: { value: 'Liabilities:Card:Travel' } });
    await fireEvent.input(screen.getByLabelText(/Starts on/), {
      target: { value: '2026-12-01' },
    });
    const trigger = screen.getByRole('button', { name: /^Replaces/ });
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const choice = await screen.findByRole('option', { name: /Example Daily Card/ });
    await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(choice);
    await fireEvent.click(screen.getByRole('button', { name: 'Save mapping' }));
    await waitFor(() =>
      expect(createImportAccount).toHaveBeenCalledWith(
        expect.objectContaining({ starts_on: '2026-12-01', replaces: 5 }),
      ),
    );
  });
});
