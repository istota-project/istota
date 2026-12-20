import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';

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

it("puts release-watch's card on a seeded reply and takes it down once decided", async () => {
  const request = mockServer();
  const listed = await request('GET', '/chat/network-requests');
  expect(listed.body.network_requests).toHaveLength(1);
  const card = listed.body.network_requests[0];
  expect(card).toMatchObject({
    name: 'release-watch',
    job_id: 34,
    room_token: 'web-carol-general',
    subject: 'cron:release-watch',
  });

  const { rooms } = (await request('GET', '/chat/rooms')).body;
  const general = rooms.find((r: any) => r.token === 'web-carol-general');
  const history = (await request('GET', `/chat/rooms/${general.id}/messages`)).body;
  expect(
    history.messages.some((m: any) => m.role === 'assistant' && m.task_id === card.task_id),
  ).toBe(true);

  const events = (await request('GET', '/chat/events?since_id=0')).body;
  expect(events.network_requests).toHaveLength(1);

  const entries = card.network.refused
    .filter((row: any) => row.origin === 'declared' && row.entry !== 'mail')
    .map((row: any) => row.entry);
  const decided = await request('POST', '/settings/network/declared', {
    subject: card.subject,
    decision: 'approve',
    entries,
    digest: card.network.job.digest,
  });
  expect(decided.status).toBe(200);
  expect((await request('GET', '/chat/network-requests')).body.network_requests).toEqual([]);
});
