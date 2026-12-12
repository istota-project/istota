import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import Page from './+page.svelte';
import { getLedgerSettings, getMonarchIntake } from '$lib/money/api';

vi.mock('$app/paths', () => ({ base: '/istota' }));

vi.mock('$lib/money/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/money/api')>()),
  applyMonarchSwitch: vi.fn(),
  getLedgerSettings: vi.fn(),
  getMonarchIntake: vi.fn(),
  planMonarchSwitch: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getMonarchIntake).mockResolvedValue({
    status: 'ok',
    intake_mode: 'profiles',
    conversion: { applied: true, convertible: 0 },
    backfill_through: null,
  });
  vi.mocked(getLedgerSettings).mockResolvedValue({ status: 'ok', ledgers: [] });
});

afterEach(() => {
  cleanup();
});

describe('Move Monarch into the store page', () => {
  it('links back to Ledgers and holds the dry run', async () => {
    render(Page);
    expect(screen.getByRole('heading', { name: 'Move Monarch into the store' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Ledgers' }).getAttribute('href')).toBe(
      '/istota/money/settings/ledgers',
    );
    expect(await screen.findByRole('button', { name: 'Dry run' })).toBeTruthy();
    expect(screen.getByText('Converted')).toBeTruthy();
  });
});
