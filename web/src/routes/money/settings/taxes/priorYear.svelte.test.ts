import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { headerSave } from '@minot/ui/stores/headerSave';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('@minot/ui/stores/notices', () => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
import Page from './+page.svelte';

let tax: Record<string, unknown> = {};
const puts: Record<string, unknown>[] = [];
const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
  const path = url.split('?')[0];
  if (path.endsWith('/config/tax')) {
    if (init?.method === 'PUT') {
      const patch = JSON.parse(init.body as string);
      puts.push(patch);
      tax = { ...tax, ...patch };
    }
    return Response.json({ tax });
  }
  if (path.endsWith('/config/tax/patterns'))
    return Response.json({ patterns: { se_income: [], se_expense: [] } });
  if (path.endsWith('/config/tax/jurisdictions')) return Response.json({ jurisdictions: [] });
  if (path.endsWith('/config/tax/resolved')) return Response.json(null);
  if (path.endsWith('/accounts')) return Response.json({ accounts: [] });
  throw new Error(`Unexpected request: ${url}`);
});

beforeEach(() => {
  tax = {
    tax_year: 2026,
    filing_status: 'single',
    state: '',
    prior_year_federal_tax: 60_000,
    prior_year_state_tax: 0,
    prior_year_agi: null,
  };
  puts.length = 0;
  fetcher.mockClear();
  vi.stubGlobal('fetch', fetcher);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('says an unentered prior-year AGI means 110%, and saves one typed in', async () => {
  render(Page);
  const agi = await screen.findByRole('spinbutton', { name: /Adjusted gross income/ });
  expect(screen.getByText(/assumes 110% of last year/)).toBeTruthy();
  expect(screen.getByRole('spinbutton', { name: /^Federal tax/ })).toHaveProperty('value', '60000');
  // No state picked, so no state figure to ask for.
  expect(screen.queryByRole('spinbutton', { name: /State tax/ })).toBeNull();

  await fireEvent.input(agi, { target: { value: '300000' } });
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  expect(puts).toEqual([{ prior_year_agi: 300_000 }]);
  await waitFor(() => expect(screen.queryByText(/assumes 110% of last year/)).toBeNull());
});

it('clears the prior-year AGI to null, not zero', async () => {
  tax.prior_year_agi = 120_000;
  render(Page);
  const agi = await screen.findByRole('spinbutton', { name: /Adjusted gross income/ });
  expect(agi).toHaveProperty('value', '120000');
  await fireEvent.input(agi, { target: { value: '' } });
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  expect(puts).toEqual([{ prior_year_agi: null }]);
});
