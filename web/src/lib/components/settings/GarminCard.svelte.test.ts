import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import { disconnectGarmin, getGarminStatus } from '$lib/api';
import GarminCard from './GarminCard.svelte';

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getGarminStatus).mockResolvedValue({
    connected: true,
    email: 'alice@example.com',
    last_sync: null,
    error: null,
  });
  vi.mocked(disconnectGarmin).mockResolvedValue({ status: 'ok' } as never);
});
afterEach(cleanup);

async function askDisconnect() {
  render(GarminCard);
  await fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
  return await screen.findByRole('dialog', { name: 'Disconnect Garmin' });
}

// ISSUE-1402: one press dropped the connection, and only the password and the
// second factor bring it back.
it('asks before it disconnects and says what connecting again needs', async () => {
  const dialog = await askDisconnect();
  expect(disconnectGarmin).not.toHaveBeenCalled();
  expect(dialog).toHaveTextContent('password');
  expect(dialog).toHaveTextContent('second factor');

  await fireEvent.click(within(dialog).getByRole('button', { name: 'Disconnect' }));
  await waitFor(() => expect(disconnectGarmin).toHaveBeenCalledOnce());
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

it('says in the card head whether the account is connected', async () => {
  render(GarminCard);
  expect(await screen.findByText('Connected')).toBeInTheDocument();
  cleanup();

  vi.mocked(getGarminStatus).mockResolvedValue({
    connected: true,
    email: 'alice@example.com',
    last_sync: null,
    error: 'token_expired',
  });
  render(GarminCard);
  expect(await screen.findByText('Reconnect needed')).toBeInTheDocument();
});

it('keeps the connection on Cancel', async () => {
  const dialog = await askDisconnect();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(disconnectGarmin).not.toHaveBeenCalled();
});
