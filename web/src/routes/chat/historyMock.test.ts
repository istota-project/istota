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

it('sends the stream cursors with the first page of a room only', async () => {
  const request = mockServer();
  const { rooms } = (await request('GET', '/chat/rooms')).body;
  const seed = (await request('GET', '/chat/events?since_id=0&limit=1')).body;
  for (const room of rooms) {
    const first = (await request('GET', `/chat/rooms/${room.id}/messages`)).body;
    expect(first.event_cursor).toBe(seed.cursor);
    expect(first.deletion_cursor).toBe(seed.deletion_cursor);
  }
  const older = await request(
    'GET',
    `/chat/rooms/${rooms[0].id}/messages?before_ts=2099-01-01T00:00:00Z&before_id=999999`,
  );
  expect(older.body).not.toHaveProperty('event_cursor');
});

it('lists an archived web room and an archived Talk room, and archives both ways', async () => {
  const request = mockServer();
  const list = async () => (await request('GET', '/chat/rooms')).body.rooms as any[];
  const archived = (await list()).filter((r) => r.archived);
  expect(archived.map((r) => r.origin ?? 'web').sort()).toEqual(['talk', 'web']);
  for (const room of archived) {
    expect(Date.parse(room.archived_at)).not.toBeNaN();
    expect(room.unread_count).toBe(0);
  }

  const { id } = archived[0];
  const back = (await request('PATCH', `/chat/rooms/${id}`, { archived: false })).body;
  expect(back).toMatchObject({ archived: false, archived_at: null });
  const again = (await request('PATCH', `/chat/rooms/${id}`, { archived: true })).body;
  expect(again.archived).toBe(true);
  expect((await list()).find((r) => r.id === id).archived_at).toBe(again.archived_at);
  expect(Date.parse(again.archived_at)).not.toBeNaN();
});
