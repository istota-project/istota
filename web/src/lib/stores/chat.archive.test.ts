/**
 * Archived rooms in the chat store.
 *
 * An archived room stays in `$rooms` with a flag, so what is held here is where
 * the store must pass it over (the room it opens by itself, the send queue, the
 * aggregate panes) and where it must not (opening it by name or after a reload).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatHistory, ChatRoom } from '$lib/api';
import { SEND_QUEUE_STORAGE_KEY } from './sendQueue';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  chatRoomStreamUrl: vi.fn(() => '/stream'),
  chatStreamUrl: vi.fn(() => '/task-stream'),
});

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

const ARCHIVED_AT = '2026-12-03T10:00:00Z';

function room(id: number, over: Partial<ChatRoom> = {}): ChatRoom {
  return {
    id,
    token: `t${id}`,
    name: `Room ${id}`,
    archived: false,
    archived_at: null,
    created_at: '',
    updated_at: '',
    origin: 'web',
    unread_count: 0,
    starred_count: 0,
    // Newest first by id, so the order the store keeps is the order given here.
    last_activity: `2026-12-01T10:00:${String(59 - id).padStart(2, '0')}Z`,
    ...over,
  };
}
const archived = (id: number, over: Partial<ChatRoom> = {}) =>
  room(id, { archived: true, archived_at: ARCHIVED_AT, ...over });
const thread = (id: number) => room(id, { email_thread: true, read_only: true, listed: false });

/** The room stream and the task streams, by what each was opened on. */
class FakeEventSource {
  static open: FakeEventSource[] = [];
  listeners = new Map<string, ((e: unknown) => void)[]>();
  onerror: (() => void) | null = null;
  onopen: (() => void) | null = null;
  constructor(public url: string) {
    FakeEventSource.open.push(this);
  }
  addEventListener(kind: string, fn: (e: unknown) => void) {
    this.listeners.set(kind, [...(this.listeners.get(kind) ?? []), fn]);
  }
  close() {
    FakeEventSource.open = FakeEventSource.open.filter((es) => es !== this);
  }
}

async function emit(url: string, kind: string, payload: unknown, lastEventId = '') {
  const es = FakeEventSource.open.find((source) => source.url === url)!;
  for (const fn of es.listeners.get(kind) ?? []) fn({ data: JSON.stringify(payload), lastEventId });
  await settle();
}
const roomFrame = (frame: unknown) => emit('/stream', 'room', frame);

async function settle() {
  await vi.advanceTimersByTimeAsync(0);
}

type Session = ReturnType<typeof import('./chat').getChatSession>;
let current: Session | null = null;

async function boot(rooms: ChatRoom[], open: Parameters<Session['init']>[0] = {}) {
  api.getChatRooms.mockResolvedValue({ rooms });
  vi.resetModules();
  const s = (await import('./chat')).getChatSession();
  current = s;
  await s.init(open);
  await settle();
  return s;
}

const roomOf = (s: Session, id: number) => get(s.rooms).find((r) => r.id === id);

const QUEUE_KEY = SEND_QUEUE_STORAGE_KEY;
function seedQueue(token: string, reason: 'busy' | 'offline', text = 'written earlier') {
  persisted.store.set(
    QUEUE_KEY,
    JSON.stringify({
      [`alice:room:${token}`]: [
        { cid: 1, text, attachments: [], held: false, queuedAt: Date.now(), reason },
      ],
    }),
  );
}
const queued = (s: Session) =>
  get(s.messages)
    .filter((m) => m.sendState === 'queued')
    .map((m) => [m.text, !!m.queueHeld]);

beforeEach(() => {
  Object.values(api).forEach((v) => {
    if (typeof v === 'function' && 'mockReset' in v)
      (v as unknown as { mockReset(): void }).mockReset();
  });
  Object.values(notices).forEach((v) => v.mockReset());
  persisted.store.clear();
  api.chatRoomStreamUrl.mockReturnValue('/stream');
  api.chatStreamUrl.mockReturnValue('/task-stream');
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 1500, user_id: 'alice' });
  api.getRoomMessages.mockResolvedValue({ messages: [], active_task: null, active_tasks: [] });
  api.getChatMessagesView.mockResolvedValue({ messages: [], has_more: false });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.getTaskEvents.mockResolvedValue({ events: [], next_seq: 0 });
  api.listOutboundDrafts.mockResolvedValue({ drafts: [] });
  api.fetchChatCommands.mockResolvedValue({ commands: [], model_aliases: [], command_aliases: [] });
  api.updateChatRoom.mockImplementation(async (id: number, patch: { archived: boolean }) =>
    patch.archived ? archived(id) : room(id),
  );
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  FakeEventSource.open = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.useFakeTimers();
});

afterEach(() => {
  current?.teardown();
  current = null;
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('setRoomArchived', () => {
  it('opens the first listed room when the open one is archived', async () => {
    const s = await boot([room(1, { starred_count: 2 }), archived(2), thread(3), room(4)]);
    expect(get(s.activeRoomId)).toBe(1);

    expect(await s.setRoomArchived(1, true)).toBe(true);
    await settle();

    expect(api.updateChatRoom).toHaveBeenCalledWith(1, { archived: true });
    expect(roomOf(s, 1)).toMatchObject({
      archived: true,
      archived_at: ARCHIVED_AT,
      unread_count: 0,
      starred_count: 0,
    });
    expect(get(s.activeRoomId)).toBe(4);
  });

  it('leaves no room open when the last one is archived, with its turn still running', async () => {
    api.sendChatMessage.mockResolvedValue({ ok: true, status: 200, task_id: 7 });
    persisted.store.set('chat.activeRoomId', '1');
    const s = await boot([room(1), archived(2)]);
    await s.send('a long job');
    expect(get(s.status)).toBe('streaming');

    await s.setRoomArchived(1, true);
    await settle();

    expect(get(s.activeRoomId)).toBeNull();
    expect(get(s.messages)).toEqual([]);
    expect(get(s.loaded)).toBe(true);
    expect(get(s.status)).toBe('idle');
    // A reload must not open the room again as the one last on screen.
    s.teardown();
    const again = await boot([archived(1), archived(2)]);
    expect(get(again.activeRoomId)).toBeNull();
  });

  it('leaves another open room, and an open pane, where they are', async () => {
    const s = await boot([room(1), room(2, { unread_count: 4 }), room(3)]);
    await s.setRoomArchived(2, true);
    await settle();
    expect(get(s.activeRoomId)).toBe(1);
    expect(roomOf(s, 2)?.unread_count).toBe(0);

    await s.selectView('archived');
    await s.setRoomArchived(3, true);
    await s.setRoomArchived(2, false);
    await settle();
    expect(get(s.view)).toBe('archived');
    expect(get(s.activeRoomId)).toBeNull();
  });

  it('takes the count of stars and the place from the server after an unarchive', async () => {
    const s = await boot([room(1), archived(2)]);
    api.getChatRooms.mockResolvedValue({
      rooms: [room(2, { starred_count: 3, last_activity: '2026-12-02T10:00:00Z' }), room(1)],
    });
    await s.setRoomArchived(2, false);
    await settle();
    expect(get(s.rooms).map((r) => r.id)).toEqual([2, 1]);
    expect(roomOf(s, 2)).toMatchObject({ archived: false, archived_at: null, starred_count: 3 });
  });

  it.each([
    [true, "Couldn't archive the room."],
    [false, "Couldn't unarchive the room."],
  ])('changes nothing when the server refuses, archived=%s', async (wanted, message) => {
    const s = await boot([wanted ? room(1, { starred_count: 2 }) : archived(1), room(2)], {
      room: 't1',
    });
    const before = get(s.rooms);
    api.updateChatRoom.mockRejectedValue(new Error('404'));

    expect(await s.setRoomArchived(1, wanted)).toBe(false);
    await settle();

    expect(get(s.rooms)).toEqual(before);
    expect(get(s.activeRoomId)).toBe(1);
    expect(notices.notifyError.mock.calls.map((c) => c[0])).toEqual([message]);
  });

  it('is not undone by a room list that was asked for before it', async () => {
    const s = await boot([room(1), room(2, { unread_count: 1 })]);
    let answer!: (list: { rooms: ChatRoom[] }) => void;
    api.getChatRooms.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    const refreshing = s.refreshRooms();
    await s.setRoomArchived(2, true);
    answer({ rooms: [room(1), room(2, { unread_count: 5 })] });
    await refreshing;
    expect(roomOf(s, 2)).toMatchObject({
      archived: true,
      archived_at: ARCHIVED_AT,
      unread_count: 0,
    });
  });
});

describe('a room archived on another device', () => {
  const by = {
    'the room list': async (s: Session, r: ChatRoom) => {
      api.getChatRooms.mockResolvedValue({ rooms: [r, room(2)] });
      await s.refreshRooms();
    },
    'a room frame': async (_s: Session, r: ChatRoom) => {
      // The snapshot carries no counts and no activity.
      const { unread_count: _u, starred_count: _s2, last_activity: _l, ...frame } = r;
      api.getChatRooms.mockResolvedValue({ rooms: [r, room(2)] });
      await roomFrame({ action: 'upsert', room: frame });
    },
  };

  it.each(Object.entries(by))('takes the flag from %s, both ways', async (_how, apply) => {
    const s = await boot([room(1, { unread_count: 3, starred_count: 1 }), room(2)], { room: 't2' });
    await apply(s, archived(1));
    expect(roomOf(s, 1)).toMatchObject({
      archived: true,
      archived_at: ARCHIVED_AT,
      unread_count: 0,
      starred_count: 0,
    });
    await apply(s, room(1, { starred_count: 1 }));
    await settle();
    expect(roomOf(s, 1)).toMatchObject({ archived: false, archived_at: null, starred_count: 1 });
  });

  it.each(Object.entries(by))('stays on screen when %s says so', async (_how, apply) => {
    const s = await boot([room(1), room(2)]);
    await apply(s, archived(1));
    expect(get(s.activeRoomId)).toBe(1);
  });

  it('says nothing about a room in a frame that lacks the flag', async () => {
    const s = await boot([archived(1), room(2)]);
    await roomFrame({ action: 'upsert', room: { id: 1, token: 't1', name: 'Renamed' } });
    expect(roomOf(s, 1)).toMatchObject({
      name: 'Renamed',
      archived: true,
      archived_at: ARCHIVED_AT,
    });
  });
});

describe('the room the store opens by itself', () => {
  it('is a listed one on a first visit, and none when every room is archived', async () => {
    const s = await boot([archived(1), thread(2), room(3)]);
    expect(get(s.activeRoomId)).toBe(3);
    s.teardown();
    persisted.store.clear();
    const empty = await boot([archived(1)]);
    expect(get(empty.activeRoomId)).toBeNull();
    expect(get(empty.loaded)).toBe(true);
  });

  it.each(['a delete', 'a remove frame'])('is a listed one after %s', async (how) => {
    const s = await boot([room(1), archived(2), room(3)]);
    api.deleteChatRoom.mockResolvedValue({ status: 'ok' });
    if (how === 'a delete') await s.deleteRoom(1);
    else await roomFrame({ action: 'remove', id: 1 });
    expect(get(s.activeRoomId)).toBe(3);
  });

  it('is the archived one that was on screen, or that the address names', async () => {
    persisted.store.set('chat.activeRoomId', '2');
    const s = await boot([room(1), archived(2), archived(3)]);
    expect(get(s.activeRoomId)).toBe(2);
    s.teardown();
    const linked = await boot([room(1), archived(2), archived(3)], { room: 't3' });
    expect(get(linked.activeRoomId)).toBe(3);
  });
});

describe('messages waiting to be sent into an archived room', () => {
  it.each([
    ['offline', 1, []],
    ['busy', 0, [['written earlier', true]]],
  ] as const)(
    'keeps a stored %s message back until the room is unarchived',
    async (reason, posts, rows) => {
      seedQueue('t1', reason);
      api.sendChatMessage.mockResolvedValue({ ok: true, status: 200, task_id: 7 });
      const s = await boot([archived(1), room(2)], { room: 't1' });
      expect(get(s.activeRoomId)).toBe(1);
      expect(queued(s)).toEqual([]);
      expect(api.sendChatMessage).not.toHaveBeenCalled();

      api.getChatRooms.mockResolvedValue({ rooms: [room(1), room(2)] });
      await s.setRoomArchived(1, false);
      await settle();

      expect(api.sendChatMessage).toHaveBeenCalledTimes(posts);
      expect(queued(s)).toEqual(rows);
    },
  );

  it('sends nothing once a frame says the open room is archived, and keeps the text', async () => {
    api.sendChatMessage.mockResolvedValue({ ok: true, status: 200, task_id: 7 });
    const s = await boot([room(1), room(2)]);
    await s.send('the first turn');
    await s.send('and another thing');
    expect(queued(s)).toEqual([['and another thing', false]]);
    api.sendChatMessage.mockClear();

    await roomFrame({ action: 'upsert', room: archived(1) });
    await emit('/task-stream', 'done', {}, '1');
    expect(get(s.status)).toBe('idle');
    expect(api.sendChatMessage).not.toHaveBeenCalled();
    expect(queued(s)).toEqual([['and another thing', false]]);

    await roomFrame({ action: 'upsert', room: room(1) });
    expect(api.sendChatMessage).toHaveBeenCalledTimes(1);
    expect(api.sendChatMessage.mock.calls[0][1]).toBe('and another thing');
  });
});

describe('unarchiving the room on screen', () => {
  const written: Partial<ChatHistory> = {
    messages: [{ role: 'assistant', text: 'while archived', msg_id: 9, room_token: 't1' } as never],
    active_task: null,
    active_tasks: [],
  };

  // The room stream leaves an archived room out, so only a reload has them.
  it.each(['its button', 'a room frame', 'the room list', 'a recovery that loaded the room first'])(
    'shows what was written meanwhile, by %s',
    async (by) => {
      const s = await boot([archived(1), room(2)], { room: 't1' });
      expect(get(s.messages)).toEqual([]);
      api.getChatRooms.mockResolvedValue({ rooms: [room(1), room(2)] });
      api.getRoomMessages.mockResolvedValue(written);
      if (by.startsWith('a recovery')) {
        api.getRoomMessages.mockResolvedValueOnce({ ...written, messages: [] });
      }

      if (by === 'its button') await s.setRoomArchived(1, false);
      else if (by === 'a room frame') await roomFrame({ action: 'upsert', room: room(1) });
      else if (by === 'the room list') await s.refreshRooms();
      else await emit('/stream', 'gap', { cursor: 9 });
      await settle();

      expect(get(s.messages).map((m) => m.msgId)).toEqual([9]);
    },
  );

  it('sends what was waiting although the reload was refused', async () => {
    seedQueue('t1', 'offline');
    api.sendChatMessage.mockResolvedValue({ ok: true, status: 200, task_id: 7 });
    const s = await boot([archived(1), room(2)], { room: 't1' });
    api.getChatRooms.mockResolvedValue({ rooms: [room(1), room(2)] });
    api.getRoomMessages.mockRejectedValue(new Error('500'));
    await s.setRoomArchived(1, false);
    await settle();
    expect(api.sendChatMessage).toHaveBeenCalledTimes(1);
  });
});

describe('the Archived pane', () => {
  const page: Partial<ChatHistory> = {
    messages: [{ role: 'assistant', text: 'hello', msg_id: 5, room_token: 't1' } as never],
    has_more: true,
    oldest_cursor: { ts: '2026-12-01 10:00:00', id: 5 } as never,
  };

  it('closes the room or pane that was open and asks for no message page', async () => {
    const s = await boot([room(1), archived(2)]);
    api.getChatMessagesView.mockResolvedValue(page);
    await s.selectView('all');
    expect(get(s.hasMore)).toBe(true);
    api.getChatMessagesView.mockClear();
    api.getRoomMessages.mockClear();
    api.getChatRooms.mockClear();

    await s.selectView('archived');
    expect(get(s.view)).toBe('archived');
    expect(get(s.activeRoomId)).toBeNull();
    expect(get(s.messages)).toEqual([]);
    expect(get(s.loaded)).toBe(true);
    expect(get(s.hasMore)).toBe(false);
    expect(api.getChatRooms).toHaveBeenCalledTimes(1);

    expect(await s.loadOlder()).toBe(false);
    await emit('/stream', 'gap', { cursor: 9 });
    expect(api.getChatRooms).toHaveBeenCalledTimes(2);
    expect(get(s.loaded)).toBe(true);
    expect(api.getChatMessagesView).not.toHaveBeenCalled();
    expect(api.getRoomMessages).not.toHaveBeenCalled();
  });

  it.each(['the last visit', 'the address'])('opens from %s', async (from) => {
    if (from === 'the last visit') persisted.store.set('chat.view', '"archived"');
    const s = await boot([room(1)], from === 'the address' ? { view: 'archived' } : {});
    expect(get(s.view)).toBe('archived');
    expect(get(s.activeRoomId)).toBeNull();
    expect(get(s.loaded)).toBe(true);
    expect(persisted.store.get('chat.view')).toBe('"archived"');
    expect(api.getChatMessagesView).not.toHaveBeenCalled();
    expect(api.getRoomMessages).not.toHaveBeenCalled();
  });

  it('takes no streamed message, and an archived room’s reaches no pane and no count', async () => {
    const s = await boot([room(1), archived(2)]);
    const row = (id: number, token: string) => ({
      role: 'assistant',
      text: 'news',
      msg_id: id,
      room_token: token,
      created_at: '2026-12-04T10:00:00Z',
    });
    await s.selectView('archived');
    await emit('/stream', 'message', row(5, 't1'), '5');
    expect(get(s.messages)).toEqual([]);

    await s.selectView('all');
    await emit('/stream', 'message', row(6, 't2'), '6');
    await emit('/stream', 'message', row(7, 't1'), '7');
    expect(get(s.messages).map((m) => m.msgId)).toEqual([7]);
    expect(roomOf(s, 2)?.unread_count).toBe(0);
  });
});
