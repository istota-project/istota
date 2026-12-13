import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getAccounts: vi.fn(),
  getTransactions: vi.fn(),
  getPostings: vi.fn(),
  getImportedSummary: vi.fn(),
  getImportedTransaction: vi.fn(),
  getCategories: vi.fn(),
  getTags: vi.fn(),
  getLedgers: vi.fn(),
  previewImportedTransaction: vi.fn(),
  getInvoiceCandidates: vi.fn(),
  linkInvoicePayment: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

import {
  getAccounts,
  getCategories,
  getImportedSummary,
  getImportedTransaction,
  getInvoiceCandidates,
  getLedgers,
  getTags,
  getTransactions,
  linkInvoicePayment,
  previewImportedTransaction,
} from '$lib/money/api';
import { selectedAccount, selectedYear, filterText } from '$lib/money/stores/transactions';
import { selectedLedger } from '$lib/money/stores/ledger';
import type { User } from '$lib/api';
import Harness from '$lib/currentUserHarness.test.svelte';
import { REVIEW_CATEGORIES, REVIEW_TAGS, importedRow } from '$lib/components/money/reviewFixtures';
import Layout from './+layout.svelte';
import Page from './+page.svelte';

// The transactions list's two ways into review: the Review button with its
// count, and "Classify…" on an entry booked from an imported transaction.

const mount = () =>
  render(Harness, { layout: Layout, component: Page, user: { username: 'alice' } as User });

function summary(total: number) {
  return {
    status: 'ok',
    counts: {
      possible_duplicate: 0,
      held: 0,
      model_unsure: 0,
      uncategorized: total,
      model: 0,
      diverged: 0,
      total,
      stored: 40,
    },
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  __history.reset('/istota/money/transactions/');
  selectedAccount.set('');
  selectedYear.set(2026);
  selectedLedger.set('');
  filterText.set('');
  vi.mocked(getAccounts).mockResolvedValue({ status: 'ok', accounts: [] });
  vi.mocked(getTransactions).mockResolvedValue({
    status: 'ok',
    transactions: [
      {
        id: 'entry-1',
        date: '2026-12-03',
        flag: '*',
        payee: 'Corner Grocer',
        narration: 'Food › Groceries',
        account: 'Expenses:Food:Groceries',
        position: '12.50 USD',
        imported_id: 41,
        tags: ['business', 'trip-2026'],
      },
      {
        id: 'entry-2',
        date: '2026-12-02',
        flag: '*',
        payee: 'Hand entry',
        narration: '',
        account: 'Expenses:Gifts',
        position: '5.00 USD',
        imported_id: null,
      },
    ],
    total: 2,
    page: 1,
    per_page: 100,
  });
  vi.mocked(getImportedSummary).mockResolvedValue(summary(3) as never);
  vi.mocked(getImportedTransaction).mockResolvedValue({
    status: 'ok',
    transaction: importedRow({ id: 41, description: 'CORNER GROCER 114' }),
  });
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories: REVIEW_CATEGORIES });
  vi.mocked(getTags).mockResolvedValue({ status: 'ok', tags: REVIEW_TAGS });
  vi.mocked(getLedgers).mockResolvedValue(['main']);
  vi.mocked(previewImportedTransaction).mockResolvedValue({
    status: 'ok',
    classification: {
      payee: null,
      category_id: null,
      category_label: null,
      tags: [],
      notes: null,
      skip: false,
      skip_ledgers: [],
    },
    waiting_duplicate: false,
    ledgers: [],
    removed_from: [],
    archived: [],
    missing: [],
  });
});
afterEach(cleanup);

async function openRowMenu(payee: string) {
  const row = (await screen.findByText(payee)).closest('.record-row') as HTMLElement;
  const trigger = within(row).getByRole('button', { name: /actions|more/i });
  await fireEvent.keyDown(trigger, { key: 'Enter' });
}

describe('transactions review entry points', () => {
  it('links to Review with the count of rows to review', async () => {
    mount();
    const link = await screen.findByRole('link', { name: 'Review, 3 to review across ledgers' });
    expect(link.getAttribute('href')).toBe('/istota/money/transactions/review');
  });

  it('hides the count when nothing waits for review', async () => {
    vi.mocked(getImportedSummary).mockResolvedValue(summary(0) as never);
    mount();
    await waitFor(() => expect(getImportedSummary).toHaveBeenCalled());
    const link = await screen.findByRole('link', { name: /^Review/ });
    expect(link.textContent?.trim()).toBe('Review');
  });

  it('edits an imported entry through its classification, tags included', async () => {
    mount();
    await openRowMenu('Corner Grocer');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit transaction' }));
    const dialog = await screen.findByRole('dialog', { name: 'Classify transaction' });
    expect(within(dialog).getAllByText(/CORNER GROCER 114/).length).toBeGreaterThan(0);
    expect(within(dialog).getByText('Tags')).toBeTruthy();
    expect(getImportedTransaction).toHaveBeenCalledWith(41);
  });

  it('keeps the ledger entry edit as its own item on an imported entry', async () => {
    mount();
    await openRowMenu('Corner Grocer');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit ledger entry…' }));
    expect(await screen.findByRole('dialog', { name: 'Edit transaction' })).toBeTruthy();
    expect(getImportedTransaction).not.toHaveBeenCalled();
  });

  it('edits an entry made by hand as a ledger entry', async () => {
    mount();
    await openRowMenu('Hand entry');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit transaction' }));
    expect(await screen.findByRole('dialog', { name: 'Edit transaction' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Edit ledger entry…' })).toBeNull();
    expect(getImportedTransaction).not.toHaveBeenCalled();
  });
});

describe('transaction tags', () => {
  it("shows an entry's tags after its narration, and none on an untagged entry", async () => {
    mount();
    const tagged = (await screen.findByText('Corner Grocer')).closest('.record-row') as HTMLElement;
    const main = tagged.querySelector('.txn-main') as HTMLElement;
    expect(Array.from(main.children, (child) => child.textContent?.trim())).toEqual([
      'Corner Grocer',
      'Food › Groceries',
      'business',
      'trip-2026',
    ]);
    const untagged = screen.getByText('Hand entry').closest('.record-row') as HTMLElement;
    expect(untagged.querySelectorAll('.txn-tag')).toHaveLength(0);
  });

  it('draws a tag in its configured colour, and an unknown one grey', async () => {
    mount();
    const tagged = (await screen.findByText('Corner Grocer')).closest('.record-row') as HTMLElement;
    const [business, trip] = Array.from(tagged.querySelectorAll('.txn-tag'));
    await waitFor(() => expect(business.classList.contains('badge-info')).toBe(true));
    expect(trip.classList.contains('badge-neutral')).toBe(true);
  });
});

describe('invoice payments', () => {
  function income(over: { id: string; payee: string; paid_invoice: string | null }) {
    return {
      date: '2026-12-01',
      flag: '*',
      narration: 'Consulting',
      account: 'Income:Consulting',
      position: '-1500.00 USD',
      imported_id: null,
      ...over,
    };
  }

  beforeEach(() => {
    vi.mocked(getTransactions).mockResolvedValue({
      status: 'ok',
      transactions: [
        income({ id: 'entry-3', payee: 'Northwind', paid_invoice: null }),
        income({ id: 'entry-4', payee: 'Globex', paid_invoice: 'INV-000007' }),
      ],
      total: 2,
      page: 1,
      per_page: 100,
    });
    vi.mocked(getInvoiceCandidates).mockResolvedValue({
      status: 'ok',
      credit: {
        ledger_txn_id: 'entry-3',
        date: '2026-12-01',
        amount: 1500,
        payee: 'Northwind',
        account: 'Assets:Bank:Checking',
      },
      paid_invoice: null,
      invoices: [
        {
          invoice_number: 'INV-000010',
          client: 'Northwind',
          date: '2026-11-20',
          total: 1500,
          fits: true,
        },
      ],
    });
    vi.mocked(linkInvoicePayment).mockResolvedValue();
  });

  it('links an unpaid income entry to the invoice it paid', async () => {
    mount();
    expect(await screen.findByText('Paid INV-000007')).toBeTruthy();
    await openRowMenu('Northwind');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Mark as payment for…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Mark as payment for…' });
    await fireEvent.click(await within(dialog).findByRole('button', { name: 'Mark paid' }));
    await waitFor(() => expect(linkInvoicePayment).toHaveBeenCalledWith('INV-000010', 'entry-3'));
  });

  it('does not offer it on an entry that already paid an invoice', async () => {
    mount();
    await openRowMenu('Globex');
    expect(await screen.findByRole('menuitem', { name: 'Edit transaction' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Mark as payment for…' })).toBeNull();
  });
});
