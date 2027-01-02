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
  ['', 409, undefined],
  ['google', 409, undefined],
  ['no-aliases', 200, 0],
  ['aliases', 200, 12],
  ['aliases-fail', 500, undefined],
])('serves the aliases of %s', async (state, status, count) => {
  const answer = await (await serve(state))('/settings/aliases');
  expect([answer.status, answer.body.aliases?.length]).toEqual([status, count]);
});

it('serves an alias of each kind, and mail in each state', async () => {
  const get = await serve('aliases');
  const { aliases } = (await get('/settings/aliases')).body;
  expect(new Set(aliases.map((row: any) => row.purpose))).toEqual(
    new Set(['notify', 'signup', 'discard', 'feed']),
  );
  // A link from the Feeds settings finds its alias here.
  const fed = (await get('/feeds/sources')).body.sources.flatMap((s: any) => s.addresses);
  const byId = (rows: any[], key: string) =>
    Object.fromEntries(rows.map((row) => [row.id, [row[key], row.status]]));
  expect(byId(fed, 'address')).toEqual(
    byId(
      aliases.filter((row: any) => row.purpose === 'feed'),
      'alias',
    ),
  );
  const mail = (await get('/settings/aliases/6/messages')).body;
  expect(mail.messages[0].body).toContain('https://');
  const older = (await get(`/settings/aliases/6/messages?before=${mail.before}`)).body;
  expect(older.messages[0].id).toBeLessThan(mail.before);
  expect((await get('/settings/aliases/1/messages')).body.messages[0].body_expired).toBe(true);
  expect((await get('/settings/aliases/4/messages')).status).toBe(500);
  expect((await get('/settings/aliases/99/messages')).status).toBe(404);
  const notices = (await get('/notifications?filter=all&limit=50')).body.notifications;
  expect(notices[0].link).toBe('/settings/email/open/6');
});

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
