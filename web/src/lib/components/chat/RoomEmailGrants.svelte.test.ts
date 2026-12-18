import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const notices = vi.hoisted(() => ({
  notify: vi.fn(),
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => notices);

const { getEmailThreadGrants, revokeEmailThreadGrant } = api;

import RoomEmailGrants from './RoomEmailGrants.svelte';

const VENDOR = {
  address: 'vendor@supplier.example',
  source: 'own_send',
  granted_at: '2026-12-01T09:00:00Z',
  last_used_at: '2026-12-10T09:00:00Z',
  live: true,
};
const OLD = {
  address: 'old@supplier.example',
  source: 'inbound_admit',
  granted_at: '2026-09-01T09:00:00Z',
  last_used_at: null,
  live: false,
};

function grants(overrides: Record<string, unknown> = {}) {
  return { grants: [VENDOR, OLD], idle_days: 30, policy: 'outside_threads', ...overrides };
}

beforeEach(() => {
  getEmailThreadGrants.mockReset();
  revokeEmailThreadGrant.mockReset();
  notices.notifyError.mockReset();
});

afterEach(() => cleanup());

describe('RoomEmailGrants', () => {
  it('lists each grant, live and lapsed, each with Revoke', async () => {
    getEmailThreadGrants.mockResolvedValue(grants());
    render(RoomEmailGrants, { roomId: 5 });

    await screen.findByText('vendor@supplier.example');
    expect(getEmailThreadGrants).toHaveBeenCalledWith(5);
    expect(screen.getByText('old@supplier.example')).toBeTruthy();
    expect(screen.getByText('lapsed')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Revoke vendor@supplier.example' })).toBeTruthy();
    // Raising the idle days would bring a lapsed grant back, so it can be revoked too.
    expect(screen.getByRole('button', { name: 'Revoke old@supplier.example' })).toBeTruthy();
    expect(screen.queryByText(/only apply when Sending mail/)).toBeNull();
  });

  it('revokes with no confirmation and reads the list again', async () => {
    getEmailThreadGrants.mockResolvedValueOnce(grants());
    getEmailThreadGrants.mockResolvedValueOnce(grants({ grants: [OLD] }));
    revokeEmailThreadGrant.mockResolvedValue(undefined);
    render(RoomEmailGrants, { roomId: 5 });

    await fireEvent.click(
      await screen.findByRole('button', { name: 'Revoke vendor@supplier.example' }),
    );

    expect(revokeEmailThreadGrant).toHaveBeenCalledWith(5, 'vendor@supplier.example');
    await waitFor(() => expect(screen.queryByText('vendor@supplier.example')).toBeNull());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(getEmailThreadGrants).toHaveBeenCalledTimes(2);
  });

  it('reports a failed revoke through the notice drawer', async () => {
    getEmailThreadGrants.mockResolvedValue(grants());
    revokeEmailThreadGrant.mockRejectedValue(new Error('no grant for that address'));
    render(RoomEmailGrants, { roomId: 5 });

    await fireEvent.click(
      await screen.findByRole('button', { name: 'Revoke vendor@supplier.example' }),
    );

    await waitFor(() =>
      expect(notices.notifyError).toHaveBeenCalledWith('no grant for that address'),
    );
  });

  it('says the grants are idle under another sending setting', async () => {
    getEmailThreadGrants.mockResolvedValue(grants({ policy: 'untrusted' }));
    render(RoomEmailGrants, { roomId: 5 });
    expect(await screen.findByText(/only apply when Sending mail/)).toBeTruthy();
  });

  it('shows an empty state for a thread with no grants', async () => {
    getEmailThreadGrants.mockResolvedValue(grants({ grants: [] }));
    render(RoomEmailGrants, { roomId: 5 });
    expect(await screen.findByText('No one on this thread yet.')).toBeTruthy();
  });

  it('draws nothing for a room the viewer does not host', async () => {
    getEmailThreadGrants.mockRejectedValue(
      Object.assign(new Error('room not found'), { status: 404 }),
    );
    render(RoomEmailGrants, { roomId: 5 });
    expect(screen.getByText('Mail without approval')).toBeTruthy();
    await waitFor(() => expect(screen.queryByText('Mail without approval')).toBeNull());
    expect(screen.queryByText(/Couldn’t load/)).toBeNull();
  });

  it('says so when the list cannot be read', async () => {
    getEmailThreadGrants.mockRejectedValue(Object.assign(new Error('boom'), { status: 500 }));
    render(RoomEmailGrants, { roomId: 5 });
    expect(await screen.findByText(/Couldn’t load who Istota may mail/)).toBeTruthy();
  });
});
