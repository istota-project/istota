import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { TaxEstimateResponse } from '$lib/money/api';
import { mockApi } from '../../../../vite-mock-api';

// The estimate mock is a port of tax.py, so these drive it through its routes
// the way the taxes and settings pages do: one bundled rule (Colorado, 70%),
// California's state-AGI basis, an unbundled state, and a separate return.

function mockServer() {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  return function request(method: string, path: string, body?: unknown) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  };
}

const request = mockServer();

async function estimateWith(config: Record<string, unknown>): Promise<TaxEstimateResponse> {
  const put = await request('PUT', '/money/config/tax', config);
  expect(put.status).toBe(200);
  const got = await request('GET', '/money/tax/estimate');
  expect(got.status).toBe(200);
  return got.body;
}

it("follows Colorado's own 70% rule on a separate return", async () => {
  const est = await estimateWith({
    state: 'CO',
    filing_status: 'mfs',
    prior_year_federal_tax: 20_000,
    prior_year_state_tax: 5_000,
    prior_year_agi: 80_000,
    prior_year_state_agi: null,
  });
  expect(est.filing_status_label).toBe('Married filing separately');
  expect(est.safe_harbor_agi_threshold).toBe(75_000);
  // 80,000 is over the separate-return threshold, so 110% federally too.
  expect(est.safe_harbor_multiplier).toBe(1.1);
  expect(est.federal_required_annual_payment).toMatchObject({
    current_share: 0.9,
    prior_share: 1.1,
    prior_year_excluded: false,
  });

  const rap = est.state_required_annual_payment;
  expect(rap.current_share).toBe(0.7);
  expect(rap.prior_share).toBe(1.1);
  expect(rap.current_year).toBeCloseTo(est.state_tax * 0.7, 6);
  expect(rap.prior_year).toBeCloseTo(5_500, 6);
  expect(est.state_safe_harbor).toMatchObject({
    bundled: true,
    current_year_share: 0.7,
    has_prior_year_option: true,
    prior_year_share: 1,
    higher_share: 1.1,
    higher_when_agi_over: 75_000,
    agi_basis: 'federal',
    agi_source: 'federal',
    agi_used: 80_000,
    agi_assumed: false,
    excluded_when_current_agi_at_least: null,
    omitted_reason: '',
  });
  expect(est.state_safe_harbor?.provenance?.source).toBeTruthy();
});

it('reports no federal multiplier when only a prior-year state tax is entered', async () => {
  const est = await estimateWith({
    state: 'CO',
    filing_status: 'single',
    prior_year_federal_tax: 0,
    prior_year_state_tax: 5_000,
    prior_year_agi: 120_000,
  });
  expect(est.safe_harbor_multiplier).toBeNull();
  expect(est.federal_required_annual_payment.prior_share).toBeNull();
  expect(est.state_required_annual_payment.prior_share).toBe(1);
});

it("measures California's threshold on state AGI, federal AGI standing in", async () => {
  const fallback = await estimateWith({
    state: 'CA',
    filing_status: 'mfj',
    prior_year_federal_tax: 20_000,
    prior_year_state_tax: 5_000,
    prior_year_agi: 240_000,
    prior_year_state_agi: null,
  });
  expect(fallback.state_safe_harbor).toMatchObject({
    agi_basis: 'state',
    agi_source: 'federal',
    agi_used: 240_000,
    excluded_when_current_agi_at_least: 1_000_000,
  });
  expect(fallback.state_required_annual_payment.prior_share).toBe(1.1);

  const ownAgi = await estimateWith({ prior_year_state_agi: 100_000 });
  expect(ownAgi.state_safe_harbor).toMatchObject({ agi_source: 'state', agi_used: 100_000 });
  expect(ownAgi.state_required_annual_payment.prior_share).toBe(1);

  const neither = await estimateWith({ prior_year_agi: null, prior_year_state_agi: null });
  expect(neither.state_safe_harbor).toMatchObject({ agi_assumed: true, agi_source: null });
  expect(neither.state_required_annual_payment.prior_share).toBe(1.1);
});

it('applies the federal rule to a state with no bundled rule', async () => {
  // New York ships no data, so its brackets are the user's own.
  const year = (await request('GET', '/money/config/tax')).body.tax.tax_year;
  const schedule = await request('PUT', `/money/config/tax/schedules/${year}/NY/single`, {
    brackets: [[0, 0.05]],
    standard_deduction: 8_000,
  });
  expect(schedule.status).toBe(200);
  const est = await estimateWith({
    state: 'NY',
    filing_status: 'single',
    prior_year_federal_tax: 20_000,
    prior_year_state_tax: 5_000,
    prior_year_agi: 120_000,
    prior_year_state_agi: null,
  });
  expect(est.state_available).toBe(true);
  expect(est.state_safe_harbor).toMatchObject({
    bundled: false,
    provenance: null,
    current_year_share: 0.9,
    has_prior_year_option: true,
    prior_year_share: 1,
    higher_share: 1.1,
    higher_when_agi_over: 150_000,
    agi_basis: 'federal',
    agi_source: 'federal',
    agi_used: 120_000,
    agi_assumed: false,
  });
  expect(est.state_required_annual_payment).toMatchObject({ current_share: 0.9, prior_share: 1 });
});

it('returns both due figures and no method, refusing one sent', async () => {
  await estimateWith({ state: 'CO', filing_status: 'single', prior_year_federal_tax: 0 });
  const refused = await request('POST', '/money/tax/estimate', { method: 'safe_harbor' });
  expect(refused.status).toBe(400);
  const post = await request('POST', '/money/tax/estimate', {
    federal_estimated_paid: 1_000,
    state_estimated_paid: 100,
  });
  expect(post.status).toBe(200);
  const est: TaxEstimateResponse = post.body;
  expect(est).not.toHaveProperty('method');
  expect(est.inputs).toMatchObject({ federal_estimated_paid: 1_000, state_estimated_paid: 100 });
  const fedWithheld = est.federal_withholding + est.federal_estimated_paid;
  expect(est.federal_required_remaining).toBeCloseTo(
    Math.max(0, est.federal_required_annual_payment.amount - fedWithheld),
    6,
  );
  expect(est.federal_net_due).toBeCloseTo(
    Math.max(0, est.federal_total_liability - fedWithheld),
    6,
  );
  const stateWithheld = est.state_withholding + est.state_estimated_paid;
  expect(est.state_required_remaining).toBeCloseTo(
    Math.max(0, est.state_required_annual_payment.amount - stateWithheld),
    6,
  );
  expect(est.state_net_due).toBeCloseTo(Math.max(0, est.state_tax - stateWithheld), 6);

  const got = await request('GET', '/money/tax/estimate?method=safe_harbor');
  expect(got.body.federal_net_due).toBe(est.federal_net_due);
  expect(got.body).not.toHaveProperty('method');
});

const NO_W2 = {
  wages: 0,
  ss_wages: null,
  federal_withholding: 0,
  state_withholding: 0,
  w2_months: 12,
};

it('takes your own box 3 wages off your wage base, box 1 standing in when blank', async () => {
  const sameAsWages = await estimateWith({
    state: '',
    filing_status: 'single',
    you: { ...NO_W2, wages: 200_000 },
    spouse: { ...NO_W2, se_income_ytd: 0 },
  });
  const you = sameAsWages.earners.you;
  expect(you.se_income_annualized).toBeGreaterThan(0);
  expect(you.ss_wages_annualized).toBeGreaterThanOrEqual(200_000);
  expect(you.ss_wage_base_left).toBe(0);
  // Over the wage base, so the Medicare rate alone.
  expect(you.se_tax).toBeCloseTo(you.se_net_earnings * 0.029, 6);
  expect(sameAsWages.se_tax).toBeCloseTo(you.se_tax, 6);
  expect(sameAsWages.earners.spouse).toBeNull();
  expect(sameAsWages).not.toHaveProperty('se_ss_wages');

  const exempt = await estimateWith({ you: { ss_wages: 0 } });
  expect(exempt.earners.you.ss_wage_base_left).toBe(exempt.ss_wage_base);
  expect(exempt.earners.you.se_tax).toBeGreaterThan(you.se_tax);
  expect(exempt.inputs.you).toEqual({ ...NO_W2, wages: 200_000, ss_wages: 0 });
  expect(exempt.inputs.you).not.toHaveProperty('se_income_ytd');
});

it('runs Schedule SE per spouse on a joint return, and drops the spouse off it', async () => {
  const joint = await estimateWith({
    state: '',
    filing_status: 'mfj',
    you: { ...NO_W2 },
    spouse: { ...NO_W2, wages: 200_000, se_income_ytd: 20_000 },
  });
  const { you, spouse } = joint.earners;
  expect(spouse).not.toBeNull();
  // The spouse's W-2 uses up their own base, not yours.
  expect(you.ss_wage_base_left).toBe(joint.ss_wage_base);
  expect(spouse!.ss_wage_base_left).toBe(0);
  expect(spouse!.se_tax).toBeCloseTo(spouse!.se_net_earnings * 0.029, 6);
  expect(joint.se_tax).toBeCloseTo(you.se_tax + spouse!.se_tax, 6);
  expect(joint.se_income_ytd).toBeCloseTo(you.se_income_ytd + 20_000, 6);
  expect(joint.w2_income).toBe(200_000);

  const single = await estimateWith({ filing_status: 'single' });
  expect(single.earners.spouse).toBeNull();
  expect(single.se_tax).toBeCloseTo(single.earners.you.se_tax, 6);
  expect(single.w2_income).toBe(0);
  expect(single.inputs.spouse).toMatchObject({ wages: 200_000, se_income_ytd: 20_000 });
});

it('writes a posted earner through and refuses what the backend refuses', async () => {
  await estimateWith({
    filing_status: 'mfj',
    you: { ...NO_W2 },
    spouse: { ...NO_W2, se_income_ytd: 0 },
  });
  const post = await request('POST', '/money/tax/estimate', { spouse: { wages: 50_000 } });
  expect(post.status).toBe(200);
  expect(post.body.inputs.spouse.wages).toBe(50_000);
  expect((await request('GET', '/money/tax/estimate')).body.inputs.spouse.wages).toBe(50_000);
  expect((await request('GET', '/money/config/tax')).body.tax.spouse.wages).toBe(50_000);

  for (const body of [
    { you: { se_income_ytd: 1_000 } },
    { you: { w2_months: 13 } },
    { spouse: { ss_wages: -1 } },
    { w2_income: 1_000 },
  ]) {
    expect((await request('POST', '/money/tax/estimate', body)).status).toBe(400);
  }
  expect((await request('PUT', '/money/config/tax', { w2_income: 1 })).status).toBe(400);
  expect((await request('GET', '/money/tax/estimate')).body.inputs.spouse.wages).toBe(50_000);
});

it('drops the state safe harbor where there is no state tax', async () => {
  const est = await estimateWith({ state: 'TX' });
  expect(est.state_available).toBe(false);
  expect(est.state_safe_harbor).toBeNull();
});

it("counts a spouse's business loss as zero in Pennsylvania's starting income", async () => {
  const est = await estimateWith({
    state: 'PA',
    filing_status: 'mfj',
    you: { ...NO_W2, wages: 100_000 },
    spouse: { ...NO_W2, se_income_ytd: -20_000 },
  });
  const { you, spouse } = est.earners;
  expect(spouse!.se_income_annualized).toBeLessThan(0);
  expect(est.state_agi).toBeCloseTo(
    you.wages_annualized + Math.max(0, you.se_income_annualized) + spouse!.wages_annualized,
    6,
  );
  expect(est.state_agi).toBeGreaterThan(est.se_income_annualized + est.w2_income_annualized);
});

it('annualizes a business loss like a profit, as Schedule AI does', async () => {
  const est = await estimateWith({
    state: '',
    filing_status: 'mfj',
    you: { ...NO_W2, wages: 100_000 },
    spouse: { ...NO_W2, se_income_ytd: -6_000 },
  });
  // The mock's tax year is the current one, so fewer than 12 months have passed.
  expect(est.annualization_months).toBeLessThan(12);
  const factor = 12 / est.annualization_months;
  expect(est.earners.spouse!.se_income_annualized).toBeCloseTo(-6_000 * factor, 6);
});
