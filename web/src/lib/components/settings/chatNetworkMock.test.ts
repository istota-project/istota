import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';
import { rulesOn, siteOf } from '$lib/admin/sites';
import { whyBlocked } from '$lib/admin/traffic';

function mockServer() {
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
  return function request(method: string, path: string, body?: unknown) {
    return new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : []) as IncomingMessage;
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
  };
}

it("shows a request filed on the user's card to the admin, and the answer to the user", async () => {
  const request = mockServer();
  const mine = async () => (await request('GET', '/settings/chat-network')).body;
  const asked = { host: 'API.Maps.example:443', reason: 'Plan a walk' };
  const file = () => request('POST', '/settings/chat-network/requests', asked);

  expect((await file()).body.status).toBe('requested');
  expect((await file()).body.status).toBe('already_requested');
  const [first] = (await mine()).pending;
  expect(first).toMatchObject({ host: 'api.maps.example', reason: 'Plan a walk' });
  const { pending } = (await request('GET', '/admin/network')).body;
  expect(pending.find((row: any) => row.id === first.id)).toMatchObject({
    user: { user_id: 'carol' },
    created_via: 'web',
  });

  await request('POST', `/admin/network/requests/${first.id}/approve`, { note: '' });
  expect((await mine()).approved).toContainEqual({
    host: 'api.maps.example',
    approved_at: expect.any(String),
    blocked: false,
  });
  const late = await request('POST', `/settings/chat-network/requests/${first.id}/withdraw`);
  expect(late).toMatchObject({ status: 409, body: { error: 'already_decided' } });
  expect(await file()).toMatchObject({ status: 409, body: { error: 'already_allowed' } });

  await request('POST', '/settings/chat-network/remove', { host: 'api.maps.example' });
  const { sites } = (await request('GET', '/admin/network')).body;
  expect(sites.some((row: any) => row.host === 'api.maps.example')).toBe(false);
});

it("answers for an admin's rules as the server does", async () => {
  const request = mockServer();
  const admin = async () => (await request('GET', '/admin/network')).body;
  const rule = (host: string, kind: string, user_id = '', note = '') =>
    request('POST', '/admin/network/sites', { host, rule: kind, user_id, note });
  const mine = async () => (await request('GET', '/settings/chat-network')).body;
  const listed = async (host: string) =>
    (await admin()).sites.filter((row: any) => row.host === host);

  expect((await rule('Maps.example.', 'allow', 'carol')).status).toBe(200);
  expect(await listed('maps.example')).toMatchObject([
    { rule: 'allow', user: { user_id: 'carol' }, set_by: { user_id: 'carol' }, blocked_by: null },
  ]);
  expect((await rule('maps.example', 'allow', 'carol')).body.error).toBe('already_allowed');
  expect((await admin()).decided).toContainEqual(
    expect.objectContaining({ host: 'maps.example', created_via: 'admin', status: 'approved' }),
  );

  // A block denies what it covers and takes the effect of an allow.
  await request('POST', '/settings/chat-network/requests', { host: 'a.maps.example', reason: '' });
  expect((await rule('maps.example', 'block', '', 'No maps')).status).toBe(200);
  expect((await mine()).denied).toContainEqual(
    expect.objectContaining({ host: 'a.maps.example', note: 'No maps' }),
  );
  expect((await mine()).approved).toContainEqual(
    expect.objectContaining({ host: 'maps.example', blocked: true }),
  );
  expect(await listed('maps.example')).toContainEqual(
    expect.objectContaining({ rule: 'allow', blocked_by: 'maps.example' }),
  );
  expect(await rule('b.maps.example', 'allow')).toMatchObject({
    status: 409,
    body: { detail: 'Blocked by maps.example. Remove that block first.', field: null },
  });
  expect((await rule('b.maps.example', 'block', 'dave')).body.error).toBe('already_blocked');
  expect(await rule('192.0.2.9', 'allow')).toMatchObject({ status: 400, body: { field: 'host' } });
  expect((await rule('192.0.2.9', 'block')).status).toBe(200);

  for (const [host, kind, user_id] of [
    ['maps.example', 'block', ''],
    ['maps.example', 'allow', 'carol'],
  ]) {
    const remove = () =>
      request('POST', '/admin/network/sites/remove', { host, rule: kind, user_id });
    expect((await remove()).status).toBe(200);
    expect((await remove()).status).toBe(404);
  }
  expect(await listed('maps.example')).toEqual([]);
});

it('has traffic for each badge of a site, with the reasons adding up', async () => {
  const request = mockServer();
  const { sites } = (await request('GET', '/admin/network')).body;
  const { rows } = (await request('GET', '/admin/traffic')).body;
  const badges = (destination: string) => {
    const row = rows.find((other: any) => other.destination === destination);
    return rulesOn(siteOf(row.destination, row.paths), sites).map(({ rule, users }) =>
      [rule, ...users.map((user) => user.user_id)].join(' '),
    );
  };
  expect(badges('images.gallery.example')).toEqual(['allow']);
  expect(badges('api.recipes.example')).toEqual(['allow carol']);
  expect(badges('pixel.adverts.example')).toEqual(['block']);
  expect(badges('192.0.2.7:8080')).toEqual(['block']);
  expect(badges('reader.example.com')).toEqual(['allow', 'block erin']);
  expect(badges('play.arcade.example')).toEqual(['block dave erin']);

  const reasons = new Set<string>();
  for (const row of rows) {
    const why = whyBlocked(row);
    why.forEach(({ label }) => reasons.add(label));
    expect(why.reduce((total, { count }) => total + count, 0)).toBe(row.refusals);
  }
  expect([...reasons].sort()).toEqual(['By an administrator', 'Not on the allowed list', 'Other']);
});
