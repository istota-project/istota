/**
 * Web chat cross-room views (All / Unread / Starred) + per-message starring —
 * store behaviour.
 *
 * Covers: selectView clears the active room and loads via the aggregate
 * endpoint, selectRoom resets view to room mode, toggleStar's optimistic
 * flip / revert-on-failure / removal in the Starred view, view-aware
 * loadOlder paging, no per-room history refetch while a view is active, and
 * markAllRead zeroing every room badge.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatRoom, ChatHistory } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

// In-memory stand-in for localStorage so the selection round-trip (save on
// select, read back on the next init) is exercised for real.
const persisted = vi.hoisted(() => ({ map: new Map<string, unknown>() }));
vi.mock('@minot/ui/ui/persisted', () => ({
  loadSetting: vi.fn((key: string, fallback: unknown) =>
    persisted.map.has(key) ? persisted.map.get(key) : fallback,
  ),
  saveSetting: vi.fn((key: string, value: unknown) => {
    persisted.map.set(key, value);
  }),
}));

function room(id: number, unread = 0, name = `Room ${id}`): ChatRoom {
  return {
    id,
    token: `t${id}`,
    name,
    archived: false,
    created_at: '',
    updated_at: '',
    origin: 'web',
    unread_count: unread,
  };
}

function aggMsg(
  msgId: number,
  text: string,
  opts: Partial<ChatHistory['messages'][number]> = {},
): ChatHistory['messages'][number] {
  return {
    role: 'assistant',
    text,
    msg_id: msgId,
    starred: false,
    task_id: msgId,
    status: 'completed',
    room_token: 't1',
    room_name: 'Room 1',
    created_at: '2026-07-10T12:00:00Z',
    segments: [{ kind: 'text', text }],
    ...opts,
  };
}

const emptyHistory = { messages: [], active_task: null, active_tasks: [] };

async function freshSession() {
  vi.resetModules();
  const mod = await import('./chat');
  return mod.getChatSession();
}

// `vi.resetModules()` gives the chat module a fresh copy of every module it
// imports, notices included — so a statically imported `currentNotice` here
// would be a different singleton from the one chat writes to.
async function freshNotices() {
  return await import('@minot/ui/stores/notices');
}

describe('chat store — cross-room views + starring', () => {
  beforeEach(() => {
    persisted.map.clear();
    Object.values(api).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v) (v as any).mockReset();
    });
    api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 1500 });
    api.getChatRooms.mockResolvedValue({ rooms: [room(1, 2), room(2, 3)] });
    api.getRoomMessages.mockResolvedValue(emptyHistory);
    api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
    api.setChatMessageStarred.mockResolvedValue({ ok: true, starred: true });
    api.markAllRoomsRead.mockResolvedValue({ ok: true, updated: 2 });
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('selectView clears the active room and loads the aggregate page', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'hello from room 1')],
      has_more: true,
      oldest_cursor: { ts: '2026-07-10 12:00:00', id: 10 },
    });
    const s = await freshSession();
    await s.init();
    expect(get(s.activeRoomId)).toBe(1);
    await s.selectView('all');
    expect(get(s.view)).toBe('all');
    expect(get(s.activeRoomId)).toBeNull();
    expect(api.getChatMessagesView).toHaveBeenCalledWith('all');
    const msgs = get(s.messages);
    expect(msgs).toHaveLength(1);
    expect(msgs[0].msgId).toBe(10);
    expect(msgs[0].roomToken).toBe('t1');
    expect(msgs[0].roomName).toBe('Room 1');
    expect(get(s.hasMore)).toBe(true);
  });

  it('init restores a persisted aggregate view instead of auto-selecting a room', async () => {
    persisted.map.set('chat.view', 'all');
    persisted.map.set('chat.activeRoomId', 2);
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'hello')],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    expect(get(s.view)).toBe('all');
    // Only one thing may be selected at a time — no room rides along.
    expect(get(s.activeRoomId)).toBeNull();
    expect(api.getChatMessagesView).toHaveBeenCalledWith('all');
    expect(api.getRoomMessages).not.toHaveBeenCalled();
    expect(get(s.loaded)).toBe(true);
  });

  it('re-entering /chat while a view is open does not also select a room', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('all');
    // Navigate away and back: the session is a module singleton, so `view`
    // survives while the route remounts and re-inits.
    s.teardown();
    await s.init();
    expect(get(s.view)).toBe('all');
    expect(get(s.activeRoomId)).toBeNull();
  });

  it('init restores the last selected room when no view was open', async () => {
    const s = await freshSession();
    await s.init();
    await s.selectRoom(2);
    s.teardown();
    await s.init();
    expect(get(s.view)).toBe('room');
    expect(get(s.activeRoomId)).toBe(2);
  });

  it('an unknown persisted view falls back to room mode', async () => {
    persisted.map.set('chat.view', 'bogus');
    const s = await freshSession();
    await s.init();
    expect(get(s.view)).toBe('room');
    expect(get(s.activeRoomId)).toBe(1);
  });

  it('selectRoom resets view to room mode', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('starred');
    expect(get(s.view)).toBe('starred');
    await s.selectRoom(2);
    expect(get(s.view)).toBe('room');
    expect(get(s.activeRoomId)).toBe(2);
  });

  it.each(['star', 'unstar', 'delete', 'refresh'] as const)(
    '%s refreshes the full starred count beyond the loaded messages',
    async (action) => {
      api.getChatRooms.mockResolvedValue({ rooms: [{ ...room(1), starred_count: 120 }] });
      api.getChatMessagesView.mockResolvedValue({
        messages: [aggMsg(10, 'one loaded row', { starred: action !== 'star' })],
        has_more: true,
        oldest_cursor: null,
      });
      const s = await freshSession();
      await s.init();
      await s.selectView('all');
      const cid = get(s.messages)[0].cid;
      const count = action === 'star' ? 121 : 119;
      api.getChatRooms.mockResolvedValue({ rooms: [{ ...room(1), starred_count: count }] });
      if (action === 'refresh') await s.refreshRooms();
      else if (action === 'delete') await s.deleteMessage(cid);
      else await s.toggleStar(cid);
      expect(get(s.rooms)[0].starred_count).toBe(count);
      s.teardown();
    },
  );

  it('toggleStar flips optimistically and calls the API', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'starrable')],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('all');
    const cid = get(s.messages)[0].cid;
    let resolveApi: (v: unknown) => void;
    api.setChatMessageStarred.mockReturnValue(
      new Promise((r) => {
        resolveApi = r;
      }),
    );
    const p = s.toggleStar(cid);
    // Optimistic: flipped before the API resolves.
    expect(get(s.messages)[0].starred).toBe(true);
    resolveApi!({ ok: true, starred: true });
    await p;
    expect(api.setChatMessageStarred).toHaveBeenCalledWith(10, true);
    expect(get(s.messages)[0].starred).toBe(true);
  });

  it('toggleStar reverts on API failure', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'starrable')],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('all');
    const cid = get(s.messages)[0].cid;
    api.setChatMessageStarred.mockRejectedValue(new Error('boom'));
    const notices = await freshNotices();
    notices.clearNotices();
    await s.toggleStar(cid);
    expect(get(s.messages)[0].starred).toBe(false);
    // The revert is silent on its own — the star just springs back — so the
    // failure has to reach the notice drawer.
    expect(get(notices.currentNotice)?.message).toBe("Couldn't update star.");
    expect(get(notices.currentNotice)?.severity).toBe('error');
  });

  // The one place in application code where the severity choice carries
  // meaning: a room that is busy is an expected refusal to be read and
  // forgotten, not a failure to be acknowledged, so it auto-dismisses.
  it('reports a busy room as a warning rather than an error', async () => {
    api.getChatRooms.mockResolvedValue({ rooms: [room(1)] });
    const s = await freshSession();
    const notices = await freshNotices();
    await s.init();
    notices.clearNotices();

    const { ChatRoomBusyError } = await import('$lib/api');
    api.deleteChatRoom.mockRejectedValue(new ChatRoomBusyError());
    await s.deleteRoom(1);

    expect(get(notices.currentNotice)?.severity).toBe('warning');
    expect(get(notices.currentNotice)?.message).toContain('task in progress');
  });

  it('reports any other delete failure as an error', async () => {
    api.getChatRooms.mockResolvedValue({ rooms: [room(1)] });
    const s = await freshSession();
    const notices = await freshNotices();
    await s.init();
    notices.clearNotices();

    api.deleteChatRoom.mockRejectedValue(new Error('boom'));
    await s.deleteRoom(1);

    expect(get(notices.currentNotice)?.severity).toBe('error');
    expect(get(notices.currentNotice)?.message).toBe("Couldn't delete room.");
  });

  it('names a leave that failed as a leave (#1365)', async () => {
    api.getChatRooms.mockResolvedValue({ rooms: [{ ...room(1), removal: 'leave' }] });
    const s = await freshSession();
    const notices = await freshNotices();
    await s.init();
    notices.clearNotices();

    api.deleteChatRoom.mockRejectedValue(new Error('boom'));
    await s.deleteRoom(1);

    expect(get(notices.currentNotice)?.message).toBe("Couldn't leave room.");
  });

  it('toggleStar is a no-op for a message without msgId', async () => {
    api.getRoomMessages.mockResolvedValue({
      ...emptyHistory,
      messages: [
        {
          role: 'assistant',
          text: 'aux only',
          task_id: 9,
          status: 'failed',
          created_at: '2026-07-10T12:00:00Z',
        },
      ],
    });
    const s = await freshSession();
    await s.init();
    const cid = get(s.messages)[0].cid;
    await s.toggleStar(cid);
    expect(api.setChatMessageStarred).not.toHaveBeenCalled();
  });

  it('unstar in the Starred view removes the message after the call resolves', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'starred msg', { starred: true })],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('starred');
    const cid = get(s.messages)[0].cid;
    api.setChatMessageStarred.mockResolvedValue({ ok: true, starred: false });
    await s.toggleStar(cid);
    expect(api.setChatMessageStarred).toHaveBeenCalledWith(10, false);
    expect(get(s.messages)).toHaveLength(0);
  });

  it('unstar failure in the Starred view keeps the message (reverted in place)', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'starred msg', { starred: true })],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('starred');
    const cid = get(s.messages)[0].cid;
    api.setChatMessageStarred.mockRejectedValue(new Error('boom'));
    await s.toggleStar(cid);
    expect(get(s.messages)).toHaveLength(1);
    expect(get(s.messages)[0].starred).toBe(true);
  });

  it('loadOlder pages the aggregate endpoint with the view cursor', async () => {
    api.getChatMessagesView.mockResolvedValueOnce({
      messages: [aggMsg(10, 'newest')],
      has_more: true,
      oldest_cursor: { ts: '2026-07-10 12:00:00', id: 10 },
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('unread');
    api.getChatMessagesView.mockResolvedValueOnce({
      messages: [aggMsg(9, 'older')],
      has_more: false,
      oldest_cursor: { ts: '2026-07-10 11:00:00', id: 9 },
    });
    await s.loadOlder();
    expect(api.getChatMessagesView).toHaveBeenLastCalledWith('unread', {
      before: { ts: '2026-07-10 12:00:00', id: 10 },
    });
    expect(get(s.messages).map((m) => m.msgId)).toEqual([9, 10]);
    expect(get(s.hasMore)).toBe(false);
    // The room paging path was never touched.
    expect(api.getRoomMessages).toHaveBeenCalledTimes(1); // init only
  });

  // The idle notif poller is gone (the room stream carries content now); what
  // must still hold is that an aggregate view never refetches per-room history.
  it('never refetches room history while a view is active', async () => {
    vi.useFakeTimers();
    api.getChatMessagesView.mockResolvedValue({
      messages: [],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('all');
    api.getRoomMessages.mockClear();
    await vi.advanceTimersByTimeAsync(11_000);
    expect(api.getRoomMessages).not.toHaveBeenCalled();
    s.teardown();
  });

  it('markAllRead calls the API and zeroes every room badge', async () => {
    const s = await freshSession();
    await s.init();
    expect(get(s.rooms).find((r) => r.id === 2)?.unread_count).toBe(3);
    await s.markAllRead();
    expect(api.markAllRoomsRead).toHaveBeenCalled();
    expect(get(s.rooms).every((r) => (r.unread_count ?? 0) === 0)).toBe(true);
  });

  it('markAllRead reloads the Unread view when it is active', async () => {
    api.getChatMessagesView.mockResolvedValue({
      messages: [aggMsg(10, 'unread thing')],
      has_more: false,
      oldest_cursor: null,
    });
    const s = await freshSession();
    await s.init();
    await s.selectView('unread');
    expect(get(s.messages)).toHaveLength(1);
    api.getChatMessagesView.mockResolvedValue({
      messages: [],
      has_more: false,
      oldest_cursor: null,
    });
    await s.markAllRead();
    expect(get(s.messages)).toHaveLength(0);
  });
});
