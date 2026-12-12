import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  applyMonarchConversion,
  checkMonarchConversion,
  getMonarchConversion,
  type ConversionProposal,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchConversion: vi.fn(),
  checkMonarchConversion: vi.fn(),
  getMonarchConversion: vi.fn(),
}));

const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
  notifySuccess: notices.notifySuccess,
}));

const PROPOSAL: ConversionProposal = {
  converted_at: null,
  ledgers: ['studio'],
  entries: [
    {
      monarch_names: ['Software'],
      category: { id: null, name: 'Software', group_name: '', kind: 'expense', label: 'Software' },
      account: 'Expenses:Software',
      ledger_accounts: { studio: 'Expenses:Software' },
      rule_ids: [{ id: 11, updated_at: '2026-12-01T00:00:00Z' }],
    },
    {
      monarch_names: ['Clothing'],
      category: {
        id: 9,
        name: 'Clothing',
        group_name: 'Shopping',
        kind: 'expense',
        label: 'Shopping › Clothing',
      },
      account: 'Expenses:Shopping:Clothing',
      ledger_accounts: { studio: 'Expenses:Personal-Expense' },
      rule_ids: [{ id: 12, updated_at: '2026-12-01T00:00:00Z' }],
    },
  ],
  not_converted: [
    { id: 30, reason: 'no_ledger' },
    { id: 31, reason: 'disabled' },
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchConversion).mockResolvedValue(structuredClone(PROPOSAL));
  vi.mocked(checkMonarchConversion).mockResolvedValue({
    checked: true,
    rules: 2,
    rows_checked: 140,
  });
  vi.mocked(applyMonarchConversion).mockResolvedValue({
    converted: 2,
    categories_created: [40],
    categories_updated: [9],
    fidelity_repointed: 3,
    converted_at: '2026-12-12T10:00:00Z',
  });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount() {
  render(Page);
  await screen.findByLabelText(/Name for Software/);
}

describe('the category conversion page', () => {
  it('lists the proposal and the rules it leaves alone, with their reasons', async () => {
    await mount();
    expect(screen.getByText('Shopping › Clothing')).toBeTruthy();
    const left = screen
      .getByRole('heading', { name: 'Rules left as they are' })
      .closest('section')!;
    expect(within(left).getByText(/Rule 30/)).toBeTruthy();
    expect(within(left).getByText(/names no ledger/)).toBeTruthy();
    expect(within(left).getByText(/switched off/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Ledgers' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers',
    );
  });

  it('checks the edited plan and says how much it checked', async () => {
    await mount();
    await fireEvent.input(screen.getByLabelText(/Name for Software/), {
      target: { value: 'Software and apps' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Check' }));
    await waitFor(() => expect(checkMonarchConversion).toHaveBeenCalled());
    const sent = vi.mocked(checkMonarchConversion).mock.calls[0][0];
    expect(sent[0].category.name).toBe('Software and apps');
    expect(sent[1].category.id).toBe(9);
    expect(await screen.findByText(/2 rules over 140 synced transactions/)).toBeTruthy();
  });

  it('shows each case the check refused, by Monarch category and account', async () => {
    vi.mocked(checkMonarchConversion).mockRejectedValueOnce(
      new ApiError(400, {
        error: 'the conversion would change how Monarch rows book',
        cases: [
          {
            reason: 'rows',
            monarch_category: 'Clothing',
            ledger: 'studio',
            was: 'Expenses:Personal-Expense',
            would_be: 'Expenses:Shopping:Clothing',
            rows: 4,
          },
        ],
      }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Check' }));
    expect(
      await screen.findByText(
        "'Clothing' in studio: Expenses:Personal-Expense would become Expenses:Shopping:Clothing (4 synced rows)",
      ),
    ).toBeTruthy();
  });

  it('says to reload when a rule changed since the proposal', async () => {
    vi.mocked(checkMonarchConversion).mockRejectedValueOnce(
      new ApiError(409, { error: 'rule 11 changed since the proposal; ask for a new one' }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Check' }));
    expect(await screen.findByText(/rule 11 changed since the proposal/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Load a new proposal' }));
    await waitFor(() => expect(getMonarchConversion).toHaveBeenCalledTimes(2));
  });

  it('converts after confirming, then shows the conversion as done', async () => {
    vi.mocked(getMonarchConversion)
      .mockResolvedValueOnce(structuredClone(PROPOSAL))
      .mockResolvedValueOnce({
        ...PROPOSAL,
        entries: [],
        converted_at: '2026-12-12T10:00:00Z',
      });
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Convert' }));
    const dialog = await screen.findByRole('dialog', { name: 'Convert the Monarch categories' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Convert' }));
    await waitFor(() => expect(applyMonarchConversion).toHaveBeenCalled());
    expect(vi.mocked(applyMonarchConversion).mock.calls[0][0]).toHaveLength(2);
    expect(await screen.findByText(/--revert/)).toBeTruthy();
    expect(notices.notifySuccess).toHaveBeenCalled();
  });
});
