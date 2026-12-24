/**
 * The first page and the saved copy are the same length, so a room's two paints
 * are the same rows. The server reads two stored rows per turn asked for.
 */
import { afterEach, expect, it, vi } from 'vitest';
import { getRoomMessages } from '$lib/api';
import { CACHE_MESSAGES_PER_ROOM } from './db';

const fetchMock = vi.fn(async (_url: string) => ({
  ok: true,
  status: 200,
  headers: new Headers(),
  json: async () => ({ messages: [] }),
}));

const asked = () =>
  Number(new URL(fetchMock.mock.lastCall![0], 'http://x').searchParams.get('limit'));

afterEach(() => vi.unstubAllGlobals());

it('asks for a first page as long as the saved copy, and older pages of 50', async () => {
  vi.stubGlobal('fetch', fetchMock);
  await getRoomMessages(1);
  expect(asked() * 2).toBe(CACHE_MESSAGES_PER_ROOM);
  await getRoomMessages(1, { before: { ts: '2026-08-30 10:00:00', id: 5 } });
  expect(asked()).toBe(50);
});
