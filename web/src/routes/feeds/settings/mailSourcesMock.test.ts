import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';

it('serves the mail sources of the feeds settings page on the mock dev server', async () => {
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
      req.url = `/istota/api/feeds${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 404, body: null }));
    });
  }

  const listing = (await request('GET', '/sources')).body;
  expect(listing.access).toBe('ok');
  const kinds = (sources: any[]) => [...new Set(sources.map((s) => s.kind))];
  expect(kinds(listing.sources)).toEqual(['gmail', 'alias', 'imap']);
  const [label] = listing.sources;
  expect(listing.sources[1].last_error_reason).toBe('label_not_found');
  const feeds = label.feeds.filter((n: any) => !n.removed).map((n: any) => n.feed_id);
  expect(new Set(feeds).size).toBeLessThan(feeds.length);

  const [one, two] = label.feeds.filter((n: any) => !n.removed);
  const at = (id: number, action = '') => `/sources/${label.id}/feeds/${id}${action}`;
  const merged = await request('POST', at(one.id, '/merge'), { into: two.id });
  expect(merged.body.source.feeds.find((n: any) => n.id === one.id).title).toBe(two.title);
  const removed = await request('POST', at(one.id, '/remove'), {});
  expect(removed.body.source.feeds.find((n: any) => n.id === two.id).removed).toBe(true);
  const restored = await request('POST', at(two.id, '/restore'), {});
  expect(restored.body.source.feeds.find((n: any) => n.id === one.id).removed).toBe(true);
  const split = await request('POST', at(two.id, '/split'), {
    match_text: 'garden edition',
    title: 'The garden one',
  });
  expect(split.body.source.feeds.some((n: any) => n.title === 'The garden one')).toBe(true);

  const added = await request('POST', '/sources', { label_id: 'Label_13', category: null });
  expect(added.body.source.label).toBe('Recipes');
  expect((await request('POST', '/sources', { label_id: 'Label_13' })).status).toBe(400);
  expect((await request('POST', '/refresh', {})).body.sources_queued).toBe(
    listing.sources.length + 1,
  );
  expect((await request('DELETE', `/sources/${added.body.source.id}`)).status).toBe(200);

  const made = (await request('POST', '/sources/alias', { name: 'Poetry' })).body.source;
  expect(made.addresses).toHaveLength(1);
  const twice = (await request('POST', `/sources/${made.id}/addresses`, {})).body.source;
  expect(twice.addresses).toHaveLength(2);
  const [, first] = twice.addresses;
  const off = await request('POST', `/sources/${made.id}/addresses/${first.id}/revoke`, {});
  expect(off.body.source.addresses.map((a: any) => a.status)).toEqual(['live', 'revoked']);
  const folder = { account_id: 1, folder: 'Poems' };
  expect((await request('POST', '/sources/imap', folder)).body.source.account.label).toBe('Work');

  const open = async (state: string) => {
    await request('GET', `/sources/mock-state?state=${state}`);
    return (await request('GET', '/sources')).body;
  };
  for (const [state, kind] of [
    ['gmail', 'gmail'],
    ['address', 'alias'],
    ['folder', 'imap'],
  ])
    expect(kinds((await open(state)).sources)).toEqual([kind]);
  expect(await open('none')).toMatchObject({
    access: 'not_connected',
    aliases: 'catchall_off',
    mail_accounts: [],
    sources: [],
  });
  expect((await open('empty')).access).toBe('ok');
  expect((await open('reconnect_needed')).access).toBe('reconnect_needed');
  expect((await request('GET', '/sources/gmail/labels')).status).toBe(409);
  expect((await open('catchall_off')).aliases).toBe('catchall_off');
  expect((await request('POST', '/sources/alias', { name: 'Poetry' })).status).toBe(409);
  expect((await open('accounts_off')).folders).toBe('mail_accounts_disabled');
  expect((await open('')).sources).toHaveLength(listing.sources.length);
});
