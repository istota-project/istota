import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../../vite-mock-api';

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
  });
  const late = await request('POST', `/settings/chat-network/requests/${first.id}/withdraw`);
  expect(late).toMatchObject({ status: 409, body: { error: 'already_decided' } });
  expect(await file()).toMatchObject({ status: 409, body: { error: 'already_allowed' } });

  await request('POST', '/settings/chat-network/remove', { host: 'api.maps.example' });
  const { approved } = (await request('GET', '/admin/network')).body;
  expect(approved.some((row: any) => row.host === 'api.maps.example')).toBe(false);
});
