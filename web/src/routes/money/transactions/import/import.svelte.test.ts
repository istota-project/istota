import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  cancelConversion,
  commitTransactionImport,
  discardTransactionImport,
  createImportAccount,
  getAccounts,
  getConversion,
  getImportAccounts,
  getLedgerSettings,
  getRecentTransactionImports,
  getTransactionImport,
  stageConversion,
  stageTransactionImport,
  undoTransactionImport,
  type BookingResult,
  type Conversion,
  type ImportAccount,
  type ImportBatch,
  type ImportCommitResult,
  type LedgerSettingsRow,
} from '$lib/money/api';
import { answerFetch, STALLED } from '$lib/test/fetchAnswers';
import { preview } from '$lib/components/money/importFixtures';
import { notifyError, notifyWarning } from '@minot/ui/stores/notices';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  cancelConversion: vi.fn(),
  commitTransactionImport: vi.fn(),
  createImportAccount: vi.fn(),
  discardTransactionImport: vi.fn(),
  getAccounts: vi.fn(),
  getConversion: vi.fn(),
  getImportAccounts: vi.fn(),
  getLedgerSettings: vi.fn(),
  getRecentTransactionImports: vi.fn(),
  getTransactionImport: vi.fn(),
  retryTransactionImport: vi.fn(),
  stageConversion: vi.fn(),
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
    tax_ledger: false,
    show_transfers: false,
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
  currency: '',
  tags: [],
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
  vi.mocked(discardTransactionImport).mockResolvedValue({
    status: 'ok',
    result: { batch_id: 7, state: 'deleted', deleted: 0, kept: [], failed: {} },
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
    expect(screen.getByRole('button', { name: 'Map the new account first' })).toHaveProperty(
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

  it('keeps following the classifier past a read nobody answers', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date(Date.parse(COMMITTED_AT) + 60_000));
    vi.mocked(commitTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: committed('pending', { pending: 3, done: 0, failed: 0, updated: 0 }),
      result: RESULT,
      mapped_accounts: [],
      classifier_queued: true,
    });
    const real = await vi.importActual<typeof import('$lib/money/api')>('$lib/money/api');
    vi.mocked(getTransactionImport).mockImplementation(real.getTransactionImport);
    answerFetch(STALLED, {
      status: 'ok',
      batch: committed('done', { pending: 0, done: 3, failed: 0, updated: 2 }),
      preview: null,
    });
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    await screen.findByText('4 imported · 2 to review');
    await act(() => vi.advanceTimersByTimeAsync(15_000));
    await waitFor(() =>
      expect(screen.getByRole('status').textContent).toContain(
        'Classifier updated 2 transactions.',
      ),
    );
    vi.unstubAllGlobals();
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

const HINT = 'Example Bank …0042';

function conversion(over: Partial<Conversion> = {}): Conversion {
  return {
    id: 31,
    filename: 'Checking.csv',
    kind: 'delimited',
    state: 'done',
    method: 'model_layout',
    label: 'Example Bank checking CSV',
    layout_id: null,
    error: '',
    batch_id: null,
    created_at: COMMITTED_AT,
    started_at: COMMITTED_AT,
    finished_at: COMMITTED_AT,
    checks: {
      rows: 3,
      errors: [{ line: 9, column: 'Amount', message: 'Not an amount' }],
      first_date: '2026-11-02',
      last_date: '2026-11-05',
      outflow_count: 2,
      outflow_total: '-90.62',
      inflow_count: 1,
      inflow_total: '2450.00',
      balance_check: 'consistent',
      accounts_in_file: false,
      account_hint: HINT,
      warnings: [],
    },
    accounts_in_file: false,
    account_hint: HINT,
    rows: [
      { date: '2026-11-02', amount: '-4.50', description: 'RIVERSIDE COFFEE 123', account: '' },
      { date: '2026-11-03', amount: '-86.12', description: 'EXAMPLE GROCERY', account: '' },
      { date: '2026-11-05', amount: '2450.00', description: 'PAYROLL EXAMPLE INC', account: '' },
    ],
    previously_imported_at: null,
    ...over,
  };
}

function answerWith(c: Conversion) {
  vi.mocked(stageTransactionImport).mockResolvedValue({ status: 'ok', conversion: c });
}

function tile(label: string): string {
  return screen.getByText(label).parentElement?.textContent ?? '';
}

describe('an import previewed and not committed', () => {
  const DAY = 86_400_000;

  function waitingFor(...waiting: ImportBatch[]) {
    vi.mocked(getRecentTransactionImports).mockResolvedValue({
      status: 'ok',
      batches: [],
      waiting,
    });
  }

  function staged(over: Partial<ImportBatch> = {}) {
    return batch({
      counts: { rows: 61 },
      expires_at: new Date(Date.now() + DAY / 2).toISOString(),
      ...over,
    });
  }

  async function confirmDiscard() {
    const dialog = await screen.findByRole('dialog', { name: 'Discard import' });
    await fireEvent.click(
      Array.from(dialog.querySelectorAll('button')).find(
        (b) => b.textContent?.trim() === 'Discard import',
      )!,
    );
  }

  it('is listed with its size and when it goes, and nothing is listed without one', async () => {
    waitingFor(
      staged(),
      staged({ id: 8, filename: 'Old.csv', expires_at: '2026-12-01T00:00:00Z' }),
    );
    render(Page);
    expect(await screen.findByText('Waiting to be imported')).toBeTruthy();
    expect(screen.getByText(/61 rows · previewed.*kept until/s)).toBeTruthy();
    expect(screen.getByText(/expired, removed at the next daily cleanup/)).toBeTruthy();
    cleanup();
    waitingFor();
    render(Page);
    expect(await screen.findByText('Nothing imported yet.')).toBeTruthy();
    expect(screen.queryByText('Waiting to be imported')).toBeNull();
  });

  it('opens the same preview, commits it, and Back leaves it waiting', async () => {
    waitingFor(staged());
    vi.mocked(getTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: staged(),
      preview: preview({ unmapped_accounts: [] }),
    });
    vi.mocked(commitTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: committed('', null),
      result: RESULT,
      mapped_accounts: [],
      classifier_queued: false,
    });
    render(Page);
    const name = 'Continue with Transactions_example.csv';
    await fireEvent.click(await screen.findByRole('button', { name }));
    expect(await screen.findByText('CODEHOST INC')).toBeTruthy();
    expect(getTransactionImport).toHaveBeenCalledWith(7);
    await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    await fireEvent.click(await screen.findByRole('button', { name }));
    expect(discardTransactionImport).not.toHaveBeenCalled();
    await fireEvent.click(await screen.findByRole('button', { name: 'Import 5 transactions' }));
    await waitFor(() => expect(commitTransactionImport).toHaveBeenCalledWith(7));
    expect(stageTransactionImport).not.toHaveBeenCalled();
  });

  it('says so when it was swept or committed before Continue', async () => {
    waitingFor(staged());
    vi.mocked(getTransactionImport).mockRejectedValueOnce(
      new ApiError(404, { error: 'no import batch 7' }),
    );
    render(Page);
    const name = 'Continue with Transactions_example.csv';
    await fireEvent.click(await screen.findByRole('button', { name }));
    await waitFor(() =>
      expect(notifyWarning).toHaveBeenCalledWith(
        expect.stringMatching(/no longer waiting/),
        expect.anything(),
      ),
    );
    vi.mocked(getTransactionImport).mockResolvedValueOnce({
      status: 'ok',
      batch: committed('', null),
      preview: null,
    });
    await fireEvent.click(await screen.findByRole('button', { name }));
    await waitFor(() =>
      expect(notifyWarning).toHaveBeenCalledWith(
        expect.stringMatching(/already committed/),
        expect.anything(),
      ),
    );
    expect(screen.queryByText('Preview')).toBeNull();
  });

  it('is continued in place of a file that was refused', async () => {
    waitingFor(staged());
    vi.mocked(getTransactionImport).mockResolvedValue({
      status: 'ok',
      batch: staged(),
      preview: preview({ unmapped_accounts: [] }),
    });
    vi.mocked(stageTransactionImport).mockRejectedValueOnce(
      new ApiError(400, { error: 'nothing reads this file' }),
    );
    render(Page);
    await dropFile();
    expect(await screen.findByText('nothing reads this file')).toBeTruthy();
    await fireEvent.click(
      await screen.findByRole('button', { name: 'Continue with Transactions_example.csv' }),
    );
    expect(await screen.findByText('CODEHOST INC')).toBeTruthy();
  });

  it('is discarded only after confirming, and never through the undo', async () => {
    waitingFor(staged());
    render(Page);
    await fireEvent.click(
      await screen.findByRole('button', { name: 'Discard Transactions_example.csv' }),
    );
    expect(discardTransactionImport).not.toHaveBeenCalled();
    await confirmDiscard();
    await waitFor(() => expect(discardTransactionImport).toHaveBeenCalledWith(7));
    await waitFor(() => expect(getRecentTransactionImports).toHaveBeenCalledTimes(2));
    expect(undoTransactionImport).not.toHaveBeenCalled();
  });

  it('keeps one committed elsewhere, whether from the list or from Cancel', async () => {
    waitingFor(staged());
    vi.mocked(discardTransactionImport).mockRejectedValue(
      new ApiError(409, { error: 'import batch 7 is committed, not staged' }),
    );
    render(Page);
    await fireEvent.click(
      await screen.findByRole('button', { name: 'Discard Transactions_example.csv' }),
    );
    await confirmDiscard();
    await waitFor(() =>
      expect(notifyWarning).toHaveBeenCalledWith(
        expect.stringMatching(/already committed, so it was kept/),
        expect.anything(),
      ),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    vi.mocked(notifyWarning).mockClear();
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(notifyWarning).toHaveBeenCalledTimes(1));
    expect(undoTransactionImport).not.toHaveBeenCalled();
  });
});

describe('a statement that needs converting', () => {
  it('follows a pending conversion every two seconds until it is done', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answerWith(
      conversion({ state: 'pending', method: '', checks: {}, rows: [], account_hint: '' }),
    );
    vi.mocked(getConversion)
      .mockResolvedValueOnce({
        status: 'ok',
        conversion: conversion({ state: 'running', method: '', checks: {}, rows: [] }),
      })
      .mockResolvedValueOnce({ status: 'ok', conversion: conversion() });

    render(Page);
    await dropFile();
    expect(await screen.findByText(/Reading the statement/)).toBeTruthy();
    expect(screen.queryByText('Recent imports')).toBeNull();
    expect(getConversion).not.toHaveBeenCalled();

    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(getConversion).toHaveBeenCalledWith(31, {
      timeoutMs: expect.any(Number),
      signal: expect.any(AbortSignal),
    });
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(getConversion).toHaveBeenCalledTimes(2);
    expect(await screen.findByText('Layout written by the model')).toBeTruthy();
    expect(screen.getByText('3 rows')).toBeTruthy();
    expect(screen.getByText('RIVERSIDE COFFEE 123')).toBeTruthy();
    // The account is new: its text starts from the hint.
    expect((screen.getByLabelText(/^Account name/) as HTMLInputElement).value).toBe(HINT);

    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(getConversion).toHaveBeenCalledTimes(2);
  });

  it('goes on past a read nobody answers and one that is dropped', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const real = await vi.importActual<typeof import('$lib/money/api')>('$lib/money/api');
    vi.mocked(getConversion).mockImplementation(real.getConversion);
    const reading = conversion({ state: 'pending', method: '', checks: {}, rows: [] });
    answerWith(reading);
    const fetch = answerFetch(STALLED, new TypeError('Failed to fetch'), {
      status: 'ok',
      conversion: conversion(),
    });
    render(Page);
    await dropFile();
    await screen.findByText(/Reading the statement/);
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(await screen.findByText('3 rows')).toBeTruthy();
    expect(fetch.mock.calls.map(([url]) => url)).toEqual(
      Array(3).fill(expect.stringMatching(/\/transactions\/conversions\/31$/)),
    );
    vi.unstubAllGlobals();
  });

  it.each([
    [404, 'That statement was cancelled elsewhere.'],
    [403, 'Money is switched off'],
  ])('stops following a conversion the server refuses with a %i', async (status, message) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answerWith(conversion({ state: 'pending', method: '', checks: {}, rows: [] }));
    vi.mocked(getConversion).mockRejectedValue(
      new ApiError(status, { error: 'Money is switched off' }),
    );
    render(Page);
    await dropFile();
    await screen.findByText(/Reading the statement/);
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(status === 404 ? notifyWarning : notifyError).toHaveBeenCalledWith(
      message,
      expect.anything(),
    );
    expect(screen.queryByText(/Reading the statement/)).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(getConversion).toHaveBeenCalledTimes(1);
  });

  it('starts no read for a file that finishes uploading after the page has gone', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let uploaded!: (resp: never) => void;
    vi.mocked(stageTransactionImport).mockReturnValue(
      new Promise((resolve) => (uploaded = resolve)),
    );
    render(Page);
    await dropFile();
    await waitFor(() => expect(stageTransactionImport).toHaveBeenCalled());
    cleanup();
    uploaded({ status: 'ok', conversion: conversion({ state: 'pending' }) } as never);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(getConversion).not.toHaveBeenCalled();
  });

  it('picks the existing import account the hint names, and stages with it', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [{ ...MONARCH_CARD, id: 8, source: 'standard-csv', source_account: HINT }],
    });
    answerWith(conversion({ method: 'layout', layout_id: 4 }));
    vi.mocked(stageConversion).mockResolvedValue({
      status: 'ok',
      batch_id: 7,
      batch: batch({ source: 'standard-csv', source_label: 'Standard CSV' }),
      preview: preview({ unmapped_accounts: [] }),
    });
    render(Page);
    await waitFor(() => expect(getImportAccounts).toHaveBeenCalled());
    await dropFile();
    expect(
      await screen.findByText(/Read with your saved layout “Example Bank checking CSV”/),
    ).toBeTruthy();
    expect(screen.queryByLabelText(/account name/i)).toBeNull();
    expect(screen.queryByLabelText('Layout name')).toBeNull();
    expect(screen.getByText(/1 row could not be read/)).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    await waitFor(() =>
      expect(stageConversion).toHaveBeenCalledWith(31, { flip_signs: false, account: HINT }),
    );
    expect(await screen.findByText('CODEHOST INC')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Import 5 transactions' })).toBeTruthy();
  });

  it('says when the same statement was imported before', async () => {
    answerWith(
      conversion({ method: 'layout', layout_id: 4, previously_imported_at: COMMITTED_AT }),
    );
    render(Page);
    await waitFor(() => expect(getImportAccounts).toHaveBeenCalled());
    await dropFile();
    const notice = await screen.findByText(/This file was imported on/);
    // The whole instant goes in, not its UTC date sliced off, so the day shown is the reader's.
    expect(notice.querySelector('time')?.getAttribute('datetime')).toBe(COMMITTED_AT);
  });

  it('pre-ticks the flip for a reversed balance and turns the totals over', async () => {
    answerWith(
      conversion({ checks: { ...conversion().checks, balance_check: 'reversed', errors: [] } }),
    );
    render(Page);
    await dropFile();
    expect(await screen.findByText('The amounts look reversed')).toBeTruthy();
    const flip = screen.getByLabelText('Amounts are reversed') as HTMLInputElement;
    expect(flip.checked).toBe(true);
    // Flipped, the one inflow is the outflow.
    expect(tile('Outflows')).toContain('1 row');
    expect(tile('Outflows')).toContain('2,450.00');
    const download = screen.getByRole('link', { name: 'Download CSV' });
    const query = () => new URL(download.getAttribute('href')!, 'http://page').searchParams;
    expect(query().get('flip_signs')).toBe('true');
    expect(query().get('account')).toBe(HINT);

    await fireEvent.click(flip);
    expect(tile('Outflows')).toContain('2 rows');
    expect(tile('Outflows')).toContain('90.62');
    expect(query().has('flip_signs')).toBe(false);
  });

  it('remembers a model layout under the name given', async () => {
    answerWith(conversion());
    vi.mocked(stageConversion).mockResolvedValue({
      status: 'ok',
      batch_id: 7,
      batch: batch(),
      preview: preview({ unmapped_accounts: [] }),
    });
    render(Page);
    await dropFile();
    const name = (await screen.findByLabelText('Layout name')) as HTMLInputElement;
    expect(name.value).toBe('Example Bank checking CSV');
    await fireEvent.input(name, { target: { value: 'My checking' } });
    await fireEvent.input(screen.getByLabelText(/^Account name/), {
      target: { value: 'Example Checking 0042' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    await waitFor(() =>
      expect(stageConversion).toHaveBeenCalledWith(31, {
        flip_signs: false,
        account: 'Example Checking 0042',
        remember_layout: true,
        layout_label: 'My checking',
      }),
    );
  });

  it('shows a refused account beside the field and keeps the card', async () => {
    answerWith(conversion());
    vi.mocked(stageConversion).mockRejectedValue(
      new ApiError(422, {
        status: 'error',
        error: 'Name the account this statement is for: one line of 1 to 200 characters',
      }),
    );
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Continue' }));
    expect(await screen.findByText(/Name the account this statement is for/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Continue' })).toBeTruthy();
  });

  it('offers every statement format in the picker, XLSX included', () => {
    render(Page);
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const accepted = input.accept.split(',');
    for (const extension of ['.csv', '.tsv', '.ofx', '.qfx', '.pdf', '.xlsx']) {
      expect(accepted).toContain(extension);
    }
    expect(accepted).toContain('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  });

  it('cancels a conversion and goes back to the drop zone', async () => {
    vi.mocked(cancelConversion).mockResolvedValue({ status: 'ok', removed: true });
    answerWith(conversion());
    render(Page);
    await dropFile();
    await fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(cancelConversion).toHaveBeenCalledWith(31));
    expect(await screen.findByRole('button', { name: /Choose a file/ })).toBeTruthy();
    expect(screen.getByText('Recent imports')).toBeTruthy();
  });

  it('says why a conversion failed and tries the same file again', async () => {
    vi.mocked(cancelConversion).mockResolvedValue({ status: 'ok', removed: true });
    answerWith(
      conversion({
        state: 'failed',
        method: '',
        checks: {},
        rows: [],
        error: 'Could not work out this file’s columns',
      }),
    );
    render(Page);
    await dropFile();
    expect(await screen.findByText('Could not work out this file’s columns')).toBeTruthy();
    answerWith(conversion({ id: 32 }));
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(stageTransactionImport).toHaveBeenCalledTimes(2));
    expect(cancelConversion).toHaveBeenCalledWith(31);
    expect(await screen.findByRole('button', { name: 'Continue' })).toBeTruthy();
  });

  it('offers the source picker beside a file that needs the model', async () => {
    vi.mocked(stageTransactionImport).mockRejectedValue(
      new ApiError(422, {
        status: 'error',
        error: 'Statement conversion is turned off.',
        needs_model: true,
      }),
    );
    render(Page);
    await dropFile();
    expect(await screen.findByText('Statement conversion is turned off.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Read it as this source' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Choose another file' })).toBeTruthy();
  });

  it('offers no source picker beside a positions export', async () => {
    vi.mocked(stageTransactionImport).mockRejectedValue(
      new ApiError(400, {
        status: 'error',
        error: 'fidelity-positions-csv is a positions source: import it as a portfolio snapshot',
      }),
    );
    render(Page);
    await dropFile();
    expect(await screen.findByText(/is a positions source/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Read it as this source' })).toBeNull();
  });
});
