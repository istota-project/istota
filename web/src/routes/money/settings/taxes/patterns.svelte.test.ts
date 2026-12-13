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
import { notifyError } from '@minot/ui/stores/notices';

const PROBLEM = 'Count at least one account, or add a pattern, with no blank rows.';

let patterns = { se_income: ['Income:Consulting'], se_expense: ['Expenses:Business'] };
let failSave = false;
let failReload = false;
let failTotals = false;
let noTaxLedger = false;
const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
  const path = url.split('?')[0];
  if (path.endsWith('/config/tax/patterns')) {
    if (init?.method === 'PUT') {
      if (failSave)
        return new Response(JSON.stringify({ error: 'Could not save' }), { status: 400 });
      patterns = JSON.parse(init.body as string);
    }
    if (failReload && !init?.method)
      return new Response(JSON.stringify({ error: 'Could not load' }), { status: 500 });
    return Response.json({ status: 'ok', patterns });
  }
  if (path.endsWith('/config/tax'))
    return Response.json({ tax: { tax_year: 2026, filing_status: 'single', state: '' } });
  if (path.endsWith('/config/tax/jurisdictions')) return Response.json({ jurisdictions: [] });
  if (path.endsWith('/config/tax/resolved')) return Response.json(null);
  // The tax ledger's accounts, whatever ledger the header selects.
  if (path.endsWith('/config/tax/accounts')) {
    if (failTotals) return new Response(JSON.stringify({ error: 'No ledger' }), { status: 502 });
    if (noTaxLedger) return Response.json({ status: 'ok', ledger: null, reason: 'no_tax_ledger' });
    const row = (account: string, amount: number, posted = true) => ({
      account,
      amount,
      posted,
      counted_as: [],
      unconverted: [],
    });
    return Response.json({
      status: 'ok',
      ledger: 'studio',
      reason: null,
      year: 2026,
      accounts: [
        row('Expenses:Business', 50),
        row('Income:Consulting', 900),
        row('Income:Consulting:Retainer', 100),
        row('Income:Interest', 100),
        row('Income:Other', 0, false),
      ],
      patterns: { se_income: [], se_expense: [] },
      uncounted: [],
    });
  }
  throw new Error(`Unexpected request: ${url}`);
});

beforeEach(() => {
  patterns = { se_income: ['Income:Consulting'], se_expense: ['Expenses:Business'] };
  failSave = false;
  failReload = false;
  failTotals = false;
  noTaxLedger = false;
  fetcher.mockClear();
  vi.stubGlobal('fetch', fetcher);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('loads, adds and removes patterns and saves both lists through one PUT', async () => {
  render(Page);
  expect(await screen.findByDisplayValue('Income:Consulting')).toBeTruthy();
  expect(screen.getByText(/anchored at the start/)).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Add SE income pattern' }));
  const input = screen.getByLabelText('SE income pattern 2');
  await fireEvent.focus(input);
  expect(await screen.findByRole('option', { name: 'Income:Other' })).toBeTruthy();
  expect(screen.queryByRole('option', { name: 'Expenses:Business' })).toBeNull();
  await fireEvent.input(input, { target: { value: 'Income:Other' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Remove SE income pattern 1' }));
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  const writes = fetcher.mock.calls.filter(([, init]) => init?.method === 'PUT');
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe('/istota/api/money/config/tax/patterns');
  expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
    se_income: ['Income:Other'],
    se_expense: ['Expenses:Business'],
  });
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(false));
});

it.each(['income', 'expenses'])(
  'blocks an empty SE %s list without losing dirty state',
  async (kind) => {
    render(Page);
    await screen.findByDisplayValue('Income:Consulting');
    await fireEvent.click(screen.getByRole('button', { name: `Remove SE ${kind} pattern 1` }));
    await waitFor(() => expect(get(headerSave)?.disabled).toBe(true));
    expect(get(headerSave)?.dirty).toBe(true);
    expect(screen.getByText(PROBLEM)).toBeTruthy();
  },
);

it('saves other tax settings when no patterns are stored', async () => {
  patterns = { se_income: [], se_expense: [] };
  render(Page);
  await screen.findByRole('button', { name: 'Add SE income pattern' });
  await waitFor(() => expect(get(headerSave)?.disabled).toBe(false));
  expect(screen.getAllByText('None set, so the estimate counts none.')).toHaveLength(2);
  expect(screen.queryByText(PROBLEM)).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'Add SE income pattern' }));
  await waitFor(() => expect(get(headerSave)?.disabled).toBe(true));
  expect(screen.getAllByText(PROBLEM)).toHaveLength(2);
});

it('sends patterns trimmed', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  await fireEvent.input(input, { target: { value: ' Income:Other ' } });
  await get(headerSave)!.save();
  expect(patterns.se_income).toEqual(['Income:Other']);
});

it('marks an invalid regular expression beside its field and blocks Save', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  await fireEvent.input(input, { target: { value: 'Income:[' } });
  await waitFor(() => expect(get(headerSave)?.disabled).toBe(true));
  expect(screen.getByText('Not a valid regular expression.')).toBeTruthy();
});

it('marks a pattern that matches every account', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  await fireEvent.input(input, { target: { value: 'Income:Consulting|' } });
  await waitFor(() => expect(get(headerSave)?.disabled).toBe(true));
  expect(screen.getByText('This matches every account.')).toBeTruthy();
});

it('lists what each pattern matches in the tax ledger, following unsaved edits', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  expect(await screen.findByText('From the studio ledger, with 2026 totals.')).toBeTruthy();
  const income = await screen.findByRole('list', { name: 'SE income pattern 1 matches' });
  expect(income.textContent).toContain('Income:Consulting:Retainer');
  expect(income.textContent).toContain('$900.00');
  expect(income.textContent).not.toContain('Income:Interest');
  expect(screen.getByRole('list', { name: 'SE expenses pattern 1 matches' }).textContent).toContain(
    '$50.00',
  );

  await fireEvent.input(input, { target: { value: 'income' } });
  await waitFor(() =>
    expect(screen.getByRole('list', { name: 'SE income pattern 1 matches' }).textContent).toContain(
      'Income:Interest',
    ),
  );

  await fireEvent.input(input, { target: { value: 'Consulting' } });
  expect(await screen.findByText('Matches no account in studio.')).toBeTruthy();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(0);
});

it('names the accounts with postings that no pattern counts', async () => {
  render(Page);
  await screen.findByDisplayValue('Income:Consulting');
  const notice = await screen.findByText(/Not counted, with postings in 2026/);
  expect(notice.textContent).toContain('Income:Interest ($100.00)');
  expect(notice.textContent).not.toContain('Income:Other');
});

it('stores an exact pattern for a ticked account, and its subtree on request', async () => {
  patterns = { se_income: ['Income:Interest'], se_expense: ['Expenses:Business'] };
  render(Page);
  const consulting = await screen.findByRole('checkbox', { name: 'Income:Consulting' });
  await fireEvent.click(consulting);
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  const subtree = await screen.findByRole('checkbox', {
    name: 'Count the subaccounts of Income:Consulting',
  });
  await fireEvent.click(subtree);
  // Covered by the parent's subtree pattern, so not separately pickable.
  const retainer = screen.getByRole('checkbox', { name: 'Income:Consulting:Retainer' });
  expect((retainer as HTMLInputElement).checked).toBe(true);
  expect((retainer as HTMLInputElement).disabled).toBe(true);
  await get(headerSave)!.save();
  expect(patterns.se_income).toEqual(['Income:Interest', '(?-i:Income:Consulting)(?::|$)']);
});

it('unticking a picked account removes its pattern', async () => {
  patterns = {
    se_income: ['(?-i:Income:Consulting)$', 'Income:Interest'],
    se_expense: ['Expenses:Business'],
  };
  render(Page);
  const consulting = await screen.findByRole('checkbox', { name: 'Income:Consulting' });
  expect((consulting as HTMLInputElement).checked).toBe(true);
  await fireEvent.click(consulting);
  await get(headerSave)!.save();
  expect(patterns.se_income).toEqual(['Income:Interest']);
});

it('says so when no ledger is used for tax calculations', async () => {
  noTaxLedger = true;
  render(Page);
  await screen.findByDisplayValue('Income:Consulting');
  expect(await screen.findByText(/No ledger is used for tax calculations/)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Choose one under Ledgers' })).toBeTruthy();
});

it('leaves the account lists out when the tax ledger cannot be read', async () => {
  failTotals = true;
  render(Page);
  await screen.findByDisplayValue('Income:Consulting');
  expect(await screen.findByText(/could not be read/)).toBeTruthy();
  expect(screen.queryByRole('list', { name: 'SE income pattern 1 matches' })).toBeNull();
  expect(screen.queryByText(/Matches no account/)).toBeNull();
});

it('can still save after a reload fails', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  await fireEvent.input(input, { target: { value: 'Income:Other' } });
  failReload = true;
  await get(headerSave)!.save();
  failReload = false;
  await fireEvent.input(screen.getByDisplayValue('Income:Other'), {
    target: { value: 'Income:Third' },
  });
  await waitFor(() => expect(get(headerSave)?.disabled).toBe(false));
  await get(headerSave)!.save();
  expect(patterns.se_income).toEqual(['Income:Third']);
});

it('keeps edits after a failed save so they can be retried', async () => {
  render(Page);
  const input = await screen.findByDisplayValue('Income:Consulting');
  await fireEvent.input(input, { target: { value: 'Income:Other' } });
  failSave = true;
  vi.mocked(notifyError).mockClear();
  await get(headerSave)!.save();
  // The page reports its own failure; the header save must not add a second notice.
  expect(vi.mocked(notifyError).mock.calls).toEqual([['Could not save']]);
  expect(get(headerSave)?.dirty).toBe(true);
  expect(screen.getByDisplayValue('Income:Other')).toBeTruthy();
  failSave = false;
  await get(headerSave)!.save();
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(false));
});
