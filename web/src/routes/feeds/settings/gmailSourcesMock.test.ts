import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';

it('serves the Gmail labels of the feeds settings page on the mock dev server', async () => {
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
  expect(listing.sources.map((s: any) => s.group_by)).toEqual(['sender', 'sender', 'label']);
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
  expect((await request('POST', '/refresh', {})).body.sources_queued).toBe(4);
  expect((await request('DELETE', `/sources/${added.body.source.id}`)).status).toBe(200);

  await request('GET', '/sources/mock-state?access=reconnect_needed&labels=none');
  expect((await request('GET', '/sources')).body).toMatchObject({
    access: 'reconnect_needed',
    sources: [],
  });
  expect((await request('GET', '/sources/gmail/labels')).status).toBe(409);
  await request('GET', '/sources/mock-state');
  expect((await request('GET', '/sources')).body.sources).toHaveLength(3);
});
