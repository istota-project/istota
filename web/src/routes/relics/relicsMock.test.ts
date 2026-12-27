/** The dev server's relics: every state the page has is there, in the shapes the server answers. */
import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';
import type { Relic } from '$lib/api';

function mockServer() {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: { use: (handler: typeof middleware) => (middleware = handler) },
  } as unknown as ViteDevServer);
  return (method: string, path: string) =>
    new Promise<{ status: number; body: any }>((resolve) => {
      const req = Readable.from([]) as IncomingMessage;
      req.method = method;
      req.url = `/istota/api${path}`;
      const res = {
        statusCode: 200,
        setHeader() {},
        end(raw: string) {
          resolve({ status: res.statusCode, body: JSON.parse(raw) });
        },
      } as unknown as ServerResponse;
      middleware(req, res, () => resolve({ status: 0, body: null }));
    });
}

it('has a share in every state, and shares and stops as the server does', async () => {
  const request = mockServer();
  const list = async () => (await request('GET', '/relics')).body.relics as Relic[];
  const relics = await list();
  const shares = relics.map((relic) => relic.share).filter((share) => share !== null);
  for (const state of ['follows', 'older', 'missing'] as const)
    expect(shares.some((share) => share[state])).toBe(true);
  expect(shares.some((share) => share.expires_at === null)).toBe(true);
  const path = `/relics/${relics.find((relic) => !relic.share && !relic.missing)!.id}/share`;
  expect((await request('GET', path)).body.share).toBeNull();
  const made = (await request('POST', path)).body;
  expect(Object.keys(made).sort()).toEqual(['digest', 'share', 'this_computer_only']);
  expect(made.share.address).toMatch(/\/r\//);
  expect(JSON.stringify(await list())).not.toContain('/r/');
  expect((await request('DELETE', path)).status).toBe(204);
  expect((await request('DELETE', path)).status).toBe(404);
});

it('has a relic in every state, and takes links and removals as the server does', async () => {
  const request = mockServer();
  const { relics, max_devices } = (await request('GET', '/relics')).body as {
    relics: Relic[];
    max_devices: number;
  };
  expect(relics.some((relic) => relic.missing)).toBe(true);
  expect(relics.some((relic) => relic.title.length > 100)).toBe(true);
  expect(new Set(relics.map((relic) => Math.min(relic.devices.length, 2)))).toEqual(
    new Set([0, 1, 2]),
  );
  const full = relics.find((relic) => relic.devices.length === max_devices)!;
  const link = (relic: Relic) => request('POST', `/relics/${relic.id}/device-link`);
  expect((await link(full)).body.error).toBe('too_many_devices');

  const others = relics.filter((relic) => relic !== full);
  const made = (await link(others[0])).body;
  expect(Object.keys(made).sort()).toEqual([
    'address',
    'devices',
    'expires_in',
    'this_computer_only',
  ]);
  // The same relic again replaces its link, so only the sixth relic is refused.
  for (const relic of others.slice(0, 5)) expect((await link(relic)).status).toBe(200);
  expect((await link(others[5])).body.error).toBe('too_many_links');

  const [device] = full.devices;
  const path = `/relics/${full.id}/devices/${device.id}`;
  expect((await request('DELETE', path)).status).toBe(204);
  expect((await request('DELETE', path)).status).toBe(404);
  expect((await request('DELETE', `/relics/${full.id}`)).status).toBe(204);
  const left = (await request('GET', '/relics')).body.relics as Relic[];
  expect(left.some((relic) => relic.id === full.id)).toBe(false);
});
