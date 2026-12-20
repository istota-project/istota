/**
 * A scheduled job's declared network requests in the chat store (#1336).
 *
 * The same rules as held drafts: the server sends the whole set, so a set that
 * shrinks is how a decision taken elsewhere reaches this tab, and a read the
 * server could not make must leave the cards alone rather than clear them.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatRoom, NetworkRequest } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  chatRoomStreamUrl: vi.fn(() => '/stream'),
  chatStreamUrl: vi.fn(() => '/task-stream'),
});

vi.mock('@minot/ui/ui/persisted', () => ({
  loadSetting: vi.fn(() => null),
  saveSetting: vi.fn(),
}));

const room: ChatRoom = {
  id: 1,
  token: 't1',
  name: 'general',
  archived: false,
  created_at: '',
  updated_at: '',
  origin: 'web',
  unread_count: 0,
};

function item(over: Partial<NetworkRequest> = {}): NetworkRequest {
  return {
    task_id: 7,
    room_token: 't1',
    subject: 'cron:release-watch',
    name: 'release-watch',
    job_id: 34,
    cron: '0 9 * * 1',
    next_run_at: null,
    network: {
      subject: 'cron:release-watch',
      kind: 'cron',
      label: 'Scheduled job: release-watch',
      state: 'limited',
      by_default: null,
      hosts: [],
      skills: [],
      approvals: [],
      job: null,
      waiting_on: [],
      refused: [{ entry: 'github.com', hits: 1, last_seen: '', origin: 'declared' }],
    },
    ...over,
  };
}

async function freshSession() {
  vi.resetModules();
  const mod = await import('./chat');
  return mod.getChatSession();
}

type Listener = (e: { data: string; lastEventId: string }) => void;

/** Just enough of an EventSource to deliver one named frame. */
function installFakeEventSource() {
  const ref: { current: { emit: (kind: string, payload: unknown) => void } | null } = {
    current: null,
  };
  class FakeEventSource {
    listeners = new Map<string, Listener[]>();
    onerror: (() => void) | null = null;
    onopen: (() => void) | null = null;
    readyState: number | undefined = undefined;
    constructor() {
      ref.current = this;
    }
    addEventListener(kind: string, fn: Listener) {
      this.listeners.set(kind, [...(this.listeners.get(kind) ?? []), fn]);
    }
    close() {}
    emit(kind: string, payload: unknown) {
      for (const fn of this.listeners.get(kind) ?? []) {
        fn({ data: JSON.stringify(payload), lastEventId: '' });
      }
    }
  }
  (globalThis as unknown as { EventSource: unknown }).EventSource = FakeEventSource;
  return ref;
}

describe('chat store — what this tab decided (review of #1336)', () => {
  it('merges decisions for one job under its task', async () => {
    const session = await freshSession();
    session.recordNetworkRequestDecision(item(), 'approved', ['github.com']);
    session.recordNetworkRequestDecision(item(), 'denied', ['pypi.org']);
    session.recordNetworkRequestDecision(item(), 'approved', ['github.com']);
    const settled = get(session.settledNetworkRequests);
    expect(settled).toHaveLength(1);
    expect(settled[0]).toMatchObject({
      task_id: 7,
      subject: 'cron:release-watch',
      name: 'release-watch',
      job_id: 34,
      approved: ['github.com'],
      denied: ['pypi.org'],
    });
  });
});

describe('chat store — declared network requests', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    Object.values(api).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v)
        (v as unknown as { mockReset(): void }).mockReset();
    });
    api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 1500 });
    api.getChatRooms.mockResolvedValue({ rooms: [room] });
    api.getRoomMessages.mockResolvedValue({ messages: [], active_task: null, active_tasks: [] });
    api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
    api.chatRoomStreamUrl.mockReturnValue('/stream');
    api.chatStreamUrl.mockReturnValue('/task-stream');
    api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
    api.getTaskEvents.mockResolvedValue({ events: [] });
    api.listOutboundDrafts.mockResolvedValue({ drafts: [] });
    api.listNetworkRequests.mockResolvedValue({ network_requests: [] });
    (globalThis as unknown as { EventSource: unknown }).EventSource = undefined;
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads the set on entry', async () => {
    // The stream frame is diffed against a baseline seeded empty, so a set that
    // has not changed since the tab opened sends no frame at all.
    api.listNetworkRequests.mockResolvedValue({ network_requests: [item()] });
    const s = await freshSession();
    await s.init();
    await vi.advanceTimersByTimeAsync(0);
    expect(get(s.networkRequests).map((r) => r.task_id)).toEqual([7]);
    s.teardown();
  });

  it('keeps the cards when a refresh fails', async () => {
    api.listNetworkRequests.mockResolvedValue({ network_requests: [item()] });
    const s = await freshSession();
    await s.init();
    await vi.advanceTimersByTimeAsync(0);
    api.listNetworkRequests.mockRejectedValue(new Error('offline'));
    await s.refreshNetworkRequests();
    expect(get(s.networkRequests)).toHaveLength(1);
    s.teardown();
  });

  it('replaces the whole set, so a decision taken elsewhere takes the card down', async () => {
    api.listNetworkRequests.mockResolvedValue({ network_requests: [item()] });
    const s = await freshSession();
    await s.init();
    await vi.advanceTimersByTimeAsync(0);
    s.applyNetworkRequestsSnapshot([item({ task_id: 8 })]);
    expect(get(s.networkRequests).map((r) => r.task_id)).toEqual([8]);
    s.applyNetworkRequestsSnapshot([]);
    expect(get(s.networkRequests)).toHaveLength(0);
    s.teardown();
  });

  it('ignores a snapshot the server could not read', async () => {
    api.listNetworkRequests.mockResolvedValue({ network_requests: [item()] });
    const s = await freshSession();
    await s.init();
    await vi.advanceTimersByTimeAsync(0);
    s.applyNetworkRequestsSnapshot([], true);
    s.applyNetworkRequestsSnapshot(undefined);
    expect(get(s.networkRequests)).toHaveLength(1);
    s.teardown();
  });

  it('applies the polling answer, and leaves the cards on an unavailable one', async () => {
    const s = await freshSession();
    await s.init();
    api.getRoomEvents.mockResolvedValueOnce({
      events: [],
      cursor: 0,
      gap: false,
      network_requests: [item()],
    });
    api.getRoomEvents.mockResolvedValue({
      events: [],
      cursor: 0,
      gap: false,
      network_requests: [],
      network_requests_unavailable: true,
    });
    await vi.advanceTimersByTimeAsync(2000);
    expect(get(s.networkRequests).map((r) => r.task_id)).toEqual([7]);
    await vi.advanceTimersByTimeAsync(2000);
    expect(get(s.networkRequests)).toHaveLength(1);
    s.teardown();
  });

  it('applies the stream frame', async () => {
    const es = installFakeEventSource();
    const s = await freshSession();
    await s.init();
    await vi.advanceTimersByTimeAsync(0);
    es.current!.emit('network_requests', { network_requests: [item({ task_id: 9 })] });
    expect(get(s.networkRequests).map((r) => r.task_id)).toEqual([9]);
    es.current!.emit('network_requests', { network_requests: [] });
    expect(get(s.networkRequests)).toHaveLength(0);
    s.teardown();
  });
});
