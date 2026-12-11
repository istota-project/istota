import { afterEach, expect, it, vi } from 'vitest';
import { getTransactions } from './api';

afterEach(() => {
  vi.unstubAllGlobals();
});

it('sends a picked account as exact_account, not as a pattern', async () => {
  const fetch = vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ status: 'ok', transactions: [], total: 0, page: 1, per_page: 100 }),
  }));
  vi.stubGlobal('fetch', fetch);

  await getTransactions({ exact_account: 'Assets:Bank:Checking', year: 2026 });

  const url = new URL(String((fetch.mock.calls[0] as unknown[])[0]), 'http://localhost');
  expect(url.pathname).toMatch(/\/api\/money\/transactions$/);
  expect(url.searchParams.get('exact_account')).toBe('Assets:Bank:Checking');
  expect(url.searchParams.has('account')).toBe(false);
});
