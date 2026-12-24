/**
 * What `init` waits for (ISSUE-1446): the config, the room list and the room's
 * messages are asked for together, and the room is shown as soon as it can be.
 * With that comes everything that can turn out wrong about it afterwards: the
 * room is gone, the user has picked another, the account is a different one.
 *
 * The mocking follows `chat.offline.test.ts`.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatHistory, ChatRoom } from '$lib/api';
import type { ChatSession } from './chat';
import { SEND_QUEUE_STORAGE_KEY } from './sendQueue';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const db = vi.hoisted(() => ({
  readTranscript: vi.fn(),
  writeTranscript: vi.fn(),
  appendTranscriptRows: vi.fn(),
  deleteTranscript: vi.fn(),
  keepTranscripts: vi.fn(),
  removeCachedMessages: vi.fn(),
  readRooms: vi.fn(),
  writeRooms: vi.fn(),
  readConfig: vi.fn(),
  writeConfig: vi.fn(),
  pruneOffline: vi.fn(),
}));
vi.mock('$lib/offline/db', () => db);

const conn = vi.hoisted(() => {
  let value = true;
  const subscribers = new Set<(v: boolean) => void>();
  return {
    online: {
      subscribe(fn: (v: boolean) => void) {
        subscribers.add(fn);
        fn(value);
        return () => void subscribers.delete(fn);
      },
    },
    setOnline(next: boolean) {
      value = next;
      for (const fn of subscribers) fn(value);
    },
    noteTransport: vi.fn(),
    probe: vi.fn(),
    startConnectivity: vi.fn(() => () => {}),
  };
});
vi.mock('$lib/stores/connectivity', () => conn);

const persisted = vi.hoisted(() => {
  const store = new Map<string, string>();
  return {
    store,
    loadSetting: vi.fn((key: string, fallback: unknown) =>
      store.has(key) ? JSON.parse(store.get(key) as string) : fallback,
    ),
    saveSetting: vi.fn((key: string, value: unknown) => {
      store.set(key, JSON.stringify(value));
    }),
  };
});
vi.mock('@minot/ui/ui/persisted', () => persisted);

const notices = vi.hoisted(() => ({
  notify: vi.fn(),
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => notices);

const room = (id: number, over: Partial<ChatRoom> = {}): ChatRoom => ({
  id,
  token: `t${id}`,
  name: `Room ${id}`,
  archived: false,
  created_at: '',
  updated_at: '',
  origin: 'web',
  unread_count: 0,
  ...over,
});

type Row = ChatHistory['messages'][number];
const row = (msgId: number, text: string, over: Partial<Row> = {}): Row =>
  ({
    role: 'assistant',
    text,
    created_at: '2026-08-30T10:00:00Z',
    msg_id: msgId,
    starred: false,
    ...over,
  }) as Row;

const page = (id: number, over: Partial<ChatHistory> = {}): ChatHistory => ({
  messages: [row(id * 100, `room ${id}`)],
  active_task: null,
  active_tasks: [],
  event_cursor: 1000 + id,
  deletion_cursor: 7,
  ...over,
});

const saved = (id: number) => ({
  roomId: id,
  roomToken: `t${id}`,
  messages: [row(id * 10, `saved ${id}`)],
  oldestCursor: null,
  savedAt: Date.now(),
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const after = <T>(ms: number, value: T) =>
  new Promise<T>((resolve) => setTimeout(() => resolve(value), ms));
const flush = () => vi.advanceTimersByTimeAsync(0);
const texts = (s: ChatSession) => get(s.messages).map((m) => m.text);
const asked = () => api.getRoomMessages.mock.calls.map((c: unknown[]) => c[0]);
const readRoomIds = () => api.markRoomRead.mock.calls.map((c: unknown[]) => c[0]);
const save = (key: string, value: unknown) => persisted.store.set(key, JSON.stringify(value));

let sessions: ChatSession[] = [];
async function openSession(): Promise<ChatSession> {
  vi.resetModules();
  const s = (await import('./chat')).getChatSession();
  sessions.push(s);
  return s;
}

beforeEach(() => {
  vi.useFakeTimers();
  for (const bag of [api, db]) {
    Object.values(bag).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v) (v as any).mockReset();
    });
  }
  Object.values(notices).forEach((v) => v.mockReset());
  conn.setOnline(true);
  persisted.store.clear();
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 1500, user_id: 'alice' });
  api.getChatRooms.mockResolvedValue({ rooms: [room(1), room(2), room(3)] });
  api.getRoomMessages.mockImplementation(async (id: number) => page(id));
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.getChatMessagesView.mockResolvedValue(page(9));
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.getTaskEvents.mockResolvedValue({ events: [] });
  api.chatRoomStreamUrl.mockReturnValue('/stream');
  api.chatStreamUrl.mockReturnValue('/task-stream');
  db.readTranscript.mockResolvedValue(null);
  db.readRooms.mockResolvedValue([room(1), room(2), room(3)]);
  db.readConfig.mockResolvedValue(null);
  (globalThis as any).EventSource = class {
    readyState = 0;
    addEventListener() {}
    close() {}
  };
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
});

afterEach(() => {
  sessions.forEach((s) => s.teardown());
  sessions = [];
  (globalThis as any).EventSource = undefined;
  vi.useRealTimers();
});

describe('one round trip', () => {
  /** Every request takes 100 ms. */
  function slowServer() {
    api.getChatConfig.mockImplementation(() =>
      after(100, { client_poll_interval_ms: 1500, user_id: 'alice' }),
    );
    api.getChatRooms.mockImplementation(() => after(100, { rooms: [room(1), room(2)] }));
    api.getRoomMessages.mockImplementation((id: number) => after(100, page(id)));
    api.getRoomEvents.mockImplementation(() => after(100, { events: [], cursor: 5, gap: false }));
  }

  it.each([
    ['the saved room', {}, 2],
    ['the room in the URL', { room: 't1' }, 1],
  ])('asks for %s at once and shows it when it answers', async (_name, open, id) => {
    slowServer();
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice', ...open });
    await flush();
    expect(asked()).toEqual([id]);
    expect(get(s.loaded)).toBe(false);
    await vi.advanceTimersByTimeAsync(100);
    expect(texts(s)).toEqual([`room ${id}`]);
    expect(get(s.loaded)).toBe(true);
    await running;

    expect(asked()).toEqual([id]);
    expect(api.getRoomEvents).not.toHaveBeenCalled();
    // The stream starts where the page said.
    expect(api.chatRoomStreamUrl).toHaveBeenCalledWith(1000 + id, 7);
    expect(readRoomIds()).toEqual([id]);
  });

  it('asks for the saved room at once with nothing cached', async () => {
    slowServer();
    db.readRooms.mockReturnValue(new Promise(() => {}));
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    expect(asked()).toEqual([2]);
    await vi.advanceTimersByTimeAsync(100);
    await running;
    expect(texts(s)).toEqual(['room 2']);
    expect(asked()).toEqual([2]);
  });

  it('waits for the room list only when the URL names a room it does not know', async () => {
    slowServer();
    db.readRooms.mockResolvedValue([room(1)]);
    api.getChatConfig.mockImplementation(() => after(500, { user_id: 'alice' }));
    save('chat.activeRoomId', 1);
    const s = await openSession();
    const running = s.init({ userId: 'alice', room: 't2' });
    await flush();
    expect(asked()).toEqual([]);
    await vi.advanceTimersByTimeAsync(100);
    expect(asked()).toEqual([2]);
    await vi.advanceTimersByTimeAsync(100);
    expect(texts(s)).toEqual(['room 2']);
    await vi.advanceTimersByTimeAsync(500);
    await running;
  });

  it('drops a streamed row the page already had, and takes the next', async () => {
    (globalThis as any).EventSource = undefined; // so the stream polls
    const streamed = (id: number, text: string) => ({ ...row(id, text), room_token: 't1' });
    api.getRoomMessages.mockResolvedValue(
      page(1, { messages: [row(100, 'one'), row(101, 'in between')], event_cursor: 100 }),
    );
    api.getRoomEvents.mockResolvedValue({
      events: [streamed(101, 'in between'), streamed(102, 'after')],
      cursor: 102,
      gap: false,
    });
    const s = await openSession();
    await s.init({ userId: 'alice' });
    await vi.advanceTimersByTimeAsync(5000);
    expect(api.getRoomEvents.mock.calls[0][0]).toBe(100);
    expect(texts(s)).toEqual(['one', 'in between', 'after']);
  });

  it('remembers the room the URL named, as opening it does', async () => {
    save('chat.activeRoomId', 1);
    save('chat.view', 'all');
    const s = await openSession();
    await s.init({ userId: 'alice', room: 't2' });
    expect(asked()).toEqual([2]);
    expect(api.getChatMessagesView).not.toHaveBeenCalled();
    expect(persisted.store.get('chat.activeRoomId')).toBe('2');
    expect(persisted.store.get('chat.view')).toBe('"room"');
  });

  it.each([
    ['in the URL', { view: 'unread' as const }, {}],
    ['saved', {}, { 'chat.view': 'unread' }],
  ])('loads an aggregate view %s once, after its cursor and preference', async (...args) => {
    const [, open, settings] = args;
    save('chat.activeRoomId', 2);
    for (const [k, v] of Object.entries(settings)) save(k, v);
    api.getChatConfig.mockResolvedValue({ user_id: 'alice', chat_read_on_view: true });
    const s = await openSession();
    await s.init({ userId: 'alice', ...open });
    expect(get(s.view)).toBe('unread');
    expect(get(s.activeRoomId)).toBeNull();
    expect(asked()).toEqual([]);
    expect(api.getRoomEvents).toHaveBeenCalledTimes(1);
    expect(api.getChatMessagesView).toHaveBeenCalledTimes(1);
    // Read on view asks for the longer page, so the config was in.
    expect(api.getChatMessagesView).toHaveBeenCalledWith('unread', { limit: 200 });
    expect(api.getRoomEvents.mock.invocationCallOrder[0]).toBeLessThan(
      api.getChatMessagesView.mock.invocationCallOrder[0],
    );
    expect(persisted.store.get('chat.view')).toBe('"unread"');
  });

  it('asks for the cursor itself for a user with no rooms', async () => {
    db.readRooms.mockResolvedValue(null);
    api.getChatRooms.mockResolvedValue({ rooms: [] });
    api.getRoomEvents.mockResolvedValue({ events: [], cursor: 5, gap: false, deletion_cursor: 2 });
    const s = await openSession();
    await s.init({ userId: 'alice' });
    expect(get(s.loaded)).toBe(true);
    expect(api.chatRoomStreamUrl).toHaveBeenCalledWith(5, 2);
  });

  describe('against a server that does not send the cursors', () => {
    const bare = (id: number): ChatHistory => {
      const { event_cursor: _e, deletion_cursor: _d, ...rest } = page(id);
      return rest;
    };

    it.each([
      ['reads the room again when something may have landed in between', 101, [1, 1]],
      ['keeps the page when nothing has', 100, [1]],
    ])('asks for the cursor and %s', async (_name, cursor, want) => {
      api.getRoomMessages.mockImplementation(async (id: number) => bare(id));
      api.getRoomEvents.mockResolvedValue({ events: [], cursor, gap: false, deletion_cursor: 2 });
      const s = await openSession();
      await s.init({ userId: 'alice' });
      expect(asked()).toEqual(want);
      expect(api.chatRoomStreamUrl).toHaveBeenCalledWith(cursor, 2);
    });
  });
});

describe('the saved copy at launch', () => {
  beforeEach(() => {
    db.readTranscript.mockImplementation(async (user: string, token: string) =>
      user === 'alice' ? saved(Number(token.slice(1))) : null,
    );
  });

  /** Nothing answers until the test says so. */
  function silentServer() {
    const config = deferred<Record<string, unknown>>();
    const list = deferred<{ rooms: ChatRoom[] }>();
    const pages: (ReturnType<typeof deferred<ChatHistory>> & { id: number })[] = [];
    api.getChatConfig.mockReturnValue(config.promise);
    api.getChatRooms.mockReturnValue(list.promise);
    api.getRoomMessages.mockImplementation((id: number) => {
      const load = { ...deferred<ChatHistory>(), id };
      pages.push(load);
      return load.promise;
    });
    return { config, list, pages };
  }

  it('is painted with no answer from the server, for the confirmed user', async () => {
    silentServer();
    save('chat.activeRoomId', 2);
    db.readConfig.mockResolvedValue({ user_id: 'alice', external_turn_display: 'full' });
    const s = await openSession();
    void s.init({ userId: 'alice' });
    await flush();
    expect(texts(s)).toEqual(['saved 2']);
    expect(get(s.rooms)).toHaveLength(3);
    expect(get(s.loaded)).toBe(true);
    expect(get(s.externalTurnDisplay)).toBe('full');
    // Nothing is known yet that would be worth storing or saying.
    expect(db.writeRooms).not.toHaveBeenCalled();
    expect(db.writeConfig).not.toHaveBeenCalled();
    expect(api.markRoomRead).not.toHaveBeenCalled();
  });

  it('is not painted before the config without a confirmed user', async () => {
    const { config, list } = silentServer();
    save('chat.activeRoomId', 2);
    save('chat.lastUserId', 'alice');
    const s = await openSession();
    void s.init({ userId: null });
    await flush();
    expect(texts(s)).toEqual([]);
    expect(db.readRooms).not.toHaveBeenCalled();
    expect(db.readTranscript).not.toHaveBeenCalled();
    config.resolve({ user_id: 'bob' });
    list.resolve({ rooms: [room(2)] });
    await flush();
    expect(texts(s)).toEqual([]);
    expect(db.readTranscript.mock.calls.map((c) => c[0])).toEqual(['bob']);
  });

  it('gives way to the account the config names', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    save(SEND_QUEUE_STORAGE_KEY, { 'alice:room:t2': [queued('hers')] });
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    expect(texts(s)).toEqual(['saved 2', 'hers']);

    api.getChatRooms.mockResolvedValue({ rooms: [room(7)] });
    config.resolve({ user_id: 'bob' });
    list.resolve({ rooms: [room(7)] });
    await flush();
    expect(get(s.rooms).map((r) => r.id)).toEqual([7]);
    pages[0].resolve(page(2));
    pages.at(-1)!.resolve(page(7));
    await flush();
    await running;
    expect(texts(s)).toEqual(['room 7']);
    expect(get(s.queuedCounts)).toEqual({});
    expect(api.sendChatMessage).not.toHaveBeenCalled();
    for (const write of [db.writeRooms, db.writeTranscript, db.writeConfig, db.keepTranscripts]) {
      for (const call of write.mock.calls) expect(call[0]).toBe('bob');
    }
    // Her message is still hers to send.
    expect(persisted.store.get(SEND_QUEUE_STORAGE_KEY)).toContain('hers');
  });

  it('keeps a queued message to one bubble through both paints', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    save(SEND_QUEUE_STORAGE_KEY, { 'alice:room:t2': [queued('later')] });
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    expect(texts(s)).toEqual(['saved 2', 'later']);
    pages[0].resolve(page(2));
    await flush();
    expect(texts(s)).toEqual(['room 2', 'later']);
    config.resolve({ user_id: 'alice' });
    list.resolve({ rooms: [room(1), room(2)] });
    await running;
    expect(texts(s)).toEqual(['room 2', 'later']);
    expect(get(s.queuedCounts)).toEqual({ t2: 1 });
  });

  it('sends nothing until the room list has the room', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    save(SEND_QUEUE_STORAGE_KEY, { 'alice:room:t2': [queued('later', { reason: 'offline' })] });
    api.sendChatMessage.mockReturnValue(new Promise(() => {}));
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    pages[0].resolve(page(2));
    config.resolve({ user_id: 'alice' });
    await flush();
    expect(api.sendChatMessage).not.toHaveBeenCalled();
    expect(api.markRoomRead).not.toHaveBeenCalled();
    list.resolve({ rooms: [room(1), room(2)] });
    await running;
    await flush();
    expect(api.sendChatMessage).toHaveBeenCalledTimes(1);
    expect(readRoomIds()).toEqual([2]);
  });

  it('resumes a running turn once', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    pages[0].resolve(page(2, { active_tasks: [{ id: 77, status: 'running' }] }));
    await flush();
    expect(get(s.activeTaskId)).toBe(77);
    config.resolve({ user_id: 'alice' });
    list.resolve({ rooms: [room(1), room(2)] });
    await running;
    expect(api.chatStreamUrl).toHaveBeenCalledTimes(1);
    expect(get(s.messages).filter((m) => m.taskId === 77)).toHaveLength(1);
  });

  it('keeps the open room’s badge clear when the list arrives', async () => {
    const { list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    const s = await openSession();
    void s.init({ userId: 'alice' });
    await flush();
    pages[0].resolve(page(2));
    list.resolve({ rooms: [room(1, { unread_count: 3 }), room(2, { unread_count: 4 })] });
    await flush();
    expect(get(s.rooms).map((r) => r.unread_count)).toEqual([3, 0]);
  });

  describe('of a room that is gone', () => {
    const gone = { rooms: [room(1), room(3)] };

    it.each([
      ['whose page answered', (p: ReturnType<typeof deferred<ChatHistory>>) => p.resolve(page(2))],
      [
        'whose page is a 404',
        (p: ReturnType<typeof deferred<ChatHistory>>) => p.reject(new Error('API error: 404')),
      ],
      ['whose page is still out', () => {}],
    ])('leaves nothing on screen (%s)', async (_name, answer) => {
      const { config, list, pages } = silentServer();
      save('chat.activeRoomId', 2);
      save(SEND_QUEUE_STORAGE_KEY, { 'alice:room:t2': [queued('kept')] });
      const s = await openSession();
      const running = s.init({ userId: 'alice' });
      await flush();
      expect(texts(s)).toEqual(['saved 2', 'kept']);
      answer(pages[0]);
      await flush();
      expect(get(s.loadRefused)).toBe(false);
      list.resolve(gone);
      config.resolve({ user_id: 'alice' });
      await flush();
      expect(get(s.activeRoomId)).toBe(1);
      expect(texts(s)).toEqual(['saved 1']);
      expect(asked()).toEqual([2, 1]);
      pages[0].resolve(page(2));
      pages[1].resolve(page(1));
      await running;
      expect(texts(s)).toEqual(['room 1']);
      expect(readRoomIds()).toEqual([1]);
      expect(notices.notifyError).not.toHaveBeenCalled();
      // The text waits in storage for the room to come back.
      expect(get(s.queuedCounts)).toEqual({});
      expect(persisted.store.get(SEND_QUEUE_STORAGE_KEY)).toContain('kept');
    });

    it('stops the turn it had resumed', async () => {
      const { config, list, pages } = silentServer();
      save('chat.activeRoomId', 2);
      const s = await openSession();
      const running = s.init({ userId: 'alice' });
      await flush();
      pages[0].resolve(page(2, { active_tasks: [{ id: 77, status: 'running' }] }));
      await flush();
      list.resolve(gone);
      config.resolve({ user_id: 'alice' });
      await flush();
      expect(get(s.activeTaskId)).toBeNull();
      expect(get(s.status)).toBe('idle');
      pages[1].resolve(page(1));
      await running;
    });

    it('is told by its token, since a row id is used again', async () => {
      const { config, list, pages } = silentServer();
      save('chat.activeRoomId', 2);
      const s = await openSession();
      const running = s.init({ userId: 'alice' });
      await flush();
      expect(texts(s)).toEqual(['saved 2']);
      db.readTranscript.mockResolvedValue(null);
      list.resolve({ rooms: [room(2, { token: 'new' })] });
      config.resolve({ user_id: 'alice' });
      await flush();
      expect(texts(s)).toEqual([]);
      pages.at(-1)!.resolve(page(2));
      await running;
      expect(texts(s)).toEqual(['room 2']);
    });

    it('falls back when it was named by the URL', async () => {
      const { config, list, pages } = silentServer();
      save('chat.activeRoomId', 3);
      const s = await openSession();
      const running = s.init({ userId: 'alice', room: 't2' });
      await flush();
      list.resolve(gone);
      config.resolve({ user_id: 'alice' });
      await flush();
      expect(asked()).toEqual([2, 3]);
      pages[1].resolve(page(3));
      await running;
      expect(texts(s)).toEqual(['room 3']);
      expect(persisted.store.get('chat.activeRoomId')).toBe('3');
    });
  });

  it('is asked for again when the first request fails, with no notice', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    pages[0].reject(new Error('API error: 500'));
    await flush();
    expect(get(s.loadRefused)).toBe(false);
    list.resolve({ rooms: [room(1), room(2)] });
    config.resolve({ user_id: 'alice' });
    await flush();
    expect(asked()).toEqual([2, 2]);
    pages[1].resolve(page(2));
    await running;
    expect(texts(s)).toEqual(['room 2']);
    expect(notices.notifyError).not.toHaveBeenCalled();
  });

  it('stays when the connection is lost', async () => {
    const { config, list, pages } = silentServer();
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    conn.setOnline(false);
    const lost = new Error('Failed to fetch');
    api.getRoomEvents.mockRejectedValue(lost);
    config.reject(lost);
    list.reject(lost);
    pages[0].reject(lost);
    await running;
    expect(texts(s)).toEqual(['saved 2']);
    expect(get(s.offlineTranscript)).toBe(true);
    expect(asked()).toEqual([2]);
    expect(notices.notifyError).not.toHaveBeenCalled();
  });

  it('does not pull back a user who has picked another room', async () => {
    const { config, list, pages } = silentServer();
    const s = await openSession();
    const running = s.init({ userId: 'alice', room: 't2' });
    await flush();
    const third = s.selectRoom(3);
    expect(asked()).toEqual([2, 3]);
    pages[1].resolve(page(3));
    await third;
    pages[0].resolve(page(2));
    list.resolve({ rooms: [room(1), room(2), room(3)] });
    config.resolve({ user_id: 'alice' });
    await running;
    expect(get(s.activeRoomId)).toBe(3);
    expect(texts(s)).toEqual(['room 3']);
    expect(asked()).toEqual([2, 3]);
    expect(readRoomIds()).toEqual([3]);
    expect(persisted.store.get('chat.activeRoomId')).toBe('3');
    // From the earlier of the two pages, so nothing is stepped over.
    expect(api.chatRoomStreamUrl).toHaveBeenCalledWith(1002, 7);
  });

  it('does not pull back a user who has opened a view', async () => {
    const { config, list, pages } = silentServer();
    const s = await openSession();
    const running = s.init({ userId: 'alice', room: 't2' });
    await flush();
    await s.selectView('all');
    pages[0].resolve(page(2));
    list.resolve({ rooms: [room(2)] });
    config.resolve({ user_id: 'alice' });
    await running;
    expect(get(s.view)).toBe('all');
    expect(texts(s)).toEqual(['room 9']);
    // Read again: the first page may be older than the cursor.
    expect(api.getChatMessagesView).toHaveBeenCalledTimes(2);
    expect(api.markRoomRead).not.toHaveBeenCalled();
  });

  it('opens the fallback when the room picked meanwhile is gone too', async () => {
    const { config, list, pages } = silentServer();
    const s = await openSession();
    const running = s.init({ userId: 'alice', room: 't2' });
    await flush();
    void s.selectRoom(3);
    list.resolve({ rooms: [room(1)] });
    config.resolve({ user_id: 'alice' });
    await flush();
    expect(get(s.activeRoomId)).toBe(1);
    pages.at(-1)!.resolve(page(1));
    await running;
    expect(texts(s)).toEqual(['room 1']);
  });

  it('keeps a room made while the list was on its way', async () => {
    const { config, list, pages } = silentServer();
    api.createChatRoom.mockResolvedValue(room(8));
    save('chat.activeRoomId', 2);
    const s = await openSession();
    const running = s.init({ userId: 'alice' });
    await flush();
    const made = s.newRoom('Fresh');
    await flush();
    pages[0].resolve(page(2));
    pages[1].resolve(page(8));
    await made;
    list.resolve({ rooms: [room(1), room(2)] });
    config.resolve({ user_id: 'alice' });
    await running;
    expect(get(s.activeRoomId)).toBe(8);
    expect(get(s.rooms).map((r) => r.id)).toContain(8);
  });

  describe('coming back to the page', () => {
    it('keeps the rows of the same room and asks once', async () => {
      const s = await openSession();
      await s.init({ userId: 'alice', room: 't2' });
      s.teardown();
      const { config, list, pages } = silentServer();
      const running = s.init({ userId: 'alice', room: 't2' });
      expect(texts(s)).toEqual(['room 2']);
      expect(asked()).toEqual([2, 2]);
      await flush();
      expect(texts(s)).toEqual(['room 2']);
      pages[0].resolve(page(2, { event_cursor: 2000 }));
      config.resolve({ user_id: 'alice' });
      list.resolve({ rooms: [room(1), room(2)] });
      await running;
      expect(asked()).toEqual([2, 2]);
      expect(api.chatRoomStreamUrl).toHaveBeenLastCalledWith(2000, 7);
    });

    it('keeps a failed send to one bubble', async () => {
      const s = await openSession();
      await s.init({ userId: 'alice', room: 't2' });
      api.sendChatMessage.mockResolvedValue({ ok: false, reason: 'unreachable' });
      await s.send('never left');
      s.teardown();
      await s.init({ userId: 'alice', room: 't2' });
      expect(texts(s).filter((t) => t === 'never left')).toHaveLength(1);
    });

    it('takes the rows of another room off at once', async () => {
      const s = await openSession();
      await s.init({ userId: 'alice', room: 't2' });
      s.teardown();
      db.readTranscript.mockResolvedValue(null);
      silentServer();
      void s.init({ userId: 'alice', room: 't1' });
      expect(texts(s)).toEqual([]);
      expect(get(s.activeRoomId)).toBe(1);
      expect(get(s.loaded)).toBe(false);
    });

    it('shows nothing of the account before', async () => {
      const s = await openSession();
      await s.init({ userId: 'alice', room: 't2' });
      s.teardown();
      silentServer();
      void s.init({ userId: 'bob', room: 't2' });
      expect(texts(s)).toEqual([]);
      expect(get(s.rooms)).toEqual([]);
    });

    it('paints nothing once it is left again', async () => {
      const { config, list, pages } = silentServer();
      save('chat.activeRoomId', 2);
      const read = deferred<ChatRoom[]>();
      db.readRooms.mockReturnValue(read.promise);
      const s = await openSession();
      const running = s.init({ userId: 'alice' });
      s.teardown();
      read.resolve([room(2)]);
      pages[0].resolve(page(2));
      list.resolve({ rooms: [room(2)] });
      config.resolve({ user_id: 'alice' });
      await running;
      expect(texts(s)).toEqual([]);
      expect(api.chatRoomStreamUrl).not.toHaveBeenCalled();
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});

describe('a load the server refuses', () => {
  const refusal = new Error('API error: 500');

  it('is said once at launch, and the rest of chat still starts', async () => {
    api.getRoomMessages.mockRejectedValue(refusal);
    api.getRoomEvents.mockResolvedValue({ events: [], cursor: 5, gap: false, deletion_cursor: 2 });
    const s = await openSession();
    await s.init({ userId: 'alice', room: 't2' });
    expect(get(s.loadRefused)).toBe(true);
    expect(get(s.loaded)).toBe(false);
    expect(notices.notifyError).not.toHaveBeenCalled();
    expect(api.markRoomRead).not.toHaveBeenCalled();
    expect(api.chatRoomStreamUrl).toHaveBeenCalledWith(5, 2);

    const again = deferred<ChatHistory>();
    api.getRoomMessages.mockReturnValue(again.promise);
    const retry = s.reloadRoom();
    expect(get(s.loadRefused)).toBe(false);
    again.resolve(page(2));
    await retry;
    expect(texts(s)).toEqual(['room 2']);
    expect(get(s.loaded)).toBe(true);
    expect(readRoomIds()).toEqual([2]);
  });

  it('is said on a switch, and goes with the room', async () => {
    const s = await openSession();
    await s.init({ userId: 'alice' });
    api.getRoomMessages.mockRejectedValueOnce(refusal);
    await expect(s.selectRoom(2)).rejects.toThrow('API error: 500');
    expect(get(s.loadRefused)).toBe(true);
    expect(notices.notifyError).not.toHaveBeenCalled();
    api.getRoomMessages.mockReturnValue(new Promise(() => {}));
    void s.selectRoom(3);
    expect(get(s.loadRefused)).toBe(false);
  });

  it('goes with the room on a step into a view', async () => {
    api.getRoomMessages.mockRejectedValue(refusal);
    const s = await openSession();
    await s.init({ userId: 'alice' });
    expect(get(s.loadRefused)).toBe(true);
    void s.selectView('all');
    expect(get(s.loadRefused)).toBe(false);
  });

  it('comes back when trying again fails too', async () => {
    api.getRoomMessages.mockRejectedValue(refusal);
    const s = await openSession();
    await s.init({ userId: 'alice' });
    await s.reloadRoom();
    expect(get(s.loadRefused)).toBe(true);
  });

  it('is not said over rows, which stay', async () => {
    const s = await openSession();
    await s.init({ userId: 'alice', room: 't2' });
    s.teardown();
    api.getRoomMessages.mockRejectedValue(refusal);
    await s.init({ userId: 'alice', room: 't2' });
    expect(texts(s)).toEqual(['room 2']);
    expect(get(s.loadRefused)).toBe(false);
    // Nothing on screen says these are old, so a notice has to.
    expect(notices.notifyError).toHaveBeenCalledTimes(1);
  });

  it('waits for a newer load of the same room', async () => {
    const s = await openSession();
    await s.init({ userId: 'alice' });
    const first = deferred<ChatHistory>();
    const second = deferred<ChatHistory>();
    api.getRoomMessages.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const switched = s.selectRoom(2).catch(() => {});
    const retry = s.reloadRoom();
    first.reject(refusal);
    await switched;
    expect(get(s.loadRefused)).toBe(false);
    second.resolve(page(2));
    await retry;
    expect(texts(s)).toEqual(['room 2']);
  });

  it('has no second report from a jump into the room', async () => {
    const s = await openSession();
    await s.init({ userId: 'alice' });
    api.getRoomMessages.mockRejectedValue(refusal);
    expect(await s.jumpToTask('t2', 5)).toBe(false);
    expect(get(s.loadRefused)).toBe(true);
    // As a link opens it: the room is up, and refused, by the time of the jump.
    expect(await s.jumpToMsgId('t2', 5)).toBe(false);
    expect(notices.notifyError).not.toHaveBeenCalled();
  });

  it('ends the spinner of a room opened early when the room list fails', async () => {
    api.getRoomMessages.mockRejectedValue(refusal);
    api.getChatRooms.mockRejectedValue(refusal);
    const s = await openSession();
    await s.init({ userId: 'alice', room: 't2' });
    expect(notices.notifyError).toHaveBeenCalledTimes(1);
    expect(get(s.loadRefused)).toBe(true);
  });
});

function queued(text: string, over: Record<string, unknown> = {}) {
  return {
    cid: 1,
    text,
    attachments: [],
    held: false,
    queuedAt: Date.now(),
    reason: 'busy',
    ...over,
  };
}

describe('two loads of one room, both refused', () => {
  const refusal = () => new Error('500');

  async function twoLoads() {
    const s = await openSession();
    await s.init({ userId: 'alice', room: 't1' });
    db.readTranscript.mockImplementation(async (_u: string, t: string) =>
      t === 't2' ? saved(2) : null,
    );
    const first = deferred<ChatHistory>();
    const second = deferred<ChatHistory>();
    api.getRoomMessages
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    const opening = s.selectRoom(2).catch(() => {});
    await flush();
    expect(texts(s)).toEqual(['saved 2']);
    return { s, first, second, opening };
  }

  it.each([['the newer first'], ['the older first']])('says so with %s', async (order) => {
    const { s, first, second, opening } = await twoLoads();
    const again = s.reloadRoom();
    const [one, other] = order === 'the newer first' ? [second, first] : [first, second];
    one.reject(refusal());
    await flush();
    other.reject(refusal());
    await Promise.all([opening, again]);
    expect(texts(s)).toEqual([]);
    expect(get(s.loadRefused)).toBe(true);
  });

  it('leaves the rows of a newer visit alone when the older is refused', async () => {
    const { s, first, second, opening } = await twoLoads();
    api.getRoomMessages.mockReset();
    api.getRoomMessages.mockImplementation((id: number) =>
      id === 2 ? second.promise : Promise.resolve(page(id)),
    );
    await s.selectRoom(1);
    const back = s.selectRoom(2).catch(() => {});
    await flush();
    expect(texts(s)).toEqual(['saved 2']);

    first.reject(refusal());
    await opening;
    expect(texts(s)).toEqual(['saved 2']);
    expect(get(s.loadRefused)).toBe(false);

    conn.setOnline(false);
    second.reject(new Error('gone'));
    await back;
    expect(texts(s)).toEqual(['saved 2']);
  });
});

it('reads a view again when the cursor only came after its page', async () => {
  save('chat.view', 'all');
  api.getRoomEvents
    .mockRejectedValueOnce(new Error('500'))
    .mockResolvedValue({ events: [], cursor: 50, gap: false });
  const s = await openSession();
  await s.init({ userId: 'alice' });
  expect(api.getChatMessagesView).toHaveBeenCalledTimes(2);
});
