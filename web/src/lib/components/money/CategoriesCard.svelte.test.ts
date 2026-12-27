import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import CategoriesCard from './CategoriesCard.svelte';
import {
  deleteCategory,
  getAccounts,
  getCategories,
  getLedgers,
  importCategoriesFromAccounts,
  updateCategory,
  type Category,
} from '$lib/money/api';
import { notifySuccess } from '@minot/ui/stores/notices';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getCategories: vi.fn(),
  getLedgers: vi.fn(),
  getAccounts: vi.fn(),
  createCategory: vi.fn(),
  updateCategory: vi.fn(),
  deleteCategory: vi.fn(),
  importCategoriesFromAccounts: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test
// environment and surface as post-teardown errors in whichever file runs next.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

function category(overrides: Partial<Category> = {}): Category {
  const c: Category = {
    id: 1,
    name: 'Software',
    group_name: 'Business',
    kind: 'expense',
    account: 'Expenses:Business:Software',
    archived: false,
    origin: 'user',
    sort: 0,
    note: '',
    ledger_accounts: {},
    label: '',
    rule_count: 0,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
    ...overrides,
  };
  c.label = c.group_name ? `${c.group_name} › ${c.name}` : c.name;
  return c;
}

const FIXTURE = [
  category({ id: 7, group_name: '', name: 'Gifts', account: 'Expenses:Gifts' }),
  category({
    id: 1,
    rule_count: 3,
    origin: 'seed',
    ledger_accounts: { business: 'Expenses:Software' },
  }),
  category({ id: 2, name: 'Travel', account: 'Expenses:Business:Travel' }),
  category({ id: 3, group_name: 'Food', name: 'Groceries', account: 'Expenses:Food:Groceries' }),
];

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getLedgers).mockResolvedValue(['Personal', 'Business']);
});

// bits-ui overlays hold a body scroll lock whose reset runs after unmount;
// close anything open before cleanup so it cannot land after jsdom teardown.
afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(categories: Category[] = FIXTURE) {
  vi.mocked(getCategories).mockResolvedValue({ status: 'ok', categories });
  const utils = render(CategoriesCard);
  await screen.findByText(categories[0].name);
  return utils;
}

async function openMenu(label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${label}`), { key: 'Enter' });
}

describe('CategoriesCard', () => {
  it('lists categories under their group, the top level first', async () => {
    await mount();
    const groups = screen.getAllByRole('rowheader').map((h) => h.textContent);
    expect(groups).toEqual(['Top level', 'Business', 'Food']);
    const business = screen.getByRole('rowheader', { name: 'Business' }).closest('tbody')!;
    expect(within(business).getByText('Software')).toBeTruthy();
    expect(within(business).getByText('Travel')).toBeTruthy();
    expect(within(business).queryByText('Groceries')).toBeNull();
  });

  it('shows the account, the ledger overrides, the type and the rule count on a row', async () => {
    await mount();
    const cells = within(screen.getByText('Software').closest('tr')!).getAllByRole('cell');
    expect(within(cells[1]).getByText('Expenses:Business:Software')).toBeTruthy();
    expect(within(cells[1]).getByText(/\+1\s+ledger/)).toBeTruthy();
    expect(cells[2].textContent).toBe('Expense');
    expect(cells[3].textContent).toBe('3');
  });

  it('disables Delete for a category rules use, and says how many', async () => {
    await mount();
    await openMenu('Business › Software');
    const item = await screen.findByRole('menuitem', { name: 'Delete' });
    expect(item.getAttribute('aria-disabled')).toBe('true');
    expect(item.getAttribute('title')).toBe('Used by 3 rules. Archive it instead.');
  });

  it('deletes an unused category after confirmation', async () => {
    await mount();
    vi.mocked(deleteCategory).mockResolvedValue({ status: 'ok', removed: true });
    await openMenu('Business › Travel');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete category' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteCategory).toHaveBeenCalledWith(2));
  });

  it('archives from the menu', async () => {
    await mount();
    vi.mocked(updateCategory).mockResolvedValue({ status: 'ok', category: FIXTURE[2] });
    await openMenu('Business › Travel');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Archive' }));
    expect(updateCategory).toHaveBeenCalledWith(2, { archived: true });
  });

  it('imports the ticked ledger accounts that have no category yet', async () => {
    await mount();
    vi.mocked(getAccounts).mockResolvedValue({
      status: 'ok',
      accounts: [
        'Assets:Checking',
        'Expenses:Business:Software',
        'Expenses:Software',
        'Expenses:Pets:Vet',
        'Expenses:Pets:Supplies',
        'Income:Rental',
      ].map((account) => ({ account, 'sum(position)': '' })),
    });
    vi.mocked(importCategoriesFromAccounts).mockResolvedValue({
      status: 'ok',
      created: [category({ id: 9, group_name: 'Pets', name: 'Vet' })],
      skipped: [],
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Import from ledger accounts' }));
    const vet = await screen.findByRole('checkbox', { name: 'Expenses:Pets:Vet' });
    expect(getAccounts).toHaveBeenCalledWith({ ledger: 'Personal' });

    // A category's default or per-ledger account is not offered again.
    expect(screen.queryByRole('checkbox', { name: 'Expenses:Business:Software' })).toBeNull();
    expect(screen.queryByRole('checkbox', { name: 'Expenses:Software' })).toBeNull();
    expect(screen.queryByRole('checkbox', { name: 'Assets:Checking' })).toBeNull();

    // Everything starts ticked, with the derived name and kind shown.
    expect((vet as HTMLInputElement).checked).toBe(true);
    expect(screen.getByText('Pets › Vet · Expense')).toBeTruthy();
    expect(screen.getByText('Rental · Income')).toBeTruthy();

    await fireEvent.click(screen.getByRole('checkbox', { name: 'Income:Rental' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Import 2 categories' }));

    await waitFor(() =>
      expect(importCategoriesFromAccounts).toHaveBeenCalledWith('Personal', [
        'Expenses:Pets:Supplies',
        'Expenses:Pets:Vet',
      ]),
    );
    await waitFor(() => expect(notifySuccess).toHaveBeenCalled());
    expect(getCategories).toHaveBeenCalledTimes(2);
  });
});
