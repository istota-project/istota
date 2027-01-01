import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent, screen } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { tick } from 'svelte';
import { goto } from '$app/navigation';
import { __history } from '../../../../vitest-stubs/app-navigation';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$app/navigation', async (original) => ({
  ...(await original<typeof import('$app/navigation')>()),
  goto: vi.fn(async () => undefined),
}));

vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getAccounts: vi.fn(),
  getTransactions: vi.fn(),
  getPostings: vi.fn(),
  getImportedSummary: vi.fn(async () => ({ status: 'ok', counts: { total: 0 } })),
}));

import { getAccounts, getTransactions, getPostings } from '$lib/money/api';
import {
  selectedAccount,
  selectedReportYear,
  selectedYear,
  filterText,
} from '$lib/money/stores/transactions';
import { selectedLedger } from '$lib/money/stores/ledger';
import type { User } from '$lib/api';
import Harness from '$lib/currentUserHarness.test.svelte';
import Layout from './+layout.svelte';
import Page from './+page.svelte';
import BalanceSheetPage from '../reports/balance-sheet/+page.svelte';

const currentUrl = () => __history.entries[__history.index].url;
const mount = () =>
  render(Harness, { layout: Layout, component: Page, user: { username: 'alice' } as User });

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  __history.reset('/istota/money/transactions/');
  selectedAccount.set('');
  selectedYear.set(2026);
  selectedLedger.set('');
  filterText.set('');
  vi.mocked(getAccounts).mockResolvedValue({
    status: 'ok',
    accounts: [
      { account: 'Assets:Checking', 'sum(position)': '0 USD' },
      { account: 'Assets:Savings', 'sum(position)': '0 USD' },
    ],
  });
  vi.mocked(getTransactions).mockResolvedValue({
    status: 'ok',
    transactions: [],
    total: 0,
    page: 1,
    per_page: 100,
    transfers_hidden: false,
  });
});
afterEach(cleanup);

it('keeps a collapsed account group collapsed on the next visit', async () => {
  mount();
  await fireEvent.click(await screen.findByRole('button', { name: 'Show Assets' }));
  expect(screen.queryByRole('button', { name: 'Checking' })).toBeNull();
  cleanup();

  mount();
  const caret = await screen.findByRole('button', { name: 'Show Assets' });
  expect(caret).toHaveAttribute('aria-expanded', 'false');
  expect(screen.queryByRole('button', { name: 'Checking' })).toBeNull();
});

it('starts another account at the top of the list', async () => {
  vi.mocked(getTransactions).mockResolvedValue({
    status: 'ok',
    transactions: [
      {
        date: '2026-01-02',
        payee: 'Shop',
        narration: '',
        account: 'Assets:Checking',
        position: '1 USD',
      },
    ],
    total: 1,
    page: 1,
    per_page: 100,
    transfers_hidden: false,
  } as never);
  mount();
  await waitFor(() => expect(document.querySelector('.txn-scroll')).toBeTruthy());
  const list = document.querySelector('.txn-scroll') as HTMLElement;
  list.scrollTop = 400;
  selectedAccount.set('Assets:Savings');
  await tick();
  expect(list.scrollTop).toBe(0);
});

describe('transaction selection history', () => {
  it.each([2025, 0])(
    'carries the chosen account and year %s from a statement into the reader',
    async (year) => {
      __history.reset('/istota/money/reports/balance-sheet/');
      selectedReportYear.set(year);
      render(BalanceSheetPage);
      await fireEvent.click(await screen.findByRole('button', { name: 'Checking' }));
      const target = vi.mocked(goto).mock.calls.at(-1)?.[0];
      expect(target).toBe(
        `/istota/money/transactions/?account=Assets%3AChecking&year=${year || 'all'}`,
      );
      cleanup();
      __history.reset(String(target));
      selectedAccount.set('');
      selectedYear.set(2026);
      mount();
      await waitFor(() =>
        expect(getTransactions).toHaveBeenCalledWith(
          expect.objectContaining({ exact_account: 'Assets:Checking', year: year || undefined }),
        ),
      );
    },
  );

  it('opens a bare URL on all years and leaves the reports on theirs', async () => {
    selectedReportYear.set(2026);
    mount();
    await waitFor(() => expect(currentUrl()).toBe('/istota/money/transactions/?year=all'));
    expect(get(selectedYear)).toBe(0);
    expect(getTransactions).toHaveBeenLastCalledWith(expect.objectContaining({ year: undefined }));
    expect(get(selectedReportYear)).toBe(2026);
    expect(__history.entries).toHaveLength(1);
  });

  it('pushes account clicks and restores the reader filter on Back and Forward', async () => {
    mount();
    await fireEvent.click(await screen.findByRole('button', { name: 'Checking' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Savings' }));
    expect(__history.entries).toHaveLength(3);
    expect(new URL(currentUrl(), location.origin).searchParams.get('account')).toBe(
      'Assets:Savings',
    );
    vi.mocked(getTransactions).mockClear();
    __history.back();
    await waitFor(() =>
      expect(getTransactions).toHaveBeenCalledWith(
        expect.objectContaining({ exact_account: 'Assets:Checking' }),
      ),
    );
    __history.forward();
    await waitFor(() => expect(get(selectedAccount)).toBe('Assets:Savings'));
    expect(__history.entries).toHaveLength(3);
  });

  it('groups the sidebar by top-level account and filters on a group label', async () => {
    vi.mocked(getAccounts).mockResolvedValue({
      status: 'ok',
      accounts: [
        { account: 'Assets:Checking', 'sum(position)': '0 USD' },
        { account: 'Assets:AR:Acme', 'sum(position)': '0 USD' },
        { account: 'Expenses:Supplies', 'sum(position)': '0 USD' },
      ],
    });
    mount();
    // A third level reads as the rest of its path, one row in its group.
    const acme = await screen.findByRole('button', { name: 'AR:Acme' });
    expect(acme.getAttribute('title')).toBe('Assets:AR:Acme');
    expect(screen.queryByText('Accounts')).toBeNull();
    // The label button's name carries the group's count.
    await fireEvent.click(screen.getByRole('button', { name: 'Assets 2' }));
    expect(new URL(currentUrl(), location.origin).searchParams.get('account')).toBe('Assets');
  });

  it.each(['transaction', 'posting'])(
    'pushes a %s account and restores its previous account on Back',
    async (control) => {
      const transaction = {
        date: '2026-08-20',
        flag: '*',
        payee: 'Example merchant',
        narration: 'Example purchase',
        account: 'Expenses:Supplies',
        position: '20 USD',
      };
      vi.mocked(getTransactions).mockResolvedValue({
        status: 'ok',
        transactions: [transaction],
        total: 1,
        page: 1,
        per_page: 100,
        transfers_hidden: false,
      });
      vi.mocked(getPostings).mockResolvedValue({
        status: 'ok',
        postings: [{ account: 'Assets:Wallet', position: '-20 USD' }],
      });
      mount();
      await fireEvent.click(await screen.findByRole('button', { name: 'Checking' }));
      if (control === 'posting') {
        await fireEvent.click(
          await screen.findByRole('button', { name: /Example merchant Example purchase/ }),
        );
        await fireEvent.click(await screen.findByRole('button', { name: 'Assets:Wallet' }));
      } else {
        await fireEvent.click(await screen.findByRole('button', { name: 'Expenses:Supplies' }));
      }
      const target = control === 'posting' ? 'Assets:Wallet' : 'Expenses:Supplies';
      await waitFor(() => expect(get(selectedAccount)).toBe(target));
      expect(__history.entries).toHaveLength(3);
      vi.mocked(getTransactions).mockClear();
      __history.back();
      await waitFor(() =>
        expect(getTransactions).toHaveBeenCalledWith(
          expect.objectContaining({ exact_account: 'Assets:Checking' }),
        ),
      );
      expect(get(selectedAccount)).toBe('Assets:Checking');
    },
  );

  it('replaces a year change and restores All years after a reload', async () => {
    mount();
    await screen.findByRole('button', { name: 'Checking' });
    const trigger = screen.getByRole('button', { name: /^Year(?: |$)/ });
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const option = await screen.findByRole('option', { name: '2025' });
    await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(option);
    await tick();
    expect(currentUrl()).toBe('/istota/money/transactions/?year=2025');
    expect(__history.entries).toHaveLength(1);
    selectedYear.set(0);
    await tick();
    expect(currentUrl()).toBe('/istota/money/transactions/?year=all');
    cleanup();
    selectedYear.set(2026);
    __history.reset(currentUrl());
    mount();
    await waitFor(() => expect(get(selectedYear)).toBe(0));
  });

  it('restores encoded accounts and the year from a load or real navigation', async () => {
    __history.reset('/istota/money/transactions/?account=Assets%3ABank%3AChecking&year=2024');
    mount();
    await waitFor(() =>
      expect(getTransactions).toHaveBeenCalledWith(
        expect.objectContaining({ exact_account: 'Assets:Bank:Checking', year: 2024 }),
      ),
    );
    page.state = {};
    page.url = new URL(
      '/istota/money/transactions/?account=Assets%3ASavings&year=2023',
      location.origin,
    );
    window.history.replaceState(null, '', page.url);
    await waitFor(() => expect(get(selectedYear)).toBe(2023));
    expect(get(selectedAccount)).toBe('Assets:Savings');
  });

  it('restores the ledger from a reload without dropping the account', async () => {
    selectedLedger.set('main');
    __history.reset(
      '/istota/money/transactions/?ledger=studio&account=Assets%3AChecking&year=2025',
    );
    mount();
    await waitFor(() =>
      expect(getTransactions).toHaveBeenCalledWith(
        expect.objectContaining({ ledger: 'studio', exact_account: 'Assets:Checking', year: 2025 }),
      ),
    );
    expect(get(selectedLedger)).toBe('studio');
    expect(get(selectedAccount)).toBe('Assets:Checking');
  });

  it('writes the picked ledger into the address without a history entry', async () => {
    selectedLedger.set('main');
    mount();
    await waitFor(() => expect(currentUrl()).toContain('ledger=main'));
    selectedLedger.set('studio');
    await waitFor(() => expect(currentUrl()).toContain('ledger=studio'));
    expect(__history.entries).toHaveLength(1);
  });

  it('shows a valid linked year outside the recent-year menu', async () => {
    __history.reset('/istota/money/transactions/?year=1900');
    mount();
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Year(?: |$)/ }).textContent).toContain('1900'),
    );
    expect(get(selectedYear)).toBe(1900);
  });

  it('drops invalid years without losing a valid account', async () => {
    __history.reset('/istota/money/transactions/?account=Assets%3AChecking&year=2200');
    mount();
    await waitFor(() => expect(get(selectedAccount)).toBe('Assets:Checking'));
    expect(get(selectedYear)).toBe(0);
    expect(currentUrl()).toBe('/istota/money/transactions/?account=Assets%3AChecking&year=all');
  });
});

// Below 768px Import and Review show their glyphs alone (#1295), so their
// names cannot come from the label text.
describe('transactions toolbar links', () => {
  it('name Import and Review without their visible labels', async () => {
    mount();
    const importLink = await screen.findByRole('link', { name: 'Import' });
    const reviewLink = screen.getByRole('link', { name: 'Review' });
    expect(importLink.getAttribute('aria-label')).toBe('Import');
    expect(reviewLink.getAttribute('aria-label')).toBe('Review');
  });
});

describe('transactions layout lifecycle', () => {
  it('drops a pending filter debounce when it unmounts', async () => {
    const view = mount();
    const input = await screen.findByPlaceholderText('Filter by tag, payee...');
    vi.useFakeTimers();
    try {
      await fireEvent.input(input, { target: { value: 'groceries' } });
      view.unmount();
      await vi.advanceTimersByTimeAsync(1000);
      expect(get(filterText)).toBe('');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('money load failures', () => {
  // A rejection that is not an Error still reaches the page's error state.
  it('shows a message for a thrown string', async () => {
    vi.mocked(getAccounts).mockRejectedValue('offline');
    render(BalanceSheetPage);
    expect(await screen.findByText('Failed to load report')).toBeTruthy();
  });
});

describe('the account list', () => {
  it('is loaded once for the sidebar and the edit form', async () => {
    vi.mocked(getAccounts).mockClear();
    mount();
    await screen.findByRole('button', { name: 'Savings' });
    expect(getAccounts).toHaveBeenCalledTimes(1);
  });
});
