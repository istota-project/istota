/** Each `VITE_MOCK_MAIL` state serves what Settings > Email draws it from. */
import { afterEach, expect, it, vi } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';

async function serve(state: string) {
  vi.stubEnv('VITE_MOCK_MAIL', state);
  vi.resetModules();
  const { mockApi } = await import('../../../../vite-mock-api');
  let middleware!: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  return (path: string) =>
    new Promise<{ status: number; body: any }>((done) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = 'GET';
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          done({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => done({ status: 404, body: null }));
    });
}

afterEach(() => vi.unstubAllEnvs());

it.each([
  ['', { mailbox: true, accounts: 200, google: false, managed: false }],
  ['google', { mailbox: true, accounts: 200, google: true, managed: false }],
  ['google-only', { mailbox: true, accounts: 404, google: true, managed: false }],
  ['no-accounts', { mailbox: true, accounts: 404, google: false, managed: false }],
  ['no-mailbox', { mailbox: false, accounts: 200, google: false, managed: false }],
  ['managed', { mailbox: true, accounts: 200, google: false, managed: true }],
])('serves %s', async (state, expected) => {
  const get = await serve(state);
  const me = (await get('/me')).body;
  const { profile } = (await get('/settings/profile')).body;
  expect({
    mailbox: me.contact.email !== null,
    accounts: (await get('/settings/mail-accounts')).status,
    google: me.features.google_workspace_enabled,
    managed: profile.managed.includes('trusted_email_senders'),
  }).toEqual(expected);
});
