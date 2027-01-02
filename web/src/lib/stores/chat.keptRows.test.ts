/**
 * The server's page over the saved copy: what did not change is not redrawn.
 *
 * A row keeps its object and `cid` when it was built from the same wire row the
 * server sends again. A row the client changed since it was built is never kept,
 * whatever its wire row says: a redraw costs time and a stale row is wrong.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatHistory, ChatRoom } from '$lib/api';
import { placeSteerNotes } from './segments';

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
  isUnstoredRow: vi.fn(() => false),
  readRooms: vi.fn(),
  writeRooms: vi.fn(),
  readConfig: vi.fn(),
  writeConfig: vi.fn(),
  pruneOffline: vi.fn(),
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

const stamp = (n: number) => `2026-08-30T10:${String(n).padStart(2, '0')}:00Z`;

function user(n: number, over: Partial<Row> = {}): Row {
  return {
    role: 'user',
    text: `ask ${n}`,
    created_at: stamp(n),
    task_id: n,
    msg_id: n * 10,
    starred: false,
    ...over,
  };
}

function answer(n: number, over: Partial<Row> = {}): Row {
  return {
    role: 'assistant',
    text: `reply ${n}`,
    created_at: stamp(n),
    task_id: n,
    msg_id: n * 10 + 1,
    starred: false,
    status: 'completed',
    segments: [
      { kind: 'tool', text: 'looked' },
      { kind: 'text', text: `reply ${n}` },
    ],
    ...over,
  };
}

/** A finished turn's row with no stored message, as the server fills one in. */
function unstored(row: Row, over: Partial<Row> = {}): Row {
  const { msg_id: _id, starred: _starred, ...rest } = row;
  return { ...rest, unstored: true, ...over };
}

const page = (messages: Row[], over: Partial<ChatHistory> = {}): ChatHistory => ({
  messages,
  active_task: null,
  active_tasks: [],
  event_cursor: 1000,
  deletion_cursor: 0,
  ...over,
});

/** What the wire or the store hands back: equal rows, never the same objects. */
const copy = <T>(value: T): T => structuredClone(value);

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => (resolve = res));
  return { promise, resolve };
}

async function boot() {
  vi.resetModules();
  const { getChatSession } = await import('./chat');
  return getChatSession();
}

/** Room 1 showing `saved`, then what the server's `served` made of it. */
async function overSaved(saved: Row[], served: Row[], over: Partial<ChatHistory> = {}) {
  const fetched = deferred<ChatHistory>();
  api.getRoomMessages.mockReturnValue(fetched.promise);
  db.readTranscript.mockResolvedValue({
    roomId: 1,
    roomToken: 't1',
    messages: copy(saved),
    oldestCursor: null,
    savedAt: 0,
  });
  const s = await boot();
  const running = s.init({ userId: 'alice' });
  await vi.waitFor(() => expect(get(s.messages)).toHaveLength(saved.length));
  const before = get(s.messages);
  let emitted = 0;
  const stop = s.messages.subscribe(() => emitted++);
  emitted = 0;
  fetched.resolve(page(copy(served), over));
  await running;
  stop();
  return { s, before, after: get(s.messages), emitted };
}

/** Room 1 as the server first gave it, for a reload to go over. */
async function shown(rows: Row[], over: Partial<ChatHistory> = {}) {
  api.getRoomMessages.mockResolvedValue(page(copy(rows), over));
  const s = await boot();
  await s.init({ userId: 'alice' });
  expect(get(s.messages)).toHaveLength(rows.length);
  return s;
}

async function reload(s: Awaited<ReturnType<typeof shown>>, rows: Row[]) {
  api.getRoomMessages.mockResolvedValue(page(copy(rows)));
  await s.reloadRoom();
  return get(s.messages);
}

beforeEach(() => {
  for (const bag of [api, db]) {
    Object.values(bag).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v) (v as any).mockReset();
    });
  }
  localStorage.clear();
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 60000, user_id: 'alice' });
  api.getChatRooms.mockResolvedValue({ rooms: [room(1), room(2)] });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.getTaskEvents.mockResolvedValue({ events: [] });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.setChatMessageStarred.mockResolvedValue(undefined);
  db.readTranscript.mockResolvedValue(null);
  db.readRooms.mockResolvedValue([room(1), room(2)]);
  db.readConfig.mockResolvedValue(null);
  (globalThis as any).EventSource = undefined;
});

describe('the server page over the saved copy', () => {
  it('keeps every row of an identical page, and still emits', async () => {
    const rows = [
      user(1),
      answer(1),
      // One task, two rows with no message id between them.
      unstored(user(2)),
      unstored(answer(2), { status: 'failed' }),
      { role: 'system', text: 'note', created_at: stamp(3), msg_id: 90, notif_id: 90 } as Row,
    ];
    const { s, before, after, emitted } = await overSaved(rows, rows);
    expect(after).toHaveLength(5);
    after.forEach((m, i) => expect(m).toBe(before[i]));
    // The page's scroll pin runs on this emission (ISSUE-560).
    expect(after).not.toBe(before);
    expect(emitted).toBeGreaterThan(0);
    s.teardown();
  });

  it('redraws the one row that differs, under the cid it had', async () => {
    const rows = [user(1), answer(1), user(2), answer(2)];
    const edited = [rows[0], answer(1, { starred: true }), rows[2], rows[3]];
    const { s, before, after } = await overSaved(rows, edited);
    expect(after.map((m, i) => m === before[i])).toEqual([true, false, true, true]);
    expect(after[1].cid).toBe(before[1].cid);
    expect(after[1].starred).toBe(true);
    s.teardown();
  });

  it('gives a differing row with no message id a new cid', async () => {
    const failed = unstored(answer(1), { status: 'failed', text: 'one', segments: undefined });
    const { s, before, after } = await overSaved(
      [user(1), failed],
      [user(1), { ...failed, text: 'two' }],
    );
    expect(after[0]).toBe(before[0]);
    expect(after[1].cid).not.toBe(before[1].cid);
    expect(after[1].text).toBe('two');
    s.teardown();
  });

  it('redraws once a row an older server stored with both step lists', async () => {
    const old = answer(1, { tools: ['looked'] });
    const { s, before, after } = await overSaved([user(1), old], [user(1), answer(1)]);
    expect(after[0]).toBe(before[0]);
    expect(after[1].cid).toBe(before[1].cid);
    expect(before[1].segments.map((g) => g.kind)).toEqual(['tool', 'text']);
    expect(after[1].segments.map((g) => g.kind)).toEqual(['tool', 'text']);
    const again = await reload(s, [user(1), answer(1)]);
    expect(again[1]).toBe(after[1]);
    s.teardown();
  });

  it('draws the steps of a row with `tools` and no segments', async () => {
    const bare = answer(1, { text: '', segments: [], tools: ['looked', 'wrote'] });
    const { s, after } = await overSaved([user(1), bare], [user(1), bare]);
    expect(after[1].segments.map((g) => g.kind)).toEqual(['tool', 'tool']);
    s.teardown();
  });

  it('carries a stored steer note and the row it came from', async () => {
    const steered = answer(1, {
      segments: [
        { kind: 'tool', text: 'looked' },
        { kind: 'steer', text: 'a joke too' },
        { kind: 'text', text: 'reply 1' },
      ],
    });
    const noteRow: Row = {
      role: 'user',
      text: 'a joke too',
      msg_id: 900,
      steered_task_id: 1,
      created_at: stamp(1),
    };
    const page = [user(1), noteRow, steered];
    const { s, after } = await overSaved(page, page);
    expect(after[1].steeredTaskId).toBe(1);
    expect(placeSteerNotes(after).rows).toEqual([after[0], after[2]]);
    expect(after[2].segments).toEqual([
      expect.objectContaining({ kind: 'tool' }),
      { kind: 'steer', id: 'h1', text: 'a joke too' },
      expect.objectContaining({ kind: 'text', text: 'reply 1' }),
    ]);
    s.teardown();
  });

  it('draws the finished answer over a turn saved in flight', async () => {
    // `cacheableRow` took the status off before it was stored.
    const running: Row = { role: 'assistant', text: '', task_id: 2, created_at: stamp(2) };
    const { s, before, after } = await overSaved(
      [user(1), answer(1), user(2), running],
      [user(1), answer(1), user(2), answer(2)],
    );
    expect(after.slice(0, 3).map((m, i) => m === before[i])).toEqual([true, true, true]);
    expect(after[3].cid).not.toBe(before[3].cid);
    expect(after[3].text).toBe('reply 2');
    expect(after[3].segments).toHaveLength(2);
    s.teardown();
  });

  it('follows rows that moved, arrived or went', async () => {
    const { s, before, after } = await overSaved(
      [user(1), answer(1), user(2), answer(2)],
      [user(2), answer(2), answer(1), user(3)],
    );
    expect(after.slice(0, 3)).toEqual([before[2], before[3], before[1]]);
    expect(after[0]).toBe(before[2]);
    expect(after[3].msgId).toBe(30);
    s.teardown();
  });

  it('never gives two rows one cid', async () => {
    const twice = unstored(user(1));
    const { s, after } = await overSaved([twice, twice], [twice, twice, answer(1), answer(1)]);
    expect(new Set(after.map((m) => m.cid)).size).toBe(4);
    s.teardown();
  });
});

describe('a reload over rows the client has changed', () => {
  it('takes the server star over one set here, under the same cid', async () => {
    const rows = [user(1), answer(1)];
    const s = await shown(rows);
    const before = get(s.messages);
    await s.toggleStar(before[1].cid);
    expect(get(s.messages)[1].starred).toBe(true);
    // Read by the server before the star, so it is the row this was built from.
    const after = await reload(s, rows);
    expect(after[0]).toBe(before[0]);
    expect(after[1].starred).toBe(false);
    expect(after[1].cid).toBe(before[1].cid);
    s.teardown();
  });

  it('puts back a question whose card was answered here and is still open', async () => {
    const parked = {
      role: 'system',
      text: 'May I?',
      created_at: stamp(1),
      msg_id: 90,
      notif_id: 90,
      task_id: 7,
      confirmation: true,
      answered_by_text: null,
    } as Row;
    const s = await shown([parked]);
    api.cancelChatTask.mockResolvedValue({ status: 'cancelled', outcome: 'declined' });
    await s.reject(get(s.messages)[0].cid, 7);
    expect(get(s.messages)[0].confirmation).toBe(false);
    const after = await reload(s, [parked]);
    expect(after[0].confirmation).toBe(true);
    s.teardown();
  });

  it('starts a turn still running in a new row, which the old stream cannot reach', async () => {
    const running: Row = {
      role: 'assistant',
      text: '',
      task_id: 2,
      status: 'running',
      created_at: stamp(2),
    };
    const rows = [user(2), running];
    const live = { active_tasks: [{ id: 2, status: 'running' }] };
    const old = deferred<{ events: unknown[] }>();
    api.getTaskEvents.mockReturnValueOnce(old.promise);
    const s = await shown(rows, live);
    const before = get(s.messages);
    api.getRoomMessages.mockResolvedValue(page(copy(rows), live));
    await s.reloadRoom();
    const after = get(s.messages);
    expect(after[0]).toBe(before[0]);
    expect(after[1].cid).not.toBe(before[1].cid);

    old.resolve({ events: [{ kind: 'text_delta', payload: { text: 'late' }, seq: 1 }] });
    await Promise.resolve();
    await Promise.resolve();
    expect(get(s.messages)[1].segments).toEqual([]);
    s.teardown();
  });

  it('draws a streamed answer from its stored row once', async () => {
    const running: Row = {
      role: 'assistant',
      text: '',
      task_id: 2,
      status: 'running',
      created_at: stamp(2),
    };
    api.getTaskEvents.mockResolvedValue({
      events: [
        { kind: 'text_delta', payload: { text: 'a preview' }, seq: 1 },
        { kind: 'done', payload: { stop_reason: 'completed', msg_id: 21 }, seq: 2 },
      ],
    });
    const s = await shown([user(2), running], { active_tasks: [{ id: 2, status: 'running' }] });
    await vi.waitFor(() => expect(get(s.messages)[1].streaming).toBe(false));
    const after = await reload(s, [user(2), answer(2)]);
    expect(after).toHaveLength(2);
    expect(after[1].text).toBe('reply 2');
    expect(after[1].segments.map((x) => x.kind)).toEqual(['tool', 'text']);
    s.teardown();
  });
});
