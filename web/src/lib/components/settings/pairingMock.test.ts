import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';

it('mints QR sign-in codes on the mock and walks one to connected', async () => {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const plugin = mockApi();
  const configure = plugin.configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  function request(method: string, path: string) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: raw.startsWith('{') ? JSON.parse(raw) : raw });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  }

  const minted = await request('POST', '/mobile/pairings');
  expect(minted.status).toBe(201);
  expect(minted.body.expires_in).toBe(300);
  const payload = JSON.parse(minted.body.payload);
  expect(payload).toMatchObject({ istota: 'pair', v: 1, server: minted.body.server });
  expect(payload.code).toMatch(/^[A-Za-z0-9_-]{43}$/);

  const seen: string[] = [];
  for (let i = 0; i < 8; i++) {
    seen.push((await request('GET', `/mobile/pairings/${minted.body.id}`)).body.status);
  }
  expect(new Set(seen)).toEqual(new Set(['pending', 'signing_in', 'connected']));
  expect(seen.at(-1)).toBe('connected');

  const second = await request('POST', '/mobile/pairings');
  expect((await request('DELETE', `/mobile/pairings/${second.body.id}`)).status).toBe(204);
  expect((await request('GET', `/mobile/pairings/${second.body.id}`)).body.status).toBe(
    'cancelled',
  );
  expect((await request('GET', '/mobile/pairings/abc')).status).toBe(404);

  for (let i = 0; i < 3; i++) await request('POST', '/mobile/pairings');
  expect((await request('POST', '/mobile/pairings')).status).toBe(429);
});
