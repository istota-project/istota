import '@testing-library/jest-dom/vitest';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import Page from './+page.svelte';

// Each invoice's amounts in its own currency, and totals that never add two
// currencies together.

vi.mock('$app/paths', () => ({ base: '/istota', assets: '' }));

function row(over: Record<string, unknown>) {
  return {
    client_key: 'acme',
    date: '2026-05-01',
    status: 'outstanding',
    voided_at: null,
    void_reason: '',
    replaced_by: [],
    has_pdf: true,
    ...over,
  };
}

const ROWS = [
  row({ invoice_number: 'INV-000001', client: 'Globex', total: 1500, currency: 'USD' }),
  row({ invoice_number: 'INV-000002', client: 'Globex', total: 200.25, currency: 'USD' }),
  row({ invoice_number: 'FV/4/2026', client: 'Zermatt', total: 2400, currency: 'CHF' }),
  row({ invoice_number: 'INV-000003', client: 'Initech', total: 1250, currency: 'EUR' }),
  row({
    invoice_number: 'FV/3/2026',
    client: 'Zermatt',
    total: 900,
    currency: 'CHF',
    status: 'paid',
    paid_date: '2026-05-08',
    payment: {
      ledger_txn_id: 'c'.repeat(32),
      date: '2026-05-08',
      payee: 'Zermatt wire',
      amount: 900,
      account: 'Assets:Bank:CHF',
      ledger: 'main',
      decided_by: 'user',
    },
  }),
];

const REVIEW = {
  ledger_txn_id: 'a'.repeat(32),
  txn_date: '2026-05-20',
  amount: 2400,
  payee: 'Zermatt wire',
  account: 'Assets:Bank:CHF',
  currency: 'CHF',
  candidate_details: [
    { invoice_number: 'FV/4/2026', client: 'Zermatt', total: 2400, currency: 'CHF' },
  ],
};

let posts: { url: string; body: any }[];
let generateAnswer: (body: any) => unknown;

beforeEach(() => {
  posts = [];
  generateAnswer = () => ({});
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const path = decodeURIComponent(url.replace('/istota/api/money', ''));
      if (init?.method === 'POST') {
        const body = init.body ? JSON.parse(String(init.body)) : null;
        posts.push({ url: path, body });
        if (path === '/invoices/generate') return Response.json(generateAnswer(body));
        throw new Error(`Unexpected POST: ${path}`);
      }
      if (path.startsWith('/invoices?'))
        return Response.json({
          status: 'ok',
          invoices: ROWS,
          invoice_count: ROWS.length,
          outstanding_count: 4,
          payment_reviews: [REVIEW],
        });
      if (path === '/clients') return Response.json({ status: 'ok', clients: [] });
      if (path === '/business-settings')
        return Response.json({ status: 'ok', entities: [], services: [], defaults: null });
      if (path.startsWith('/invoice-details'))
        return Response.json({
          status: 'ok',
          invoice_number: 'FV/4/2026',
          currency: 'CHF',
          items: [
            {
              description: 'Consulting',
              detail: '',
              quantity: 16,
              rate: 150,
              discount: 50,
              amount: 2350,
            },
          ],
          lines_at_current_rates: false,
        });
      if (path === '/invoices/FV/4/2026/payment-candidates')
        return Response.json({
          status: 'ok',
          invoice_number: 'FV/4/2026',
          total: 2400,
          currency: 'CHF',
          bank_account: 'Assets:Bank:CHF',
          ledger: 'main',
          candidates: [
            {
              ledger_txn_id: 'b'.repeat(32),
              date: '2026-05-20',
              amount: 2400,
              currency: 'CHF',
              payee: 'Zermatt wire',
              account: 'Assets:Bank:CHF',
              ledger: 'main',
              fits: true,
              in_review: true,
            },
          ],
        });
      throw new Error(`Unexpected request: ${path}`);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function rowOf(number: string): HTMLElement {
  return screen.getByText(number).closest('.record-row') as HTMLElement;
}

describe('the invoice list', () => {
  it('shows each amount in its invoice currency', async () => {
    render(Page);
    await screen.findByText('FV/4/2026');
    expect(within(rowOf('INV-000001')).getByText('$1,500.00')).toBeInTheDocument();
    expect(within(rowOf('FV/4/2026')).getByText('CHF 2,400.00')).toBeInTheDocument();
    expect(within(rowOf('INV-000003')).getByText('€1,250.00')).toBeInTheDocument();
  });

  it('totals what is outstanding per currency, leaving paid invoices out', async () => {
    render(Page);
    const caption = await screen.findByText(/invoices \(4 outstanding/);
    expect(caption.textContent?.replace(/\s+/g, ' ')).toBe(
      '5 invoices (4 outstanding: $1,700.25 · CHF 2,400.00 · €1,250.00)',
    );
  });

  it('writes the lines and the payment of an invoice in its currency', async () => {
    render(Page);
    await fireEvent.click(await screen.findByText('FV/3/2026'));
    expect(await screen.findByText(/Paid by .* — Zermatt wire — CHF 900\.00/)).toBeInTheDocument();
    expect(await screen.findByText('CHF 2,350.00')).toBeInTheDocument();
    expect(screen.getByText(/16 × CHF 150\.00/)).toBeInTheDocument();
    expect(screen.getByText('-CHF 50.00')).toBeInTheDocument();
  });
});

it('names a payment under review and its candidates in their currency', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: /Payments to review \(1\)/ }));
  expect(screen.getByText(/CHF 2,400\.00 on .* Zermatt wire/)).toBeInTheDocument();
  expect(
    screen.getByRole('button', { name: 'Settle FV/4/2026 (Zermatt, CHF 2,400.00)' }),
  ).toBeInTheDocument();
});

it('lists the credits that could pay an invoice in its currency', async () => {
  render(Page);
  await fireEvent.keyDown(await screen.findByLabelText('Actions for FV/4/2026'), { key: 'Enter' });
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Match payment…' }));
  const dialog = await screen.findByRole('dialog');
  expect(await within(dialog).findByText(/nearest CHF 2,400\.00 first/)).toBeInTheDocument();
  expect(within(dialog).getByText('CHF 2,400.00')).toBeInTheDocument();
});

describe('generating invoices', () => {
  function invoice(number: string, total: number, currency: string) {
    return {
      invoice_number: number,
      client_key: 'acme',
      client: 'Acme',
      group: '',
      items: 1,
      total,
      currency,
      terms: '30',
      entry_uids: [number],
      entry_descriptions: ['work'],
    };
  }
  function answer(dryRun: boolean, invoices: ReturnType<typeof invoice>[]) {
    return {
      status: 'ok',
      dry_run: dryRun,
      invoice_count: invoices.length,
      // The server's own total adds every currency; the dialog must not show it.
      total: invoices.reduce((sum, inv) => sum + inv.total, 0),
      invoices,
      notifications: 'none',
    };
  }

  it('previews each invoice in its currency and totals a mismatch per currency', async () => {
    generateAnswer = (body) =>
      body.dry_run
        ? answer(true, [invoice('INV-000010', 450, 'USD'), invoice('FV/5/2026', 300, 'CHF')])
        : answer(false, [
            invoice('INV-000010', 450, 'USD'),
            invoice('FV/5/2026', 300, 'CHF'),
            invoice('INV-000011', 50, 'USD'),
          ]);
    render(Page);
    await fireEvent.click(await screen.findByRole('button', { name: 'Generate invoices' }));
    const dialog = await screen.findByRole('dialog');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Preview' }));
    expect(await within(dialog).findByText('CHF 300.00')).toBeInTheDocument();
    expect(within(dialog).getByText('$450.00')).toBeInTheDocument();

    await fireEvent.click(within(dialog).getByRole('button', { name: 'Issue 2 invoices' }));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      '3 issued for $500.00 · CHF 300.00, against 2 previewed for $450.00 · CHF 300.00.',
    );
  });
});
