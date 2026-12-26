/**
 * Coming back from an outage without a reload (ISSUE-1502).
 *
 * A connection that goes silent leaves requests that neither answer nor fail.
 * They have to end by themselves, and one that ends badly must not start the
 * recovery over: the app then never leaves the outage while the server is fine.
 *
 * The connectivity store is the real one, since the loop ran through it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ChatRoom } from '$lib/api';
import type { ChatSession } from './chat';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

vi.mock('@minot/ui/ui/persisted', () => ({
  loadSetting: vi.fn(() => null),
  saveSetting: vi.fn(),
}));

const room = (id: number): ChatRoom => ({
  id,
  token: `t${id}`,
  name: `Room ${id}`,
  archived: false,
  created_at: '',
  updated_at: '',
  origin: 'web',
  unread_count: 0,
});

class FakeEventSource {
  static opened: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;
  closed = false;
  constructor(public url: string) {
    FakeEventSource.opened.push(this);
  }
  addEventListener() {}
  close() {
    this.closed = true;
  }
}

let session: ChatSession | null = null;
let connectivity: typeof import('./connectivity');

async function start() {
  vi.resetModules();
  connectivity = await import('./connectivity');
  session = (await import('./chat')).getChatSession();
  await session.init();
  await vi.advanceTimersByTimeAsync(0);
}

/** Only a recovery asks for one event; a poll asks for the page. */
const recoveries = () => api.getRoomEvents.mock.calls.filter((call) => call[1] === 1).length;
const polls = () => api.getRoomEvents.mock.calls.filter((call) => call[1] === 0);

beforeEach(() => {
  vi.useFakeTimers();
  Object.values(api).forEach((v) => {
    if (typeof v === 'function' && 'mockReset' in v) (v as any).mockReset();
  });
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 1000 });
  api.getChatRooms.mockResolvedValue({ rooms: [room(1)] });
  api.getRoomMessages.mockResolvedValue({ messages: [], active_task: null, active_tasks: [] });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 5, gap: false });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.listOutboundDrafts.mockResolvedValue({ drafts: [] });
  api.listNetworkRequests.mockResolvedValue({ network_requests: [] });
  api.chatRoomStreamUrl.mockReturnValue('/stream');
  FakeEventSource.opened = [];
  (globalThis as any).EventSource = undefined;
});

afterEach(() => {
  session?.teardown();
  session = null;
  (globalThis as any).EventSource = undefined;
  vi.useRealTimers();
});

describe('requests a dead connection leaves hanging', () => {
  it('asks for events once at a time, and gives up on an answer that does not come', async () => {
    await start();
    api.getRoomEvents.mockClear();
    api.getRoomEvents.mockReturnValue(new Promise(() => {}));
    await vi.advanceTimersByTimeAsync(10_000);
    expect(polls()).toHaveLength(1);
    expect(polls()[0][2]).toBeGreaterThan(0);
  });

  it('asks for a running task’s events once at a time', async () => {
    const turn = { created_at: '2026-07-26T10:00:00Z', task_id: 77, status: 'running' };
    api.getRoomMessages.mockResolvedValue({
      messages: [
        { ...turn, role: 'user', text: 'long task', msg_id: 10 },
        { ...turn, role: 'assistant', text: '', msg_id: 11 },
      ],
      active_task: { id: 77, status: 'running' },
      active_tasks: [{ id: 77, status: 'running' }],
    });
    api.getTaskEvents.mockReturnValue(new Promise(() => {}));
    await start();
    await vi.advanceTimersByTimeAsync(9_000);
    expect(api.getTaskEvents).toHaveBeenCalledTimes(1);
  });

  it('puts a limit on every read it loads the page with or repeats', async () => {
    await start();
    await vi.advanceTimersByTimeAsync(31_000);
    for (const [timeout] of api.getChatConfig.mock.calls) expect(timeout).toBeGreaterThan(0);
    expect(api.getChatRooms.mock.calls.length).toBeGreaterThan(1);
    for (const [timeout] of api.getChatRooms.mock.calls) expect(timeout).toBeGreaterThan(0);
    for (const [, opts] of api.getRoomMessages.mock.calls) {
      expect(opts?.timeoutMs).toBeGreaterThan(0);
    }
    for (const call of api.getRoomEvents.mock.calls) expect(call[2]).toBeGreaterThan(0);
  });
});

describe('the recovery when the connection returns', () => {
  it('runs at once, then no more than once in ten seconds however often it returns', async () => {
    await start();
    const before = recoveries();
    for (let i = 0; i < 20; i++) {
      connectivity.noteTransport(false, 'unreachable');
      await vi.advanceTimersByTimeAsync(200);
      connectivity.noteTransport(true);
      await vi.advanceTimersByTimeAsync(200);
      if (i === 0) expect(recoveries() - before).toBe(1);
    }
    expect(recoveries() - before).toBe(1);
    // The later returns are still owed one: the last drop may have lost rows.
    await vi.advanceTimersByTimeAsync(10_000);
    expect(recoveries() - before).toBe(2);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(recoveries() - before).toBe(2);
  });

  it('opens the event stream again, since one that went silent reports no error', async () => {
    (globalThis as any).EventSource = FakeEventSource;
    await start();
    expect(FakeEventSource.opened).toHaveLength(1);
    FakeEventSource.opened[0].onopen?.();

    connectivity.noteTransport(false, 'timeout');
    connectivity.noteTransport(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(FakeEventSource.opened[0].closed).toBe(true);
    expect(FakeEventSource.opened).toHaveLength(2);
  });

  it('waits after a recovery whose own read timed out, rather than starting over', async () => {
    await start();
    const before = recoveries();
    api.getChatRooms.mockImplementation(
      () =>
        new Promise((_, reject) =>
          setTimeout(() => {
            connectivity.noteTransport(false, 'timeout');
            reject(new Error('timeout'));
            // The probe answers a second later: the server is reachable.
            setTimeout(() => connectivity.noteTransport(true), 1000);
          }, 15_000),
        ),
    );
    connectivity.noteTransport(false, 'unreachable');
    connectivity.noteTransport(true);
    await vi.advanceTimersByTimeAsync(120_000);
    // 25s apart, not the 16s the timeout alone would give.
    expect(recoveries() - before).toBeLessThanOrEqual(5);
  });

  it('sends what is waiting at once, even when the reload has to wait', async () => {
    api.sendChatMessage.mockResolvedValue({ ok: true, status: 200, task_id: 43 });
    await start();
    connectivity.noteTransport(false, 'unreachable');
    connectivity.noteTransport(true);
    await vi.advanceTimersByTimeAsync(100);
    const before = recoveries();

    connectivity.noteTransport(false, 'unreachable');
    await session!.send('written in a gap');
    expect(api.sendChatMessage).not.toHaveBeenCalled();
    connectivity.noteTransport(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.sendChatMessage).toHaveBeenCalledTimes(1);
    expect(recoveries()).toBe(before);
  });

  it('asks for events at once, past a request the gap left hanging', async () => {
    await start();
    api.getRoomEvents.mockImplementation((_since: number, limit: number) =>
      limit === 1 ? Promise.resolve({ events: [], cursor: 5, gap: false }) : new Promise(() => {}),
    );
    await vi.advanceTimersByTimeAsync(2000);
    const before = polls().length;
    connectivity.noteTransport(false, 'timeout');
    connectivity.noteTransport(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(polls().length).toBe(before + 1);
  });

  it('forgets a recovery still owed when the page is left', async () => {
    await start();
    for (let i = 0; i < 2; i++) {
      connectivity.noteTransport(false, 'unreachable');
      connectivity.noteTransport(true);
      await vi.advanceTimersByTimeAsync(100);
    }
    const before = recoveries();
    session?.teardown();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(recoveries()).toBe(before);
  });
});
