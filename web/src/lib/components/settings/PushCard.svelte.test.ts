import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { PushDevice } from '$lib/api';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  listPushCategories: vi.fn(async () => ({ categories: [] })),
});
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

afterEach(cleanup);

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
