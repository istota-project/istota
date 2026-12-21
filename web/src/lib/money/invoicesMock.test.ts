import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type {
  InvoiceCandidatesResponse,
  InvoiceDetailsResponse,
  InvoicesResponse,
  PaymentCandidatesResponse,
} from './api';
import { mockApi } from '../../../vite-mock-api';

// The invoices page is checked in the browser against this mock, so it has to
// reach every currency state the page draws: invoices in USD and in another
// currency, outstanding and paid, a payment review and the link dialog.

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
  return function request<T>(path: string) {
    return new Promise<T>((resolve, reject) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = 'GET';
      req.url = `/istota/api/money${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(text: string | Buffer) {
          resolve(JSON.parse(String(text)) as T);
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => reject(new Error(`not mocked: ${path}`)));
    });
  };
}

const request = mockServer();

it('lists invoices in USD and in CHF or EUR, outstanding and paid', async () => {
  const body = await request<InvoicesResponse>('/invoices?show_all=true');
  const states = new Set(body.invoices.map((i) => `${i.currency}:${i.status}`));
  expect(states).toContain('USD:outstanding');
  expect(states).toContain('USD:paid');
  expect(states).toContain('CHF:outstanding');
  expect(states).toContain('CHF:paid');
  expect(states).toContain('EUR:outstanding');
  const [review] = body.payment_reviews;
  expect(review.currency).toBe('CHF');
  expect(review.candidate_details.every((c) => c.currency === 'CHF')).toBe(true);
});

it('answers details, payment candidates and invoice candidates in the invoice currency', async () => {
  const details = await request<InvoiceDetailsResponse>(
    `/invoice-details?invoice_number=${encodeURIComponent('FV/4/2026')}`,
  );
  expect(details.currency).toBe('CHF');
  expect(details.items.length).toBeGreaterThan(0);

  const candidates = await request<PaymentCandidatesResponse>(
    `/invoices/${encodeURIComponent('FV/4/2026')}/payment-candidates`,
  );
  expect(candidates.currency).toBe('CHF');
  expect(candidates.candidates.map((c) => c.currency)).toEqual(['CHF']);

  const fromCredit = await request<InvoiceCandidatesResponse>(
    '/transactions/mock-7/invoice-candidates',
  );
  expect(fromCredit.credit.currency).toBe('CHF');
  expect(fromCredit.invoices.map((i) => i.invoice_number)).toEqual(['FV/4/2026']);
});
