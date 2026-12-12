import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import MonarchProfilesCard from './MonarchProfilesCard.svelte';
import {
  ApiError,
  getLedgers,
  getMonarchProfiles,
  getMonarchTagFilters,
  replaceMonarchTagFilters,
  updateMonarchProfile,
  type MonarchProfile,
} from '$lib/money/api';

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  getLedgers: vi.fn(),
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

beforeEach(() => {
  vi.clearAllMocks();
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
});

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

async function mount(props: Record<string, unknown> = {}) {
  render(MonarchProfilesCard, props);
  await screen.findByRole('heading', { name: 'business' });
}

async function openEdit(name: string) {
  await fireEvent.click(screen.getByRole('button', { name: `Edit ${name}` }));
  return screen.findByRole('dialog', { name: `Edit ${name}` });
}

describe('MonarchProfilesCard', () => {
  it('shows each profile with its include tags and recategorized count', async () => {
    await mount();
    const business = screen.getByRole('heading', { name: 'business' }).closest('li')!;
    expect(within(business).getByText('Assets:Business:Checking')).toBeTruthy();
    expect(within(business).getByText('#business')).toBeTruthy();
    expect(business.textContent).toContain('4 transactions');
    expect(business.textContent).not.toContain('personal');
    const household = screen.getByRole('heading', { name: 'household' }).closest('li')!;
    expect(household.textContent).toContain('global setting');
    expect(household.textContent).toContain('every transaction');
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

  it('points at the tag skip rules for the exclude tags', async () => {
    const onShowTagSkips = vi.fn();
    await mount({ onShowTagSkips });
    await fireEvent.click(screen.getByRole('button', { name: 'Show tag skip rules' }));
    expect(onShowTagSkips).toHaveBeenCalled();
  });
});
