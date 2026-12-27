import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import MonarchCard from './MonarchCard.svelte';
import {
  ApiError,
  createMonarchProfile,
  deleteMonarchProfile,
  getLedgers,
  getMonarchIntake,
  getMonarchProfiles,
  getMonarchTagFilters,
  replaceMonarchTagFilters,
  updateMonarchProfile,
  type MonarchIntakeState,
  type MonarchProfile,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  createMonarchProfile: vi.fn(),
  deleteMonarchProfile: vi.fn(),
  getLedgers: vi.fn(),
  getMonarchIntake: vi.fn(),
  getMonarchProfiles: vi.fn(),
  getMonarchTagFilters: vi.fn(),
  replaceMonarchTagFilters: vi.fn(),
  updateMonarchProfile: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
}));

const PROFILES: MonarchProfile[] = [
  {
    id: 2,
    name: 'business',
    ledger: 'Business',
    lookback_days: 30,
    default_account: 'Assets:Business:Checking',
    recategorize_account: 'Expenses:Personal-Expense',
    recategorized: 4,
  },
  {
    id: 3,
    name: 'household',
    ledger: 'Personal',
    lookback_days: null,
    default_account: null,
    recategorize_account: null,
    recategorized: 0,
  },
];

const PROFILES_PATH: MonarchIntakeState = {
  status: 'ok',
  intake_mode: 'profiles',
  connected: true,
  conversion: { applied: false, convertible: 3 },
  backfill_through: null,
};

const STORE_PATH: MonarchIntakeState = {
  status: 'ok',
  intake_mode: 'store',
  connected: true,
  conversion: { applied: true, convertible: 0 },
  backfill_through: '2025-06-30',
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchIntake).mockResolvedValue(PROFILES_PATH);
  vi.mocked(getLedgers).mockResolvedValue(['Personal', 'Business']);
  vi.mocked(getMonarchProfiles).mockResolvedValue({ status: 'ok', profiles: PROFILES });
  vi.mocked(getMonarchTagFilters).mockImplementation(async (name: string) => ({
    status: 'ok',
    tags:
      name === 'business'
        ? { include: ['business'], exclude: ['personal'] }
        : { include: [], exclude: [] },
  }));
  vi.mocked(updateMonarchProfile).mockResolvedValue({
    status: 'ok',
    state: 'updated',
    profile: PROFILES[0],
  });
  vi.mocked(replaceMonarchTagFilters).mockResolvedValue({ status: 'ok' });
  vi.mocked(createMonarchProfile).mockResolvedValue({
    status: 'ok',
    state: 'created',
    profile: PROFILES[1],
  });
  vi.mocked(deleteMonarchProfile).mockResolvedValue({ status: 'ok', removed: true });
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(props: Record<string, unknown> = {}) {
  render(MonarchCard, props);
  await screen.findByRole('heading', { name: 'business' });
}

async function openMenu(name: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
}

async function openEdit(name: string) {
  await openMenu(name);
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  return screen.findByRole('dialog', { name: `Edit ${name}` });
}

async function openAdd() {
  await fireEvent.click(screen.getByRole('button', { name: 'Add profile' }));
  return screen.findByRole('dialog', { name: 'Add Monarch profile' });
}

describe('MonarchCard', () => {
  it('shows each profile on one line: its ledger and include tags', async () => {
    await mount();
    const business = screen.getByRole('heading', { name: 'business' }).closest('li')!;
    expect(
      within(business).getByText('Books into Business: transactions tagged #business'),
    ).toBeTruthy();
    // The accounts and lookback are in the edit dialog, not the list.
    expect(business.textContent).not.toContain('Assets:Business:Checking');
    expect(business.textContent).not.toContain('personal');
    const household = screen.getByRole('heading', { name: 'household' }).closest('li')!;
    expect(within(household).getByText('Books into Personal: every transaction')).toBeTruthy();
  });

  it('links to the switch page while Monarch syncs through its profiles', async () => {
    await mount();
    expect(screen.getByRole('button', { name: 'Add profile' })).toBeTruthy();
    const link = screen.getByRole('link', { name: 'Move Monarch into the store…' });
    expect(new URL(link.getAttribute('href') ?? '', 'http://localhost').pathname).toBe(
      '/money/settings/ledgers/monarch',
    );
  });

  it('points a new user on the store at Connections until Monarch is connected', async () => {
    vi.mocked(getMonarchIntake).mockResolvedValue({
      ...STORE_PATH,
      connected: false,
      backfill_through: null,
    });
    vi.mocked(getMonarchProfiles).mockResolvedValue({ status: 'ok', profiles: [] });
    render(MonarchCard);
    const link = await screen.findByRole('link', { name: 'Connect Monarch' });
    expect(link.getAttribute('href')).toMatch(/\/money\/settings$/);
    expect(screen.queryByText(/syncs into the transaction store/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add profile' })).toBeNull();
  });

  it('shows the store path with the old profiles collapsed, and no way to add one', async () => {
    vi.mocked(getMonarchIntake).mockResolvedValue(STORE_PATH);
    render(MonarchCard);
    expect(await screen.findByText(/syncs into the transaction store/)).toBeTruthy();
    expect(screen.getByText(/stored through 2025-06-30/)).toBeTruthy();
    const old = screen.getByText('Old profiles (2)').closest('details')!;
    expect(old.open).toBe(false);
    expect(within(old).getByRole('heading', { name: 'business', hidden: true })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add profile' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Move Monarch into the store…' })).toBeNull();
  });

  it("sends only that profile's changed fields", async () => {
    await mount();
    const dialog = await openEdit('business');
    await fireEvent.input(within(dialog).getByLabelText('Lookback days'), {
      target: { value: '60' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateMonarchProfile).toHaveBeenCalled());
    expect(updateMonarchProfile).toHaveBeenCalledWith('business', { lookback_days: 60 });
    expect(replaceMonarchTagFilters).not.toHaveBeenCalled();
  });

  it('writes the include tags with the exclude list as it was read', async () => {
    await mount();
    const dialog = await openEdit('business');
    await fireEvent.input(within(dialog).getByLabelText('Include tags'), {
      target: { value: 'business, consulting' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(replaceMonarchTagFilters).toHaveBeenCalled());
    expect(replaceMonarchTagFilters).toHaveBeenCalledWith('business', {
      include: ['business', 'consulting'],
      exclude: ['personal'],
    });
    expect(updateMonarchProfile).not.toHaveBeenCalled();
  });

  it('puts a refused account beside its field', async () => {
    vi.mocked(updateMonarchProfile).mockRejectedValue(
      new ApiError(400, { error: 'invalid default_account', field: 'default_account' }),
    );
    await mount();
    const dialog = await openEdit('household');
    await fireEvent.input(within(dialog).getByLabelText('Default account'), {
      target: { value: 'nope' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    const message = await within(dialog).findByText('invalid default_account');
    expect(message.closest('.field')?.textContent).toContain('Default account');
  });

  it('links to the tag skip rules on Settings, Transactions', async () => {
    await mount();
    const link = screen.getByRole('link', { name: 'skip rules on a source tag' });
    const href = new URL(link.getAttribute('href') ?? '', 'http://localhost');
    expect(href.pathname).toBe('/money/settings/transactions');
    expect(href.searchParams.get('rules')).toBe('tag-skip');
  });

  it('adds a profile on the first ledger, with its include tags', async () => {
    await mount();
    const dialog = await openAdd();
    await fireEvent.input(within(dialog).getByLabelText('Name'), {
      target: { value: ' travel ' },
    });
    await fireEvent.input(within(dialog).getByLabelText('Include tags'), {
      target: { value: 'trip' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add profile' }));
    await waitFor(() => expect(replaceMonarchTagFilters).toHaveBeenCalled());
    expect(createMonarchProfile).toHaveBeenCalledWith({ name: 'travel', ledger: 'Personal' });
    expect(replaceMonarchTagFilters).toHaveBeenCalledWith('travel', {
      include: ['trip'],
      exclude: [],
    });
    await waitFor(() => expect(getMonarchProfiles).toHaveBeenCalledTimes(2));
  });

  it('puts a taken name beside the name field and keeps the form open', async () => {
    vi.mocked(createMonarchProfile).mockRejectedValue(
      new ApiError(409, { error: "profile 'business' already exists", field: 'name' }),
    );
    await mount();
    const dialog = await openAdd();
    await fireEvent.input(within(dialog).getByLabelText('Name'), {
      target: { value: 'business' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Add profile' }));
    const message = await within(dialog).findByText("profile 'business' already exists");
    expect(message.closest('.field')?.textContent).toContain('Name');
    expect(replaceMonarchTagFilters).not.toHaveBeenCalled();
  });

  it('deletes a profile once confirmed, saying what goes with it', async () => {
    await mount();
    await openMenu('business');
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete Monarch profile' });
    expect(dialog.textContent).toContain('Business');
    expect(deleteMonarchProfile).not.toHaveBeenCalled();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteMonarchProfile).toHaveBeenCalledWith('business'));
    await waitFor(() => expect(getMonarchProfiles).toHaveBeenCalledTimes(2));
  });
});
