import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { GenerateInvoicesResponse } from './api';
import { exemptLimitWarnings } from './exemptLimit';
import { mockApi } from '../../../vite-mock-api';

// The Generate invoices dialog is checked in the browser against this mock, so
// its preview has to carry a refused client and the exemption-limit warning.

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
      req.url = `/istota/api/money${path}`;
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

it('previews a refused client beside a zw invoice that warns near the limit', async () => {
  const request = mockServer();
  const answer = await request('POST', '/invoices/generate', { dry_run: true });
  expect(answer.status).toBe(200);
  const preview: GenerateInvoicesResponse = answer.body;

  expect(preview.refused?.map((r) => [r.client_key, r.error])).toEqual([
    ['beta', 'buyer_vat_id_missing'],
  ]);
  expect(preview.invoices.some((inv) => inv.client_key === 'beta')).toBe(false);

  const krak = preview.invoices.find((inv) => inv.client_key === 'krak');
  expect(krak?.exempt_limit?.level).toBe('warning');
  expect(Number(krak?.exempt_limit?.percent)).toBeGreaterThanOrEqual(80);
  expect(Number(krak?.exempt_limit?.pending)).toBe(krak?.total);
  expect(
    exemptLimitWarnings(preview.invoices, [{ key: 'jdg', name: 'JDG' } as never]),
  ).toHaveLength(1);
});

it('issues the rest and refuses the same client, as generation does', async () => {
  const request = mockServer();
  const answer = await request('POST', '/invoices/generate', { dry_run: false });
  expect(answer.status).toBe(422);
  expect(answer.body.error).toBe('buyer_vat_id_missing');
  expect(answer.body.refused.map((r: { client_key: string }) => r.client_key)).toEqual(['beta']);
  expect(
    answer.body.invoices.some((inv: { client_key: string }) => inv.client_key === 'krak'),
  ).toBe(true);
});
