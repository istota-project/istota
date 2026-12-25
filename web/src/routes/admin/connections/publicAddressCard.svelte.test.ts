import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

import type { AdminNextcloudCheck, AdminPublicAddressConnection } from '$lib/api';

/** The public address card on `/admin/connections`: status only. */

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const doctorRun = vi.hoisted(() => ({ waitForDoctorRun: vi.fn() }));
vi.mock('$lib/doctorRun', () => doctorRun);
vi.mock('$app/paths', () => ({ base: '/istota' }));

import Page from './+page.svelte';

function check(over: Partial<AdminNextcloudCheck> = {}): AdminNextcloudCheck {
  return {
    status: 'ok',
    detail: 'https://home.example.net answers with Istota',
    remedy: '',
    at: new Date().toISOString(),
    stale: false,
    ...over,
  };
}

function connection(
  over: Partial<AdminPublicAddressConnection> = {},
): AdminPublicAddressConnection {
  return {
    id: 'public_address',
    label: 'Public address',
    status: 'configured',
    address: 'https://home.example.net',
    local_address: 'http://127.0.0.1:8080',
    tunnel: 'cloudflare',
    service_url: 'http://istota:8080',
    check: check(),
    ...over,
  };
}

async function card(over: Partial<AdminPublicAddressConnection> = {}) {
  api.getAdminConnections.mockResolvedValue({ connections: [connection(over)] });
  render(Page);
  return within(await screen.findByTestId('public-address-card'));
}

describe('the public address card', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(cleanup);

  it('shows the address, the tunnel and what Cloudflare must be told', async () => {
    const it = await card();
    expect(it.getByText('Working')).toBeInTheDocument();
    expect(it.getByText('https://home.example.net')).toBeInTheDocument();
    expect(it.getByText('Cloudflare tunnel, run by Istota')).toBeInTheDocument();
    expect(it.getByText('http://istota:8080')).toBeInTheDocument();
    expect(it.getByText(/A browser cannot open it/)).toBeInTheDocument();
  });

  it('names a front of the person’s own without the Cloudflare note', async () => {
    const it = await card({ tunnel: '', service_url: 'http://127.0.0.1:8080' });
    expect(it.getByText('Your own tunnel or proxy')).toBeInTheDocument();
    expect(it.queryByText(/A browser cannot open it/)).toBeNull();
  });

  it.each([
    [null, 'Not checked'],
    [check({ stale: true }), 'Not checked recently'],
    [check({ status: 'fail' }), 'Failed'],
  ] as const)('does not say Working without a recent passing check', async (row, label) => {
    const it = await card({ check: row });
    expect(it.getByText(label)).toBeInTheDocument();
    expect(it.queryByText('Working')).toBeNull();
  });

  it('is an invitation while there is none, with no check', async () => {
    const it = await card({ status: 'off', address: '', tunnel: '', check: null });
    expect(it.getByText(/answers only on this computer/)).toBeInTheDocument();
    expect(it.queryByRole('button', { name: 'Check now' })).toBeNull();
  });

  it('reads the connections again once the daemon has checked', async () => {
    doctorRun.waitForDoctorRun.mockResolvedValue({ answered: true, cancelled: false });
    const it = await card({ check: null });
    api.getAdminConnections.mockResolvedValue({ connections: [connection()] });
    await fireEvent.click(it.getByRole('button', { name: 'Check now' }));
    await waitFor(() => expect(it.getByText('Working')).toBeInTheDocument());
  });
});
