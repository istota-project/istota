import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import PortfolioAccountsCard from './PortfolioAccountsCard.svelte';
import { getPortfolioAccounts, patchPortfolioAccount } from '$lib/money/api';
import type { PortfolioAccount } from '$lib/money/api';

vi.mock('$lib/money/api', () => ({
  getPortfolioAccounts: vi.fn(),
  patchPortfolioAccount: vi.fn(),
}));

// The real notices store schedules auto-dismiss timers that outlive the test
// environment and surface as post-teardown errors in whichever file runs next.
vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
}));

const mockedGet = vi.mocked(getPortfolioAccounts);
const mockedPatch = vi.mocked(patchPortfolioAccount);

function account(overrides: Partial<PortfolioAccount> = {}): PortfolioAccount {
  return {
    id: 1,
    account_name: 'Taxable Brokerage',
    account_number: 'X111',
    group: 'Carol',
    account_type: 'taxable',
    excluded: false,
    first_seen_at: '2026-01-01T00:00:00Z',
    last_seen_at: '2026-07-01T00:00:00Z',
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});
afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(accounts: PortfolioAccount[]) {
  mockedGet.mockResolvedValue({ status: 'ok', accounts });
  const utils = render(PortfolioAccountsCard);
  if (accounts.length > 0) {
    await screen.findByText(accounts[0].account_name);
  } else {
    await screen.findByText(/No portfolio accounts yet/);
  }
  return utils;
}

async function menuItem(name: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

async function openEdit(name: string) {
  await fireEvent.click(await menuItem(name, 'Edit'));
  return screen.findByRole('dialog', { name: `Edit ${name}` });
}

describe('PortfolioAccountsCard', () => {
  it('lists each account with its group and type, and marks an excluded one', async () => {
    await mount([
      account(),
      account({ id: 2, account_name: 'Roth IRA A', account_number: 'X222', excluded: true }),
    ]);
    const cells = within(screen.getByText('Taxable Brokerage').closest('tr')!).getAllByRole('cell');
    expect(cells[0].textContent).toContain('X111');
    expect(cells[1].textContent).toContain('Carol');
    expect(cells[2].textContent).toContain('taxable');
    expect(within(cells[0]).queryByText('Excluded')).toBeNull();
    const roth = screen.getByText('Roth IRA A').closest('tr')!;
    expect(within(roth).getByText('Excluded')).toBeTruthy();
  });

  it('saves an edit from its dialog and shows it in the row', async () => {
    await mount([account(), account({ id: 2, account_name: 'Roth IRA A' })]);
    const dialog = await openEdit('Taxable Brokerage');
    await fireEvent.input(within(dialog).getByLabelText(/^Group/), { target: { value: 'Maria' } });
    mockedPatch.mockResolvedValue({ status: 'ok', account: account({ group: 'Maria' }) });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockedPatch).toHaveBeenCalledTimes(1));
    expect(mockedPatch.mock.calls[0][0]).toBe(1);
    expect(mockedPatch.mock.calls[0][1]).toMatchObject({ group: 'Maria' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('Taxable Brokerage').closest('tr')!.textContent).toContain('Maria');
  });

  it('offers existing groups as autocomplete suggestions on the group field', async () => {
    await mount([
      account({ group: 'Carol' }),
      account({ id: 2, account_name: 'Joint Brokerage', group: 'Dana' }),
      account({ id: 3, account_name: 'Joint Cash', group: '' }),
    ]);
    const dialog = await openEdit('Taxable Brokerage');
    const list = within(dialog)
      .getByLabelText(/^Group/)
      .getAttribute('list');
    const options = Array.from(document.querySelectorAll(`#${list} option`)).map((o) =>
      o.getAttribute('value'),
    );
    // Existing labels only, deduped, no entry for the ungrouped row.
    expect(options).toEqual(['Carol', 'Dana']);
  });

  it('excludes an account from its menu', async () => {
    await mount([account()]);
    mockedPatch.mockResolvedValue({ status: 'ok', account: account({ excluded: true }) });
    await fireEvent.click(await menuItem('Taxable Brokerage', 'Exclude'));
    await waitFor(() => expect(mockedPatch).toHaveBeenCalled());
    expect(mockedPatch.mock.calls[0][1]).toMatchObject({ excluded: true });
    expect(await screen.findByText('Excluded')).toBeTruthy();
  });

  it('keeps the dialog open with the message when a save fails', async () => {
    await mount([account()]);
    const dialog = await openEdit('Taxable Brokerage');
    await fireEvent.input(within(dialog).getByLabelText(/^Group/), { target: { value: 'Maria' } });
    mockedPatch.mockRejectedValue(new Error('nope'));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText('nope')).toBeTruthy();
    expect(screen.getByText('Taxable Brokerage').closest('tr')!.textContent).toContain('Carol');
  });
});
