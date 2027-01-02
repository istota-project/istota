/**
 * Going back to a recently shown room: its rows are on screen in the same tick,
 * from memory, and everything that has happened to them since is in them.
 *
 * The store and `offline/transcripts.ts` are real; only the database under them
 * is a double, and by default one that never answers a transcript read, so
 * nothing painted here can have come from it.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatHistory, ChatRoom } from '$lib/api';
import type { ChatSession } from './chat';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  chatRoomStreamUrl: vi.fn(() => '/stream'),
  chatStreamUrl: vi.fn(() => '/task-stream'),
});

const db = vi.hoisted(() => ({
  readTranscript: vi.fn(),
  writeTranscript: vi.fn(),
  appendTranscriptRows: vi.fn(),
  deleteTranscript: vi.fn(),
  keepTranscripts: vi.fn(),
  removeCachedMessages: vi.fn(),
  removeCachedUnstored: vi.fn(),
  readRooms: vi.fn(),
  writeRooms: vi.fn(),
  readConfig: vi.fn(),
  writeConfig: vi.fn(),
  pruneOffline: vi.fn(),
  clearOffline: vi.fn(),
}));
vi.mock('$lib/offline/db', () => db);

type Row = ChatHistory['messages'][number];

const room = (id: number) =>
  ({
    id,
    token: `t${id}`,
    name: `Room ${id}`,
    archived: false,
    created_at: '',
    updated_at: '',
    origin: 'web',
    unread_count: 0,
  }) as ChatRoom;

/** Room `n`'s first two rows. The task is every room's, the ids are its own. */
function turn(n: number): Row[] {
  const shared = { created_at: '2026-08-30T10:00:00Z', task_id: 1, starred: false };
  return [
    { ...shared, role: 'user', text: `ask ${n}`, msg_id: n * 10 },
    { ...shared, role: 'assistant', text: `reply ${n}`, msg_id: n * 10 + 1, status: 'completed' },
  ];
}

function streamed(roomId: number, msgId: number, text: string, over: Partial<Row> = {}): Row {
  return {
    role: 'assistant',
    text,
    created_at: '2026-08-30T11:00:00Z',
    msg_id: msgId,
    starred: false,
    room_token: `t${roomId}`,
    ...over,
  };
}

const page = (messages: Row[], over: Partial<ChatHistory> = {}): ChatHistory => ({
  messages,
  active_task: null,
  active_tasks: [],
  has_more: true,
  oldest_cursor: { ts: '2026-08-30 10:00:00', id: 1 },
  event_cursor: 1,
  deletion_cursor: 0,
  ...over,
});

function deepFreeze<T>(value: T): T {
  if (value && typeof value === 'object') {
    Object.values(value).forEach(deepFreeze);
    Object.freeze(value);
  }
  return value;
}

type Load = { id: number; answer: (hist: ChatHistory) => void; refuse: (e: Error) => void };
/** Loads asked for since `hold`, in order. */
let loads: Load[] = [];
function hold() {
  loads = [];
  api.getRoomMessages.mockImplementation(
    (id: number) =>
      new Promise<ChatHistory>((answer, refuse) => loads.push({ id, answer, refuse })),
  );
}
/** The server answers at once, with what it has for each room. */
function serve() {
  api.getRoomMessages.mockImplementation(async (id: number) => page(structuredClone(turn(id))));
}

class FakeStream extends EventTarget {
  static current: FakeStream | null = null;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;
  constructor() {
    super();
    FakeStream.current = this;
    queueMicrotask(() => this.onopen?.());
  }
  close() {}
}
const emit = (kind: string, payload: unknown) =>
  FakeStream.current!.dispatchEvent(new MessageEvent(kind, { data: JSON.stringify(payload) }));

const texts = (s: ChatSession) => get(s.messages).map((m) => m.text);
const settle = async () => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};

async function boot(ids = [1, 2]) {
  api.getChatRooms.mockResolvedValue({ rooms: ids.map(room) });
  vi.resetModules();
  const { getChatSession } = await import('./chat');
  const s = getChatSession();
  await s.init({ userId: 'alice' });
  return s;
}

/** Room 1 was shown, room 2 is on screen, and every further load is held. */
async function onRoomTwo(ids?: number[]) {
  const s = await boot(ids);
  await s.selectRoom(2);
  expect(texts(s)).toEqual(['ask 2', 'reply 2']);
  hold();
  return s;
}

/** What room 1 shows in the tick it is selected in. */
function backToOne(s: ChatSession) {
  void s.selectRoom(1).catch(() => {});
  return texts(s);
}

beforeEach(() => {
  for (const bag of [api, db]) {
    Object.values(bag).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v) (v as any).mockReset();
    });
  }
  localStorage.clear();
  localStorage.setItem('chat.activeRoomId', '1');
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 60000, user_id: 'alice' });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.getTaskEvents.mockResolvedValue({ events: [] });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  db.readTranscript.mockReturnValue(new Promise(() => {}));
  db.readRooms.mockResolvedValue(null);
  db.readConfig.mockResolvedValue(null);
  db.clearOffline.mockResolvedValue(true);
  serve();
  vi.stubGlobal('EventSource', FakeStream);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('a switch back', () => {
  it('has the rows in the same tick, with the network and the database silent', async () => {
    const s = await onRoomTwo();
    const cidsOfTwo = get(s.messages).map((m) => m.cid);
    db.readTranscript.mockClear();

    expect(backToOne(s)).toEqual(['ask 1', 'reply 1']);
    expect(get(s.loaded)).toBe(true);
    // A saved copy, so nothing may read it as the whole conversation.
    expect(get(s.offlineTranscript)).toBe(true);
    expect(get(s.hasMore)).toBe(false);
    expect(await s.loadOlder()).toBe(false);
    expect(loads.map((l) => l.id)).toEqual([1]);
    expect(db.readTranscript).not.toHaveBeenCalled();
    // The two rooms share a task id, and no row of one becomes the other's.
    for (const m of get(s.messages)) expect(cidsOfTwo).not.toContain(m.cid);
    // Not read until the server has answered for it.
    expect(api.markRoomRead).not.toHaveBeenLastCalledWith(1);
  });

  it('keeps every row the server repeats, and takes its paging', async () => {
    const s = await onRoomTwo();
    backToOne(s);
    const before = get(s.messages);
    const newer = { ...turn(1)[1], text: 'one more', msg_id: 15, task_id: 2 };
    loads[0].answer(page([...structuredClone(turn(1)), newer]));
    await settle();
    expect(texts(s)).toEqual(['ask 1', 'reply 1', 'one more']);
    expect(get(s.messages)[0]).toBe(before[0]);
    expect(get(s.messages)[1]).toBe(before[1]);
    expect(get(s.offlineTranscript)).toBe(false);
    expect(get(s.hasMore)).toBe(true);
    expect(api.markRoomRead).toHaveBeenLastCalledWith(1);
  });

  it('takes the rows down again when the server refuses the room', async () => {
    const s = await onRoomTwo();
    expect(backToOne(s)).toHaveLength(2);
    loads[0].refuse(new Error('API error: 500'));
    await settle();
    expect(texts(s)).toEqual([]);
    expect(get(s.loadRefused)).toBe(true);
  });

  it('paints a room opened from a link on the next mount', async () => {
    const s = await onRoomTwo();
    s.teardown();
    void s.init({ userId: 'alice', room: 't1' });
    expect(get(s.activeRoomId)).toBe(1);
    expect(texts(s)).toEqual(['ask 1', 'reply 1']);
    s.teardown();
  });

  it('is not changed by what the client does to a message', async () => {
    api.getRoomMessages.mockImplementation(async (id: number) => page(deepFreeze(turn(id))));
    const s = await boot();
    api.setChatMessageStarred.mockResolvedValue(undefined);
    await s.toggleStar(get(s.messages)[1].cid);
    expect(get(s.messages)[1].starred).toBe(true);
    // The stored row arrives over the one on screen, which is changed in place.
    emit('message', deepFreeze(streamed(1, 11, 'edited', { task_id: 1 })));
    await s.selectRoom(2);
    hold();
    expect(backToOne(s)).toEqual(['ask 1', 'edited']);
  });
});

describe('what happened to the room meanwhile', () => {
  it('shows a row that has not reached storage yet', async () => {
    const s = await onRoomTwo();
    emit('message', streamed(1, 15, 'just in'));
    expect(db.appendTranscriptRows).not.toHaveBeenCalled();
    expect(backToOne(s)).toEqual(['ask 1', 'reply 1', 'just in']);
  });

  it('keeps a streamed row that the page answering later does not have', async () => {
    const s = await onRoomTwo();
    backToOne(s);
    emit('message', streamed(1, 15, 'just in'));
    loads[0].answer(page(turn(1)));
    await settle();
    void s.selectRoom(2);
    expect(backToOne(s)).toEqual(['ask 1', 'reply 1', 'just in']);
  });

  it('counts the waiting rows into a copy read from the device', async () => {
    const s = await boot([1, 2, 3]);
    hold();
    emit('message', streamed(3, 35, 'just in'));
    db.readTranscript.mockResolvedValue({ messages: turn(3) });
    void s.selectRoom(3);
    await settle();
    expect(texts(s)).toEqual(['ask 3', 'reply 3', 'just in']);
    // …and from then on the room is held here.
    void s.selectRoom(1);
    void s.selectRoom(3);
    expect(texts(s)).toEqual(['ask 3', 'reply 3', 'just in']);
  });

  it('starts no copy for a room that was never shown', async () => {
    const s = await boot([1, 2, 3]);
    hold();
    emit('message', streamed(3, 35, 'just in'));
    void s.selectRoom(3);
    expect(texts(s)).toEqual([]);
    expect(get(s.loaded)).toBe(false);
  });

  it('replaces a turn drawn from its task with the stored row', async () => {
    const { msg_id: _id, ...unstored } = turn(1)[1];
    api.getRoomMessages.mockResolvedValueOnce(
      page([turn(1)[0], { ...unstored, text: 'draft', unstored: true }]),
    );
    const s = await onRoomTwo();
    emit('message', streamed(1, 11, 'stored', { task_id: 1 }));
    expect(backToOne(s)).toEqual(['ask 1', 'stored']);
  });

  it('drops a message another device deleted, whatever storage does', async () => {
    const s = await onRoomTwo();
    db.removeCachedMessages.mockReturnValue(new Promise(() => {}));
    emit('message', streamed(1, 15, 'just in'));
    emit('message_deleted', { deletions: [{ msg_id: 11 }, { msg_id: 15 }], cursor: 1 });
    expect(backToOne(s)).toEqual(['ask 1']);
  });

  it('drops a message deleted here, before the stream says so', async () => {
    const s = await boot();
    api.deleteChatMessage.mockResolvedValue({ ok: true });
    await s.deleteMessage(get(s.messages)[1].cid);
    await s.selectRoom(2);
    hold();
    expect(backToOne(s)).toEqual(['ask 1']);
  });

  it('drops an unstored answer deleted here', async () => {
    const { msg_id: _id, ...unstored } = turn(1)[1];
    api.getRoomMessages.mockResolvedValueOnce(
      page([turn(1)[0], { ...unstored, unstored: true, deletable: true }]),
    );
    const s = await boot();
    api.deleteUnstoredChatRow.mockResolvedValue({ ok: true });
    await s.deleteMessage(get(s.messages)[1].cid);
    await s.selectRoom(2);
    hold();
    expect(backToOne(s)).toEqual(['ask 1']);
  });

  it.each([
    ['archived', (s: ChatSession) => s.setRoomArchived(1, true)],
    ['deleted or left', (s: ChatSession) => s.deleteRoom(1)],
    ['removed on another device', async () => void emit('room', { action: 'remove', id: 1 })],
  ])('holds nothing of a room that was %s', async (_how, remove) => {
    const s = await onRoomTwo();
    api.updateChatRoom.mockResolvedValue(room(1));
    api.deleteChatRoom.mockResolvedValue({ ok: true });
    db.deleteTranscript.mockReturnValue(new Promise(() => {}));
    await remove(s);
    emit('room', { action: 'upsert', room: room(1) }); // back, as an unarchive is
    expect(backToOne(s)).toEqual([]);
  });

  it('holds nothing of a room the server no longer lists', async () => {
    const s = await onRoomTwo();
    s.teardown();
    serve();
    api.getChatRooms.mockResolvedValue({ rooms: [room(2)] });
    await s.init({ userId: 'alice' });
    emit('room', { action: 'upsert', room: room(1) });
    hold();
    expect(backToOne(s)).toEqual([]);
  });

  it('is not put back by an answer older than the copy', async () => {
    const s = await boot();
    hold();
    const [two, one] = [s.selectRoom(2), s.selectRoom(1)];
    void s.selectRoom(2);
    const late = loads.filter((l) => l.id === 2);
    late[1].answer(page([{ ...turn(2)[0], text: 'newer' }]));
    await settle();
    late[0].answer(page([{ ...turn(2)[0], text: 'older' }]));
    await settle();
    void s.selectRoom(1);
    void s.selectRoom(2);
    expect(texts(s)).toEqual(['newer']);
    void two;
    void one;
  });
});

describe('how long it is held', () => {
  it('holds the 6 rooms shown last', async () => {
    const s = await boot([1, 2, 3, 4, 5, 6, 7]);
    for (const id of [2, 3, 4, 5, 6]) await s.selectRoom(id);
    await s.selectRoom(1); // shown again, so room 2 is now the oldest
    await s.selectRoom(7);
    hold();
    expect(backToOne(s)).toEqual(['ask 1', 'reply 1']);
    void s.selectRoom(2);
    expect(texts(s)).toEqual([]);
  });

  it('holds no more of a room than the device does', async () => {
    const many = Array.from({ length: 70 }, (_, i) => streamed(1, i + 100, `row ${i}`));
    api.getRoomMessages.mockResolvedValueOnce(page(many));
    const s = await onRoomTwo();
    expect(backToOne(s)).toHaveLength(50);
    expect(texts(s)[0]).toBe('row 20');
  });

  it('gives nothing to another account', async () => {
    const s = await onRoomTwo();
    s.teardown();
    api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 60000, user_id: 'bob' });
    void s.init({ userId: 'bob', room: 't1' });
    await settle();
    expect(get(s.activeRoomId)).toBe(1);
    expect(texts(s)).toEqual([]);
    s.teardown();
  });

  it.each([
    [
      'signing out or an expired session',
      async () => (await import('$lib/offline/lastUser')).forgetLastUserId(),
    ],
    [
      'clearing the offline data, with a database that never answers',
      async () => {
        db.clearOffline.mockReturnValue(new Promise(() => {}));
        void (await import('$lib/offline/clear')).clearOfflineData();
      },
    ],
  ])('is dropped by %s', async (_how, drop) => {
    const s = await onRoomTwo();
    await drop();
    expect(backToOne(s)).toEqual([]);
  });
});
