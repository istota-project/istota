import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import type { RevenueRegisterResponse } from './api';
import { mockApi } from '../../../vite-mock-api';

// The revenue register page is checked in the browser against this mock, so
// it has to reach every state the page draws.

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
  return function request(path: string) {
    return new Promise<{ status: number; text: string }>((resolve) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = 'GET';
      req.url = `/istota/api/money${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(text: string | Buffer) {
          resolve({ status: res.statusCode, text: String(text) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, text: '' }));
    });
  };
}

const request = mockServer();

it('serves jdg rows across two rates, PLN and USD, a missing rate and a limit near 80%', async () => {
  const answer = await request('/revenue-register?entity=jdg&year=2027');
  expect(answer.status).toBe(200);
  const body: RevenueRegisterResponse = JSON.parse(answer.text);
  expect(new Set(body.rows.map((r) => r.currency))).toEqual(new Set(['PLN', 'USD']));
  expect(Object.keys(body.totals.by_rate)).toEqual(['12', '8.5', '?']);
  expect(body.rows.filter((r) => r.flagged)).toHaveLength(1);
  expect(body.exempt_limit?.level).toBe('warning');
  expect(Number(body.exempt_limit?.percent)).toBeGreaterThanOrEqual(80);
  expect(body.exempt_limit?.prorated).toBe(true);
});

it('serves the CSV and refuses an entity without a Polish jurisdiction', async () => {
  const csv = await request('/revenue-register?entity=jdg&year=2027&format=csv');
  expect(csv.text.split('\n')[0]).toMatch(/^Lp,data wpisu,data uzyskania przychodu/);
  expect((await request('/revenue-register?entity=main')).status).toBe(400);
  expect((await request('/revenue-register?entity=nope')).status).toBe(404);
});
