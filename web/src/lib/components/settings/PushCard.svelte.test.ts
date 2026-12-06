import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { PushDevice } from '$lib/api';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  listPushCategories: vi.fn(async () => ({ categories: [] })),
});
const enrollment = vi.hoisted(() => ({
  native: false,
  syncEnrollment: vi.fn(async (): Promise<unknown> => ({ state: 'off' })),
}));
vi.mock('$lib/platform/nativePush', () => ({ pushAvailable: () => enrollment.native }));
vi.mock('$lib/platform/pushEnrollment', () => ({ syncEnrollment: enrollment.syncEnrollment }));
import Harness from './pushCardHarness.test.svelte';

function device(overrides: Partial<PushDevice> = {}): PushDevice {
  return {
    id: 1,
    platform: 'ios',
    app_version: '0.17.0',
    environment: 'production',
    token_tail: 'abcdef',
    created_at: '2026-12-01T00:00:00Z',
    last_seen_at: null,
    last_error: null,
    content: 'encrypted',
    stale_key: false,
    enrollment_state: 'active',
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  enrollment.native = false;
  enrollment.syncEnrollment.mockReset();
});

it('warns on a device whose latest notification failed', async () => {
  api.listPushDevices.mockResolvedValue({
    devices: [device({ last_error: '400 relay_envelope_refused' })],
  });
  render(Harness);
  const row = (await screen.findByText(/…abcdef/)).closest('li') as HTMLElement;
  const alert = within(row).getByText(/latest notification to this device failed/);
  expect(alert.textContent).toContain('400 relay_envelope_refused');
  expect(alert.closest('.ui-alert')).toHaveClass('ui-alert-inline', 'warn');
});

it('shows no failure on a device whose latest notification was delivered', async () => {
  api.listPushDevices.mockResolvedValue({
    devices: [device({ last_seen_at: '2026-12-05T00:00:00Z' })],
  });
  render(Harness);
  await screen.findByText(/…abcdef/);
  expect(screen.queryByText(/latest notification to this device failed/)).toBeNull();
});

it('names this device and offers no Remove for it, only for the others', async () => {
  enrollment.native = true;
  enrollment.syncEnrollment.mockResolvedValue({ state: 'registered', deviceId: 1 });
  api.listPushDevices.mockResolvedValue({
    devices: [device(), device({ id: 2, token_tail: '123456' })],
  });
  render(Harness);
  const mine = (await screen.findByText(/This iPhone · iOS 0.17.0 · …abcdef/)).closest('li')!;
  expect(within(mine as HTMLElement).queryByRole('button')).toBeNull();
  expect(screen.getByRole('button', { name: 'Remove device ending 123456' })).toBeTruthy();
  expect(enrollment.syncEnrollment).toHaveBeenCalledWith({ ask: true });
  expect(screen.queryByRole('button', { name: /Register/ })).toBeNull();
});

it('points to iOS Settings when notifications are off for the app', async () => {
  enrollment.native = true;
  enrollment.syncEnrollment.mockResolvedValue({ state: 'not_allowed', permission: 'denied' });
  api.listPushDevices.mockResolvedValue({ devices: [] });
  render(Harness);
  expect(await screen.findByRole('button', { name: 'Open iOS Settings' })).toBeTruthy();
  expect(screen.getByText(/Notifications are off for Istota in iOS Settings/)).toBeTruthy();
});
