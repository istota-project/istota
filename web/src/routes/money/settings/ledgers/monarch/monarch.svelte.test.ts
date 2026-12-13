import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import { getLedgerSettings, getMonarchIntake, planMonarchSwitch } from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchSwitch: vi.fn(),
  getLedgerSettings: vi.fn(),
  getMonarchIntake: vi.fn(),
  planMonarchSwitch: vi.fn(),
}));

vi.mock('@minot/ui/stores/notices', () => ({
  notifyError: vi.fn(),
  notifyInfo: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchIntake).mockResolvedValue({
    status: 'ok',
    intake_mode: 'profiles',
    connected: true,
    conversion: { applied: true, convertible: 0 },
    backfill_through: null,
  });
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: [] });
  vi.mocked(planMonarchSwitch).mockRejectedValue(new Error('Monarch did not answer'));
});

afterEach(() => {
  cleanup();
});

describe('Move Monarch into the store page', () => {
  it('links back to Ledgers and holds the steps, checked on arrival', async () => {
    render(Page);
    expect(screen.getByRole('heading', { name: 'Move Monarch into the store' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Ledgers' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers',
    );
    expect(await screen.findByText('1. Convert your Monarch categories')).toBeTruthy();
    await waitFor(() => expect(planMonarchSwitch).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('Monarch did not answer')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Dry run' })).toBeNull();
  });
});
