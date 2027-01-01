import { expect, it } from 'vitest';
import { Readable } from 'node:stream';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';

let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
(mockApi().configureServer as (server: ViteDevServer) => void)({
  middlewares: { use: (handler: typeof middleware) => (middleware = handler) },
} as unknown as ViteDevServer);

function request(method: string, path: string, body?: unknown) {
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
}

it('serves each state of an account that answers to somebody else', async () => {
  const bookings = (await request('GET', '/admin/users/bookings')).body;
  expect(bookings.profile.answers_to).toBe('user:carol');
  const offered = bookings.options.answers_to;
  expect(offered.users.map((u: any) => u.user_id)).toEqual(['carol', 'severine', 'alice', 'bob']);
  const team = offered.groups.find((g: any) => g.group_id === 'team');
  expect(team.rooms.map((r: any) => r.token)).toEqual(['web-team-planning']);
  const helpdesk = (await request('GET', '/admin/users/helpdesk')).body.profile;
  expect(team.rooms.some((r: any) => r.token === helpdesk.answers_to_room)).toBe(false);
  const lost = (await request('GET', '/admin/users/lostfound')).body.profile;
  expect(offered.groups.some((g: any) => `group:${g.group_id}` === lost.answers_to)).toBe(false);

  const refused = await request('PATCH', '/admin/users/helpdesk', {
    answers_to: 'group:reading-circle',
    answers_to_room: 'web-team-planning',
  });
  expect([refused.status, refused.body.fields]).toEqual([400, ['answers_to_room']]);
  // As the server: what is stored passes, gone or not.
  const unrelated = { ...helpdesk, timezone: 'UTC' };
  expect((await request('PATCH', '/admin/users/helpdesk', unrelated)).status).toBe(200);
});

it('counts no quiet row, and refuses the question somebody else has answered', async () => {
  const list = (await request('GET', '/notifications')).body;
  const kept = list.notifications.filter((n: any) => n.from_account);
  const quiet = kept.filter((n: any) => n.quiet);
  expect(quiet).toHaveLength(1);
  expect(list.total_open).toBe(list.notifications.length - 1);
  expect((await request('GET', '/notifications/count')).body.open).toBe(list.total_open);
  await request('POST', '/notifications/seen', { seen: kept });

  const late = await request('POST', '/chat/tasks/40202/confirm');
  expect([late.status, late.body.outcome]).toEqual([409, 'approved']);
  expect((await request('POST', '/chat/drafts/301/approve')).body).toEqual({ ok: true });
  expect((await request('POST', '/chat/drafts/301/approve')).status).toBe(404);
  const left = (await request('GET', '/notifications')).body.notifications;
  expect(left.filter((n: any) => n.from_account)).toHaveLength(kept.length - 2);
});

it('names the account of a note in a private room and in a group room', async () => {
  for (const [id, name] of [
    [1, 'Bookings'],
    [7, 'Front desk'],
  ]) {
    const { messages } = (await request('GET', `/chat/rooms/${id}/messages`)).body;
    expect(messages.at(-1).about_room).toEqual({ token: null, name });
  }
  expect((await request('GET', '/groups/team')).body.accounts).toHaveLength(2);
});
