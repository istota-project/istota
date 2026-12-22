import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import Page from './+page.svelte';
import {
  ApiError,
  applyMonarchConversion,
  getLedgerSettings,
  getMonarchConversion,
  type ConversionProposal,
  type LedgerSettingsRow,
} from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchConversion: vi.fn(),
  getLedgerSettings: vi.fn(),
  getMonarchConversion: vi.fn(),
}));

const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
  notifySuccess: notices.notifySuccess,
}));

const COUNTS = {
  monarch_profiles: 0,
  import_accounts: 0,
  category_overrides: 0,
  bookings: { booked: 0, held: 0, removed: 0, diverged: 0, legacy: 0, excluded: 0 },
};

function ledger(name: string, takes: LedgerSettingsRow['takes']): LedgerSettingsRow {
  return {
    name,
    file: `${name}.beancount`,
    default: takes === 'all',
    archived_at: null,
    takes,
    tag: takes === 'tagged' ? name : '',
    default_contra: '',
    hold_model_routing: true,
    tax_ledger: false,
    show_transfers: false,
    counts: COUNTS,
  };
}

const PROPOSAL: ConversionProposal = {
  converted_at: null,
  ledgers: ['home', 'studio'],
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
  vi.mocked(getLedgerSettings).mockResolvedValue({
    status: 'ok',
    ledgers: [ledger('home', 'all'), ledger('studio', 'tagged')],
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
  await screen.findByLabelText('Default account for Software');
}

async function convert() {
  await fireEvent.click(screen.getByRole('button', { name: 'Convert' }));
  const dialog = await screen.findByRole('dialog', { name: 'Convert the Monarch categories' });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Convert' }));
  await waitFor(() => expect(applyMonarchConversion).toHaveBeenCalled());
}

describe('the category conversion page', () => {
  it('lists the proposal and the rules it leaves alone, naming the ledgers', async () => {
    await mount();
    expect(screen.getByText('Shopping › Clothing')).toBeTruthy();
    expect(screen.getByText(/The studio ledger keeps booking exactly the account/)).toBeTruthy();
    expect(screen.getByText(/what the home ledger books for it/)).toBeTruthy();
    // The default account is the column of the ledger that takes everything.
    expect(screen.getByRole('columnheader', { name: 'In home' })).toBeTruthy();
    const left = screen
      .getByRole('heading', { name: 'Rules left as they are' })
      .closest('section')!;
    expect(within(left).getByText(/Rule 30/)).toBeTruthy();
    expect(within(left).getByText(/names no ledger/)).toBeTruthy();
    expect(within(left).getByText(/switched off/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Ledgers' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers',
    );
    expect(screen.queryByRole('button', { name: 'Check' })).toBeNull();
  });

  it('filters the rows by the search', async () => {
    await mount();
    await fireEvent.input(screen.getByLabelText('Search categories and accounts'), {
      target: { value: 'clothing' },
    });
    expect(screen.queryByLabelText('Default account for Software')).toBeNull();
    expect(screen.getByLabelText('Default account for Clothing')).toBeTruthy();
  });

  it('converts the edited plan after confirming, then shows the conversion as done', async () => {
    vi.mocked(getMonarchConversion)
      .mockResolvedValueOnce(structuredClone(PROPOSAL))
      .mockResolvedValueOnce({
        ...PROPOSAL,
        entries: [],
        converted_at: '2026-12-12T10:00:00Z',
      });
    await mount();
    await fireEvent.input(screen.getByLabelText('Default account for Software'), {
      target: { value: 'Expenses:Apps' },
    });
    await convert();
    const sent = vi.mocked(applyMonarchConversion).mock.calls[0][0];
    expect(sent).toHaveLength(2);
    expect(sent[0].account).toBe('Expenses:Apps');
    expect(sent[1].category.id).toBe(9);
    expect(await screen.findByText(/--revert/)).toBeTruthy();
    expect(notices.notifySuccess).toHaveBeenCalledWith(
      'Converted 2 rules into categories',
      expect.anything(),
    );
  });

  it('shows each case the checks refused in a table, and writes nothing', async () => {
    vi.mocked(applyMonarchConversion).mockRejectedValueOnce(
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
          { reason: 'category_shadowed', monarch_category: 'Software', by_rule: 5 },
        ],
      }),
    );
    await mount();
    await convert();
    expect(await screen.findByText(/^Nothing was converted/)).toBeTruthy();
    const table = screen.getByRole('columnheader', { name: 'Would book' }).closest('table')!;
    const cells = within(table)
      .getAllByRole('cell')
      .map((c) => c.textContent?.trim());
    expect(cells).toEqual([
      'Clothing',
      'studio',
      'Expenses:Personal-Expense',
      'Expenses:Shopping:Clothing',
    ]);
    // A case with no account pair is said in words.
    expect(
      screen.getByText("'Software': rule 5 sets the category before the converted rule"),
    ).toBeTruthy();
    expect(getMonarchConversion).toHaveBeenCalledTimes(1);
  });

  it('puts a refused field beside its input', async () => {
    vi.mocked(applyMonarchConversion).mockRejectedValueOnce(
      new ApiError(400, { error: 'not an account', field: 'entries[1].account' }),
    );
    await mount();
    await convert();
    const row = screen.getByLabelText('Default account for Clothing').closest('tr')!;
    expect(await within(row).findByText('not an account')).toBeTruthy();
  });

  it('says to reload when a rule changed since the proposal', async () => {
    vi.mocked(applyMonarchConversion).mockRejectedValueOnce(
      new ApiError(409, { error: 'rule 11 changed since the proposal; ask for a new one' }),
    );
    await mount();
    await convert();
    expect(await screen.findByText(/rule 11 changed since the proposal/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Load a new proposal' }));
    await waitFor(() => expect(getMonarchConversion).toHaveBeenCalledTimes(2));
  });
});
