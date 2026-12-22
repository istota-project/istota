import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  acceptImportedTransactions,
  applyTransactionRule,
  bookImportedInto,
  createImportAccount,
  createTransactionRule,
  decideImportedDuplicate,
  getAccounts,
  getCategories,
  getImportAccounts,
  getImportedTransactions,
  getLedgerSettings,
  getLedgers,
  getTags,
  getTransactionRuleCoverage,
  getTransactionRules,
  previewResetImportedTransaction,
  previewTransactionRule,
  classifyImportsAgain,
  reclassifyImportedTransaction,
  resetImportedTransaction,
  type ImportedTransaction,
  type TransactionRule,
} from '$lib/money/api';
import { notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
import {
  NO_BOOKING,
  REVIEW_CATEGORIES,
  REVIEW_TAGS,
  importedRow,
  ruleApplyResult,
} from '$lib/components/money/reviewFixtures';

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  acceptImportedTransactions: vi.fn(),
  applyTransactionRule: vi.fn(),
  bookImportedInto: vi.fn(),
  createImportAccount: vi.fn(),
  createTransactionRule: vi.fn(),
  decideImportedDuplicate: vi.fn(),
  getAccounts: vi.fn(),
  getCategories: vi.fn(),
  getImportAccounts: vi.fn(),
  getImportedTransactions: vi.fn(),
  getLedgerSettings: vi.fn(),
  getLedgers: vi.fn(),
  getTags: vi.fn(),
  getTransactionRuleCoverage: vi.fn(),
  getTransactionRules: vi.fn(),
  previewResetImportedTransaction: vi.fn(),
  previewTransactionRule: vi.fn(),
  classifyImportsAgain: vi.fn(),
  reclassifyImportedTransaction: vi.fn(),
  resetImportedTransaction: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

const CAFE = importedRow({
  id: 1,
  description: 'BLUE HERON CAFE 12',
  review_flags: ['model'],
  category_id: 1,
  category_label: 'Food › Groceries',
  payee: 'Blue Heron Cafe',
  model: {
    category_id: 1,
    tags: [],
    payee: 'Blue Heron Cafe',
    keyword: 'BLUE HERON',
    confidence: 0.82,
    reason: 'A cafe name',
  },
});
const GROCER = importedRow({
  id: 3,
  description: 'CORNER GROCER 114',
  review_flags: ['possible_duplicate'],
  duplicate_of: {
    kind: 'import',
    id: 2,
    date: '2026-12-02',
    description: 'CORNER GROCER',
    amount: '-12.50',
  },
});

const HELD = importedRow({
  id: 5,
  description: 'NIMBUS DESIGN TOOLS 0041',
  review_flags: ['held'],
  tags: ['business'],
  bookings: [
    {
      ledger: 'studio',
      state: 'held',
      reason: 'before_books_from',
      entry_id: null,
      posting_account: null,
      contra_account: null,
      booked_at: null,
    },
  ],
});
const MISSING = importedRow({
  id: 6,
  source: 'monarch-api',
  description: 'MERIDIAN MARKET',
  review_flags: ['source_missing'],
  review_detail: { source_missing: { since: '2026-12-10T09:00:00Z' } },
});
const UNMAPPED = importedRow({
  id: 7,
  source: 'monarch-api',
  source_account: 'acct-303',
  source_account_name: 'Example Travel Card',
  account_label: '',
  description: 'SKYLINE AIR 2231',
  review_flags: ['unmapped_account'],
  bookings: [],
});

function listing(rows: ImportedTransaction[]) {
  return { status: 'ok', total: rows.length, transactions: rows };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getImportedTransactions).mockResolvedValue(listing([CAFE, GROCER]));
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: REVIEW_CATEGORIES });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: REVIEW_TAGS });
  vi.mocked(getLedgers).mockResolvedValue(['main', 'studio']);
  vi.mocked(getTransactionRules).mockResolvedValue({ status: 'ok', rules: [] });
  vi.mocked(getTransactionRuleCoverage).mockResolvedValue({
    status: 'ok',
    field: 'account',
    values: [],
  } as never);
  vi.mocked(previewTransactionRule).mockResolvedValue({
    status: 'ok',
    matched: 1,
    scanned: 10,
    sample: true,
    total: 1,
    offset: 0,
    limit: 10,
    examples: [],
  });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
});

describe('Review page', () => {
  it('reads every flagged row and groups it', async () => {
    render(Page);
    expect(await screen.findByText('BLUE HERON CAFE 12')).toBeTruthy();
    expect(getImportedTransactions).toHaveBeenCalledWith({ flag: 'any', limit: 500 });
    expect(screen.getByRole('heading', { name: /^Possible duplicates/ })).toBeTruthy();
    expect(screen.getByRole('heading', { name: /^Classified by the classifier/ })).toBeTruthy();
    expect(screen.getByText('2 to review')).toBeTruthy();
  });

  it('colours the category by the kind of the category it names', async () => {
    const PAY = importedRow({
      id: 8,
      description: 'EXAMPLE PAYROLL',
      review_flags: ['model'],
      category_id: 22,
      category_label: 'Income › Salary',
    });
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([CAFE, PAY]));
    render(Page);
    const salary = await screen.findByText('Salary');
    expect(salary.getAttribute('title')).toBe('Income › Salary');
    // The categories load beside the rows, so the colour may land a tick later.
    await waitFor(() => expect(salary.classList.contains('tone-income')).toBe(true));
    expect(screen.getByText('Groceries').classList.contains('tone-expense')).toBe(true);
  });

  it("links a category to its account's transactions in the ledger the row booked to", async () => {
    render(Page);
    const link = (await screen.findByText('Groceries')).closest('a');
    expect(link?.getAttribute('href')).toBe(
      '/istota/money/transactions/?ledger=main&account=Expenses%3AFood%3AGroceries&year=2026',
    );
  });

  it('accepts a row and reads the queue again, which drops it', async () => {
    vi.mocked(acceptImportedTransactions).mockResolvedValue({
      status: 'ok',
      transactions: [CAFE],
      booking: NO_BOOKING,
    });
    render(Page);
    await screen.findByText('BLUE HERON CAFE 12');
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([GROCER]));
    await fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
    await waitFor(() => expect(screen.queryByText('BLUE HERON CAFE 12')).toBeNull());
    expect(acceptImportedTransactions).toHaveBeenCalledWith(1, undefined);
    expect(notifySuccess).toHaveBeenCalledWith('Accepted 1 transaction', expect.anything());
  });

  it('discards a possible duplicate', async () => {
    vi.mocked(decideImportedDuplicate).mockResolvedValue({
      status: 'ok',
      transaction: GROCER,
      booking: NO_BOOKING,
    });
    render(Page);
    await screen.findByText('CORNER GROCER 114');
    await fireEvent.keyDown(screen.getByLabelText('More for CORNER GROCER 114'), { key: 'Enter' });
    await fireEvent.click(
      await screen.findByRole('menuitem', { name: 'Discard, it is a duplicate' }),
    );
    await waitFor(() => expect(decideImportedDuplicate).toHaveBeenCalledWith(3, 'discard'));
  });

  it('opens the rule editor prefilled from the row, then offers to apply the saved rule', async () => {
    const saved = { id: 77, name: '', source: 'fidelity-fullview-csv' } as TransactionRule;
    vi.mocked(createTransactionRule).mockResolvedValue({ status: 'ok', rule: saved });
    vi.mocked(applyTransactionRule).mockResolvedValue(
      ruleApplyResult({ rule_id: 77, in_scope: 4, changed: 3 }),
    );
    render(Page);
    await screen.findByText('BLUE HERON CAFE 12');
    await fireEvent.keyDown(screen.getByLabelText('More for BLUE HERON CAFE 12'), {
      key: 'Enter',
    });
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Always do this…' }));
    const editor = await screen.findByRole('dialog', { name: 'New transaction rule' });
    expect((within(editor).getByLabelText('Keyword') as HTMLInputElement).value).toBe('BLUE HERON');
    await fireEvent.click(within(editor).getByRole('button', { name: 'Save rule' }));
    await waitFor(() => expect(createTransactionRule).toHaveBeenCalled());
    const sent = vi.mocked(createTransactionRule).mock.calls[0][0];
    expect(sent.source).toBe('fidelity-fullview-csv');
    expect(sent.actions).toEqual(
      expect.arrayContaining([
        { type: 'rename', payee: 'Blue Heron Cafe' },
        { type: 'category', category_id: 1 },
      ]),
    );
    expect(await screen.findByText(/Apply to 3 imported transactions\?/)).toBeTruthy();
    expect(applyTransactionRule).toHaveBeenCalledWith(
      77,
      expect.objectContaining({ dryRun: true }),
    );
  });

  it('says when the classifier is off rather than failing', async () => {
    vi.mocked(classifyImportsAgain).mockRejectedValue(
      new ApiError(409, { status: 'error', error: 'the classifier is switched off' }),
    );
    render(Page);
    await screen.findByText('BLUE HERON CAFE 12');
    await fireEvent.click(screen.getByRole('button', { name: 'Classify again' }));
    await waitFor(() =>
      expect(notifyWarning).toHaveBeenCalledWith(
        'the classifier is switched off',
        expect.anything(),
      ),
    );
  });

  it('says there is nothing to review', async () => {
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([]));
    render(Page);
    expect(await screen.findByText(/Nothing to review/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Import a file' }).getAttribute('href')).toBe(
      '/istota/money/transactions/import',
    );
  });

  it('narrows the queue to one ledger and back', async () => {
    render(Page);
    await screen.findByText('BLUE HERON CAFE 12');
    expect(getImportedTransactions).toHaveBeenLastCalledWith(
      expect.objectContaining({ flag: 'any', ledger: undefined }),
    );
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([]));
    const trigger = screen.getByRole('button', { name: /^Ledger/ });
    await fireEvent.keyDown(trigger, { key: 'Enter' });
    const option = await screen.findByRole('option', { name: 'studio' });
    await fireEvent.pointerDown(option, { pointerType: 'mouse' });
    await fireEvent.pointerUp(option, { pointerType: 'mouse' });
    await fireEvent.click(option);
    await waitFor(() =>
      expect(getImportedTransactions).toHaveBeenLastCalledWith(
        expect.objectContaining({ ledger: 'studio' }),
      ),
    );
    expect(await screen.findByText('Nothing to review in studio.')).toBeTruthy();
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([CAFE]));
    await fireEvent.click(screen.getByRole('button', { name: 'Show all ledgers' }));
    await waitFor(() =>
      expect(getImportedTransactions).toHaveBeenLastCalledWith(
        expect.objectContaining({ ledger: undefined }),
      ),
    );
  });

  it('accepts a row held before the cutover by booking it into its ledger first', async () => {
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([HELD]));
    vi.mocked(bookImportedInto).mockResolvedValue({
      status: 'ok',
      transactions: [HELD],
      booking: { ...NO_BOOKING, appended: 1 },
    });
    vi.mocked(acceptImportedTransactions).mockResolvedValue({
      status: 'ok',
      transactions: [HELD],
      booking: { ...NO_BOOKING },
    });
    render(Page);
    await screen.findByText('NIMBUS DESIGN TOOLS 0041');
    expect(screen.queryByRole('button', { name: 'Book into studio' })).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
    await waitFor(() => expect(acceptImportedTransactions).toHaveBeenCalledWith(5, undefined));
    expect(bookImportedInto).toHaveBeenCalledWith(5, 'studio', undefined);
    // Accept alone would leave this hold, so the booking goes first.
    expect(vi.mocked(bookImportedInto).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(acceptImportedTransactions).mock.invocationCallOrder[0],
    );
    expect(notifySuccess).toHaveBeenCalledWith('Accepted 1 transaction', expect.anything());
  });

  it("accepts a classifier's hold without booking into it first, since accept releases it", async () => {
    const proposed = importedRow({
      ...HELD,
      bookings: [{ ...HELD.bookings[0], reason: 'model_tag' }],
    });
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([proposed]));
    vi.mocked(acceptImportedTransactions).mockResolvedValue({
      status: 'ok',
      transactions: [proposed],
      booking: { ...NO_BOOKING, appended: 1 },
    });
    render(Page);
    await screen.findByText('NIMBUS DESIGN TOOLS 0041');
    await fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
    await waitFor(() => expect(acceptImportedTransactions).toHaveBeenCalledWith(5, undefined));
    expect(bookImportedInto).not.toHaveBeenCalled();
  });

  it('shows what Reset would write and resets only once confirmed', async () => {
    const edited = importedRow({
      id: 8,
      description: 'ORBIT JOURNAL SUBSCRIPTION',
      review_flags: ['diverged'],
      bookings: [
        {
          ledger: 'main',
          state: 'diverged',
          reason: '',
          entry_id: 'e8',
          posting_account: 'Expenses:ResearchReference',
          contra_account: 'Liabilities:Card:Daily',
          booked_at: '2026-12-03T10:00:00Z',
          in_ledger: {
            status: 'present',
            accounts: ['Expenses:Subscriptions-and-Apps', 'Liabilities:Card:Daily'],
          },
        },
      ],
    });
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([edited]));
    vi.mocked(previewResetImportedTransaction).mockResolvedValue({
      status: 'ok',
      blocked: null,
      ledgers: [
        {
          ledger: 'main',
          accepted: false,
          stored: {
            posting_account: 'Expenses:ResearchReference',
            contra_account: 'Liabilities:Card:Daily',
          },
          in_ledger: {
            status: 'present',
            accounts: ['Expenses:Subscriptions-and-Apps', 'Liabilities:Card:Daily'],
          },
          action: 'replace',
          reason: '',
          entry: '2026-12-03 * "Orbit Journal"\n  id: "e8"',
          posting_account: 'Expenses:Research-and-Reference',
          contra_account: 'Liabilities:Card:Daily',
        },
      ],
    });
    vi.mocked(resetImportedTransaction).mockResolvedValue({
      status: 'ok',
      transaction: edited,
      booking: { ...NO_BOOKING, replaced: 1 },
    });
    render(Page);
    expect(
      await screen.findByText(
        'Edited in main: booked to Expenses:ResearchReference, the ledger now has Expenses:Subscriptions-and-Apps.',
      ),
    ).toBeTruthy();
    await fireEvent.keyDown(screen.getByLabelText('More for ORBIT JOURNAL SUBSCRIPTION'), {
      key: 'Enter',
    });
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reset the ledger entry' }));
    const dialog = await screen.findByRole('dialog', { name: 'Reset the ledger entry' });
    expect(previewResetImportedTransaction).toHaveBeenCalledWith(8);
    expect(
      within(dialog).getByText(
        'main: rewrites the entry to Expenses:Research-and-Reference and Liabilities:Card:Daily, replacing Expenses:Subscriptions-and-Apps.',
      ),
    ).toBeTruthy();
    expect(resetImportedTransaction).not.toHaveBeenCalled();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Reset' }));
    await waitFor(() => expect(resetImportedTransaction).toHaveBeenCalledWith(8, 'ledger'));
  });

  it('removes a row Monarch no longer returns by skipping it', async () => {
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([MISSING]));
    vi.mocked(reclassifyImportedTransaction).mockResolvedValue({
      status: 'ok',
      transaction: MISSING,
      booking: { ...NO_BOOKING, removed: 1 },
    });
    render(Page);
    await screen.findByText('MERIDIAN MARKET');
    await fireEvent.keyDown(screen.getByLabelText('More for MERIDIAN MARKET'), { key: 'Enter' });
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove it everywhere' }));
    await waitFor(() =>
      expect(reclassifyImportedTransaction).toHaveBeenCalledWith(6, { skip: true }),
    );
  });

  it('maps the Monarch account rows wait on, then reads the queue again', async () => {
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([UNMAPPED]));
    vi.mocked(getLedgerSettings).mockResolvedValue({
      status: 'ok',
      ledgers: [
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
          counts: {
            monarch_profiles: 0,
            import_accounts: 0,
            category_overrides: 0,
            bookings: { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 },
          },
        },
      ],
    });
    vi.mocked(getImportAccounts).mockResolvedValue({ status: 'ok', import_accounts: [] });
    vi.mocked(getAccounts).mockResolvedValue({ status: 'ok', accounts: [] });
    vi.mocked(createImportAccount).mockResolvedValue({
      status: 'ok',
      import_account: {
        id: 9,
        source: 'monarch-api',
        source_account: 'acct-303',
        label: 'Example Travel Card',
        starts_on: null,
        ends_on: null,
        monarch_account: '',
        enabled: true,
        currency: '',
        tags: [],
        ledgers: { main: 'Liabilities:Card:Travel' },
        missing_ledgers: [],
      },
      rebook: { status: 'ok', booked: 1, skipped: {} },
    });
    render(Page);
    const title = await screen.findByRole('heading', { name: 'Example Travel Card' });
    const card = title.closest('section') as HTMLElement;
    await fireEvent.input(await within(card).findByLabelText(/Account in main/), {
      target: { value: 'Liabilities:Card:Travel' },
    });
    vi.mocked(getImportedTransactions).mockResolvedValue(listing([]));
    await fireEvent.click(within(card).getByRole('button', { name: 'Save mapping' }));
    await waitFor(() =>
      expect(createImportAccount).toHaveBeenCalledWith({
        source: 'monarch-api',
        source_account: 'acct-303',
        label: 'Example Travel Card',
        enabled: true,
        ledgers: { main: 'Liabilities:Card:Travel' },
        starts_on: null,
        monarch_account: '',
      }),
    );
    expect(await screen.findByText(/Nothing to review/)).toBeTruthy();
  });
});
