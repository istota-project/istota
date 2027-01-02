import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../vite-mock-api';

it('keeps a saved reading preference on the mock, so the next page opens with it', async () => {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  function request(method: string, path: string, body?: unknown) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end: (raw: string) => resolve({ status: res.statusCode, body: JSON.parse(raw) }),
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  }

  const wanted = { font: 'serif', size_percent: 100, spacing: 'normal', width: 'wide' };
  await request('PUT', '/settings/reading', { font: 'serif' });
  expect((await request('PUT', '/settings/reading', { width: 'wide' })).body).toEqual(wanted);
  const refused = await request('PUT', '/settings/reading', { font: 'system', size_percent: 105 });
  expect([refused.status, refused.body.field]).toEqual([400, 'size_percent']);
  expect((await request('GET', '/me')).body.reading).toEqual(wanted);
});
