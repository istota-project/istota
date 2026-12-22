import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import ImportAccountsCard from './ImportAccountsCard.svelte';
import {
  ApiError,
  createImportAccount,
  deleteImportAccount,
  getImportAccounts,
  getLedgerSettings,
  getTags,
  updateImportAccount,
  type ImportAccount,
  type LedgerSettingsRow,
  type SourceOverlap,
  type Tag,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  createImportAccount: vi.fn(),
  deleteImportAccount: vi.fn(),
  getImportAccounts: vi.fn(),
  getLedgerSettings: vi.fn(),
  getTags: vi.fn(),
  updateImportAccount: vi.fn(),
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

const LEDGERS: LedgerSettingsRow[] = ['main', 'studio'].map((name, i) => ({
  name,
  file: `${name}.beancount`,
  default: i === 0,
  archived_at: null,
  takes: i === 0 ? 'all' : 'tagged',
  tag: i === 0 ? '' : 'studio',
  default_contra: '',
  hold_model_routing: true,
  tax_ledger: false,
  show_transfers: false,
  counts: COUNTS,
}));

const CARD: ImportAccount = {
  id: 4,
  source: 'fidelity-fullview-csv',
  source_account: 'Travel Card (Example Bank)',
  label: 'Travel card',
  starts_on: '2026-12-01',
  ends_on: null,
  monarch_account: 'Example Travel Card',
  enabled: true,
  currency: '',
  tags: [],
  ledgers: { main: 'Liabilities:Card:Travel', gone: 'Liabilities:Old' },
  missing_ledgers: ['gone'],
};

const MONARCH_CARD: ImportAccount = {
  id: 6,
  source: 'monarch-api',
  source_account: 'acc-77',
  label: 'Travel card in Monarch',
  starts_on: null,
  ends_on: '2027-01-01',
  monarch_account: '',
  enabled: true,
  currency: '',
  tags: ['business'],
  ledgers: { main: 'Liabilities:Card:Travel' },
  missing_ledgers: [],
};

const OVERLAP: SourceOverlap = {
  ledger: 'main',
  account: 'Liabilities:Card:Travel',
  from: '2026-12-01',
  until: '2027-01-01',
  import_accounts: [
    {
      id: 4,
      source: 'fidelity-fullview-csv',
      source_account: 'Travel Card (Example Bank)',
      label: 'Travel card',
      starts_on: '2026-12-01',
      ends_on: null,
    },
    {
      id: 6,
      source: 'monarch-api',
      source_account: 'acc-77',
      label: 'Travel card in Monarch',
      starts_on: null,
      ends_on: '2027-01-01',
    },
  ],
};

const SKIPPED: ImportAccount = {
  id: 5,
  source: 'fidelity-fullview-csv',
  source_account: 'Old Savings (Example Bank)',
  label: '',
  starts_on: null,
  ends_on: null,
  monarch_account: '',
  enabled: false,
  currency: '',
  tags: [],
  ledgers: {},
  missing_ledgers: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getImportAccounts).mockResolvedValue({
    status: 'ok',
    import_accounts: [CARD, SKIPPED],
  });
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: LEDGERS });
  vi.mocked(getTags).mockResolvedValue({
    status: 'ok',
    tags: [
      { id: 1, name: 'studio', archived: false },
      { id: 2, name: 'business', archived: false },
      { id: 3, name: 'retired', archived: true },
    ].map((t): Tag => ({
      ...t,
      color: 'neutral',
      description: '',
      origin: 'user',
      rule_count: 0,
      created_at: '',
      updated_at: '',
    })),
  });
  vi.mocked(createImportAccount).mockResolvedValue({ status: 'ok', import_account: CARD });
  vi.mocked(updateImportAccount).mockResolvedValue({ status: 'ok', import_account: CARD });
  vi.mocked(deleteImportAccount).mockResolvedValue({ status: 'ok', removed: true });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount() {
  render(ImportAccountsCard);
  await screen.findByText('Travel card');
}

function rowOf(name: string): HTMLElement {
  return screen.getByText(name, { selector: '.title-card' }).closest('tr')!;
}

async function pick(container: HTMLElement, label: RegExp, optionName: string) {
  await fireEvent.keyDown(within(container).getByRole('button', { name: label }), {
    key: 'Enter',
  });
  // bits-ui select items commit on pointerup, not click.
  const option = await screen.findByRole('option', { name: optionName });
  await fireEvent.pointerDown(option, { pointerType: 'mouse' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse' });
  await fireEvent.click(option);
}

async function menuItem(name: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

const PKO: ImportAccount = {
  id: 7,
  source: 'standard-csv',
  source_account: 'PKO 0042',
  label: 'PKO',
  starts_on: null,
  ends_on: null,
  monarch_account: '',
  enabled: true,
  currency: 'PLN',
  tags: [],
  ledgers: { main: 'Assets:PKO' },
  missing_ledgers: [],
};

describe('ImportAccountsCard', () => {
  it('offers a currency only for a statement account, and sends the one chosen', async () => {
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Add account' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add import account' });
    // A Fidelity export is in dollars: no currency to choose.
    expect(within(dialog).queryByText('Currency')).toBeNull();
    await pick(dialog, /Source/, 'Statements');
    await fireEvent.input(within(dialog).getByLabelText(/^Source account/), {
      target: { value: 'PKO 0042' },
    });
    await pick(dialog, /Currency/, 'PLN');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add account' }));
    await waitFor(() => expect(createImportAccount).toHaveBeenCalled());
    expect(vi.mocked(createImportAccount).mock.calls[0][0]).toMatchObject({
      source: 'standard-csv',
      source_account: 'PKO 0042',
      currency: 'PLN',
    });
  });

  it('shows a fixed currency and sends a change to it alone', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [CARD, PKO],
      overlaps: [],
    });
    await mount();
    expect(within(rowOf('PKO')).getAllByRole('cell')[0].textContent).toMatch(
      /Statements · PKO 0042\s*· only PLN/,
    );
    await fireEvent.click(await menuItem('PKO', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit PKO' });
    await pick(dialog, /Currency/, "Each row's own");
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([7, { currency: '' }]);
  });

  it('lists each account in a row, with a column per ledger and its dates', async () => {
    await mount();
    expect(screen.getByRole('columnheader', { name: 'main' })).toBeTruthy();
    expect(screen.getByRole('columnheader', { name: 'studio' })).toBeTruthy();
    const cells = within(rowOf('Travel card')).getAllByRole('cell');
    expect(cells[0].textContent).toMatch(/Fidelity Full View · Travel Card \(Example Bank\)/);
    expect(within(cells[0]).getByText('No such ledger: gone')).toBeTruthy();
    expect(within(cells[1]).getByText('Liabilities:Card:Travel')).toBeTruthy();
    // No account in studio: it books that ledger's default contra.
    expect(within(cells[2]).getByText('default contra')).toBeTruthy();
    expect(within(cells[3]).getByText('from 2026-12-01')).toBeTruthy();
    expect(within(cells[3]).getByText('replaces Example Travel Card in Monarch')).toBeTruthy();
    // No label: the source account names it, and it is marked as skipped.
    const skipped = rowOf('Old Savings (Example Bank)');
    expect(within(skipped).getByText('Not imported')).toBeTruthy();
    // Every date: the dates cell says nothing.
    expect(within(skipped).getAllByRole('cell')[3].textContent?.trim()).toBe('');
  });

  it('sends only what an edit changed, and the whole ledger map when it moved', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    await fireEvent.input(within(dialog).getByLabelText(/Account in studio/), {
      target: { value: 'Equity:Owner-Contributions' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([
      4,
      {
        ledgers: {
          main: 'Liabilities:Card:Travel',
          gone: 'Liabilities:Old',
          studio: 'Equity:Owner-Contributions',
        },
      },
    ]);
  });

  it('adds an account and puts a refused ledger account beside its input', async () => {
    vi.mocked(createImportAccount).mockRejectedValueOnce(
      new ApiError(400, { error: 'not an account', field: 'ledgers.main' }),
    );
    await mount();
    await fireEvent.click(screen.getByRole('button', { name: 'Add account' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add import account' });
    await fireEvent.input(within(dialog).getByLabelText(/^Source account/), {
      target: { value: 'Daily Card (Example Bank)' },
    });
    await fireEvent.input(within(dialog).getByLabelText(/Account in main/), {
      target: { value: 'nope' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add account' }));
    expect(await within(dialog).findByText('not an account')).toBeTruthy();
    expect(vi.mocked(createImportAccount).mock.calls[0][0]).toMatchObject({
      source: 'fidelity-fullview-csv',
      source_account: 'Daily Card (Example Bank)',
      enabled: true,
      ledgers: { main: 'nope' },
      starts_on: null,
    });
  });

  it('shows an end date, the tags and the Monarch source', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [CARD, MONARCH_CARD],
      overlaps: [],
    });
    await mount();
    const monarch = rowOf('Travel card in Monarch');
    expect(within(monarch).getByText('until 2027-01-01')).toBeTruthy();
    expect(within(monarch).getByText('#business')).toBeTruthy();
    expect(within(monarch).getAllByRole('cell')[0].textContent).toMatch(/Monarch · acc-77/);
  });

  it('sends an end date, a replacement and the tags it changed', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [CARD, MONARCH_CARD],
      overlaps: [],
    });
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    await fireEvent.input(within(dialog).getByLabelText(/Ends on/), {
      target: { value: '2027-06-01' },
    });
    await pick(dialog, /^Replaces/, 'Travel card in Monarch');
    await fireEvent.click(within(dialog).getByRole('button', { name: '#studio' }));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([
      4,
      { ends_on: '2027-06-01', replaces: 6, tags: ['studio'] },
    ]);
  });

  it('has no business switch, and says where the chosen tags book', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    expect(within(dialog).queryByLabelText(/Business account/)).toBeNull();
    // Archived tags are not offered.
    expect(within(dialog).queryByRole('button', { name: '#retired' })).toBeNull();
    await fireEvent.click(within(dialog).getByRole('button', { name: '#studio' }));
    expect(within(dialog).getByText(/Also books into studio\./)).toBeTruthy();
    const input = within(dialog).getByLabelText('Add a tag');
    // The clicked chip is gone; focus stays in the picker, not the first field.
    expect(document.activeElement).toBe(input);
    await fireEvent.input(input, { target: { value: '#Foo' } });
    await fireEvent.keyDown(input, { key: 'Enter' });
    expect(within(dialog).getByText('No ledger takes #foo.')).toBeTruthy();
    await fireEvent.input(input, { target: { value: 'not ok' } });
    await fireEvent.keyDown(input, { key: 'Enter' });
    expect(within(dialog).getByText(/tags may contain letters/)).toBeTruthy();
  });

  it('saves a tag typed but not entered, and refuses a bad one beside the field', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    const input = within(dialog).getByLabelText('Add a tag');
    await fireEvent.input(input, { target: { value: 'not ok' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText(/tags may contain letters/)).toBeTruthy();
    expect(updateImportAccount).not.toHaveBeenCalled();

    await fireEvent.input(input, { target: { value: 'Consulting' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([4, { tags: ['consulting'] }]);
  });

  it('clears the tags an account had, which removes them from its rule', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [CARD, MONARCH_CARD],
      overlaps: [],
    });
    await mount();
    await fireEvent.click(await menuItem('Travel card in Monarch', 'Edit'));
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card in Monarch' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove tag business' }));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateImportAccount).toHaveBeenCalled());
    expect(vi.mocked(updateImportAccount).mock.calls[0]).toEqual([6, { tags: [] }]);
  });

  it('shows overlapping sources and opens the replacement for the newer account', async () => {
    vi.mocked(getImportAccounts).mockResolvedValue({
      status: 'ok',
      import_accounts: [CARD, MONARCH_CARD],
      overlaps: [OVERLAP],
    });
    await mount();
    expect(screen.getByText('Overlapping sources')).toBeTruthy();
    expect(
      screen.getByText(
        /both post to Liabilities:Card:Travel in main from 2026-12-01 until 2027-01-01/,
      ),
    ).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Set a replacement date' }));
    // The account with the later start takes over from the other.
    const dialog = await screen.findByRole('dialog', { name: 'Edit Travel card' });
    expect(within(dialog).getByRole('button', { name: /^Replaces/ }).textContent).toMatch(
      /Travel card in Monarch/,
    );
  });

  it('deletes after confirming', async () => {
    await mount();
    await fireEvent.click(await menuItem('Travel card', 'Delete'));
    const dialog = await screen.findByRole('dialog', { name: 'Delete import account' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteImportAccount).toHaveBeenCalledWith(4));
  });
});
