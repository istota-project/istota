/**
 * Settings → Connections draws "Git accounts" when `GET /settings/forge-accounts`
 * answers. A 404 is a user with no use for one: no card, and nothing said.
 */
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  getSettingsServices: vi.fn(async () => ({ services: [] })),
});
import { AuthError, type User } from '$lib/api';
import Page from './+page.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';

const user = { username: 'alice', features: {}, nextcloud_token: null } as unknown as User;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it('draws the card when the route answers', async () => {
  api.getForgeAccounts.mockResolvedValue({
    forges: [],
    identity: null,
    used_in: { tasks: true, devbox: false },
    broker_enabled: true,
    refusal: '',
  });
  render(Harness, { component: Page, user });
  expect(await screen.findByRole('heading', { name: 'Git accounts' })).toBeInTheDocument();
  expect(screen.queryByText(/No connected services are available/)).toBeNull();
});

it('draws none after a 404, and no error', async () => {
  api.getForgeAccounts.mockRejectedValue(
    Object.assign(new Error('There is no such item.'), { status: 404 }),
  );
  render(Harness, { component: Page, user });
  await waitFor(() => expect(api.getForgeAccounts).toHaveBeenCalledOnce());
  expect(await screen.findByText(/No connected services are available/)).toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: 'Git accounts' })).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('ends an expired session', async () => {
  api.getForgeAccounts.mockRejectedValue(new AuthError());
  const expireSession = vi.fn();
  render(Harness, { component: Page, user, onExpireSession: expireSession });
  await waitFor(() => expect(expireSession).toHaveBeenCalledOnce());
});
