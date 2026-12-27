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

const FILING_STATUSES = [
  { value: 'single', label: 'Single' },
  { value: 'mfj', label: 'Married filing jointly' },
  { value: 'mfs', label: 'Married filing separately' },
  { value: 'hoh', label: 'Head of household' },
];
const THRESHOLDS = { single: 150_000, mfj: 150_000, mfs: 75_000, hoh: 150_000 };

const NO_PROVENANCE = {
  year: null,
  requested_year: null,
  is_fallback: false,
  is_stale: false,
  overridden: false,
  source: '',
  source_url: '',
  verified_on: '',
};

// CA has a bundled rule measured on state AGI, NY rates entered by hand and
// no bundled rule, TX no income tax.
function stateBlock(code: string, status: string) {
  const base = {
    code,
    starts_from: 'federal_agi',
    installment_schedule: null,
    standard_deduction: { value: null, overridden: false },
    brackets: { value: [[0, 0.05]], overridden: false },
    provenance: NO_PROVENANCE,
    safe_harbor: null,
    safe_harbor_omitted_reason: '',
  };
  if (code === 'CA') {
    return {
      ...base,
      name: 'California',
      taxes_income: true,
      available: true,
      reason: '',
      safe_harbor: {
        current_year_share: 0.9,
        prior_year: {
          share: 1,
          higher_share: 1.1,
          higher_when_agi_over: status === 'mfs' ? 75_000 : 150_000,
          agi_basis: 'state',
          excluded_when_current_agi_at_least: status === 'mfs' ? 500_000 : 1_000_000,
        },
        provenance: NO_PROVENANCE,
      },
    };
  }
  if (code === 'NY') {
    return {
      ...base,
      name: 'New York',
      taxes_income: true,
      available: true,
      reason: '',
      safe_harbor_omitted_reason: 'Its instructions could not be read.',
    };
  }
  return {
    ...base,
    name: 'Texas',
    taxes_income: false,
    available: false,
    reason: 'no_income_tax',
    brackets: { value: [], overridden: false },
  };
}

let tax: Record<string, unknown> = {};
let listStatuses = true;
const puts: Record<string, unknown>[] = [];
const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
  const [path, query] = url.split('?');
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
  if (path.endsWith('/config/tax/jurisdictions')) {
    if (!listStatuses) return Response.json({ jurisdictions: [] });
    return Response.json({
      jurisdictions: [],
      filing_statuses: FILING_STATUSES,
      safe_harbor_agi_threshold: THRESHOLDS,
    });
  }
  if (path.endsWith('/config/tax/resolved')) {
    const params = new URLSearchParams(query ?? '');
    const state = params.has('state') ? params.get('state')! : (tax.state as string);
    if (!state) return Response.json(null);
    const status = params.get('filing_status') ?? (tax.filing_status as string);
    return Response.json({
      status: 'ok',
      tax_year: 2026,
      filing_status: status,
      federal: {
        standard_deduction: { value: null, overridden: false },
        brackets: { value: [[0, 0.1]], overridden: false },
        provenance: NO_PROVENANCE,
      },
      payroll: {},
      state: stateBlock(state, status),
    });
  }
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
    prior_year_state_agi: null,
  };
  listStatuses = true;
  puts.length = 0;
  fetcher.mockClear();
  vi.stubGlobal('fetch', fetcher);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function openSelect(label: string) {
  const trigger = await screen.findByLabelText(label);
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
}

async function pick(label: string, option: string) {
  await openSelect(label);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}

async function hintFor(label: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `About ${label}` }));
  return screen.findByText(/^Over /);
}

it('says an unentered prior-year AGI means 110%, and saves one typed in', async () => {
  render(Page);
  const agi = await screen.findByRole('spinbutton', { name: /^Federal adjusted gross income/ });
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
  const agi = await screen.findByRole('spinbutton', { name: /^Federal adjusted gross income/ });
  expect(agi).toHaveProperty('value', '120000');
  await fireEvent.input(agi, { target: { value: '' } });
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  expect(puts).toEqual([{ prior_year_agi: null }]);
});

it('offers the filing statuses the server lists, and saves the one picked', async () => {
  render(Page);
  await openSelect('Filing status');
  const options = await screen.findAllByRole('option');
  expect(options.map((o) => o.textContent?.trim())).toEqual(FILING_STATUSES.map((s) => s.label));
  const hoh = screen.getByRole('option', { name: 'Head of household' });
  await fireEvent.pointerUp(hoh, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(hoh);
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  expect(puts).toEqual([{ filing_status: 'hoh' }]);
});

it('offers only the current status when the server lists none', async () => {
  listStatuses = false;
  render(Page);
  await openSelect('Filing status');
  const options = await screen.findAllByRole('option');
  expect(options.map((o) => o.textContent?.trim())).toEqual(['single']);
});

it('names the federal AGI threshold for the selected status', async () => {
  render(Page);
  expect((await hintFor('Federal adjusted gross income')).textContent).toMatch(/^Over \$150,000,/);
  cleanup();

  // Follows an unsaved pick, not only the stored status.
  render(Page);
  await pick('Filing status', 'Married filing separately');
  expect((await hintFor('Federal adjusted gross income')).textContent).toMatch(/^Over \$75,000,/);
});

it("asks for state AGI where the state's rule measures on it, and saves it", async () => {
  tax.state = 'CA';
  tax.filing_status = 'mfs';
  render(Page);
  const stateAgi = await screen.findByRole('spinbutton', { name: /State adjusted gross income/ });
  expect(
    screen.getByText(/neither is federal adjusted gross income, so the estimate assumes 110%/),
  ).toBeTruthy();
  expect((await hintFor('State adjusted gross income')).textContent).toMatch(
    /^Over \$75,000 of last year's California AGI, the prior-year side is 110% of last year's state tax rather than 100%\./,
  );
  // A bundled rule: nothing to say about the federal rule standing in.
  expect(screen.queryByText(/not bundled/)).toBeNull();

  await fireEvent.input(stateAgi, { target: { value: '160000' } });
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  expect(puts).toEqual([{ prior_year_state_agi: 160_000 }]);
});

it('says federal AGI stands in for a blank state AGI', async () => {
  tax.state = 'CA';
  tax.prior_year_agi = 140_000;
  render(Page);
  expect(
    await screen.findByText('Not entered, so your federal adjusted gross income is used.'),
  ).toBeTruthy();
});

it("says when a state's own rule is not bundled", async () => {
  tax.state = 'NY';
  render(Page);
  expect(
    await screen.findByText(
      "New York's own safe-harbor rule is not bundled, so the estimate applies the federal rule to its tax. Its instructions could not be read.",
    ),
  ).toBeTruthy();
  expect(screen.queryByRole('spinbutton', { name: /State adjusted gross income/ })).toBeNull();
});

it('says nothing about a safe-harbor rule for a state with no income tax', async () => {
  tax.state = 'TX';
  render(Page);
  await screen.findByRole('spinbutton', { name: /State tax/ });
  await screen.findByText(/levies no individual income tax, so nothing here/);
  expect(screen.queryByText(/not bundled/)).toBeNull();
  expect(screen.queryByRole('spinbutton', { name: /State adjusted gross income/ })).toBeNull();
});
