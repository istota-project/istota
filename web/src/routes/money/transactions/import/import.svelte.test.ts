import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  commitTransactionImport,
  getAccounts,
  getLedgerSettings,
  getTransactionImport,
  stageTransactionImport,
  undoTransactionImport,
  type BookingResult,
  type ImportBatch,
  type ImportCommitResult,
  type LedgerSettingsRow,
} from '$lib/money/api';
import { preview } from '$lib/components/money/importFixtures';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  commitTransactionImport: vi.fn(),
  getAccounts: vi.fn(),
  getLedgerSettings: vi.fn(),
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
  bookings: { booked: 0, held: 0, removed: 0, diverged: 0 },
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

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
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
});
