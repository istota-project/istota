/**
 * Approving a parked question keeps the turn above it (ISSUE-592).
 *
 * `confirm` used to empty the message before the re-run streamed, so the
 * approved answer read as a fresh reply to the original request, with the work
 * and the question that led to it gone.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { get } from 'svelte/store';
import type { ChatRoom } from '$lib/api';
import { placeSteerNotes } from './segments';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

vi.mock('@minot/ui/ui/persisted', () => ({
  loadSetting: vi.fn(() => null),
  saveSetting: vi.fn(),
}));

function room(id: number): ChatRoom {
  return {
    id,
    token: `t${id}`,
    name: `Room ${id}`,
    archived: false,
    created_at: '',
    updated_at: '',
    origin: 'web',
    unread_count: 0,
  };
}

async function freshSession() {
  vi.resetModules();
  const mod = await import('./chat');
  return mod.getChatSession();
}

type Ev = { seq: number; kind: string; payload: Record<string, unknown> };

// The task's event log as the server holds it, served `seq > since` the way
// the snapshot endpoint does.
let log: Ev[] = [];

describe('chat store — approving a confirmation', () => {
  beforeEach(() => {
    Object.values(api).forEach((v) => {
      if (typeof v === 'function' && 'mockReset' in v)
        (v as unknown as { mockReset(): void }).mockReset();
    });
    api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 20 });
    api.getChatRooms.mockResolvedValue({ rooms: [room(1)] });
    api.getRoomMessages.mockResolvedValue({ messages: [], active_task: null, active_tasks: [] });
    api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
    api.getTaskEvents.mockImplementation(async (_id: number, since: number) => ({
      events: log.filter((e) => e.seq > since),
      next_seq: 0,
    }));
    api.confirmChatTask.mockResolvedValue({ status: 'ok', outcome: 'approved' });
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('keeps the work and the question, and streams the re-run below them', async () => {
    const s = await freshSession();
    await s.init();
    log = [
      { seq: 1, kind: 'task_started', payload: {} },
      { seq: 2, kind: 'tool_start', payload: { tool_call_id: 'a', description: 'list' } },
      { seq: 3, kind: 'text_delta', payload: { text: 'May I delete it?' } },
      { seq: 4, kind: 'confirmation', payload: { prompt: 'May I delete it?' } },
      { seq: 5, kind: 'done', payload: {} },
    ];
    api.sendChatMessage.mockResolvedValue({ ok: true, task_id: 42 });
    await s.send('clean up');

    const turn = () => get(s.messages).find((m) => m.role === 'assistant' && m.taskId === 42)!;
    await vi.waitFor(() => expect(turn().confirmation).toBe(true));

    // What approve leaves: the question relabelled in place, `done` gone, and
    // the re-run taking the freed seq.
    log = [
      ...log.slice(0, 3),
      { seq: 4, kind: 'confirmed', payload: { prompt: 'May I delete it?' } },
      { seq: 5, kind: 'task_started', payload: {} },
      { seq: 6, kind: 'result', payload: { text: 'Deleted.' } },
      { seq: 7, kind: 'done', payload: {} },
    ];
    await s.confirm(turn().cid, 42);
    await vi.waitFor(() => expect(turn().streaming).toBe(false));

    const m = turn();
    expect(m.confirmation).toBe(false);
    expect(m.segments.map((x) => x.kind)).toEqual(['tool', 'gate', 'text']);
    expect(m.segments[1]).toMatchObject({ text: 'May I delete it?', outcome: 'approved' });
    expect(m.text).toBe('Deleted.');
    // The reopened stream asked from past the question, not from the start.
    const sinces = api.getTaskEvents.mock.calls.map((c: unknown[]) => c[1]);
    expect(sinces).toContain(4);
    s.teardown();
  });

  type Session = Awaited<ReturnType<typeof freshSession>>;
  const turnOf = (s: Session) =>
    get(s.messages).find((m) => m.role === 'assistant' && m.taskId === 42)!;
  const gateOf = (s: Session) => turnOf(s).segments.find((x) => x.kind === 'gate')!;

  async function parkedLive() {
    const s = await freshSession();
    await s.init();
    log = [
      { seq: 1, kind: 'task_started', payload: {} },
      { seq: 2, kind: 'tool_start', payload: { tool_call_id: 'a', description: 'list' } },
      {
        seq: 3,
        kind: 'confirmation',
        payload: { prompt: 'May I delete it?', approval_action: 'Delete it' },
      },
      { seq: 4, kind: 'done', payload: {} },
    ];
    api.sendChatMessage.mockResolvedValue({ ok: true, task_id: 42 });
    await s.send('clean up');
    await vi.waitFor(() => expect(turnOf(s).confirmation).toBe(true));
    return s;
  }

  it('declining keeps the question and records the choice', async () => {
    const s = await parkedLive();
    api.cancelChatTask.mockResolvedValue({ status: 'cancelled', outcome: 'declined' });
    await s.reject(turnOf(s).cid, 42);

    expect(turnOf(s)).toMatchObject({ confirmation: false, status: 'cancelled' });
    expect(turnOf(s).segments.map((x) => x.kind)).toEqual(['tool', 'gate']);
    expect(gateOf(s)).toMatchObject({
      text: 'May I delete it?',
      action: 'Delete it',
      outcome: 'declined',
      answeredAt: expect.any(String),
    });
    s.teardown();
  });

  it('a decline the server never took leaves the question open', async () => {
    const s = await parkedLive();
    api.cancelChatTask.mockRejectedValue(new Error('offline'));
    await s.reject(turnOf(s).cid, 42);

    expect(turnOf(s).confirmation).toBe(true);
    expect((gateOf(s) as { outcome?: string }).outcome).toBeUndefined();
    s.teardown();
  });

  it('a card that outlived its question says how it really closed', async () => {
    const s = await parkedLive();
    api.cancelChatTask.mockResolvedValue({
      status: 'cancelled',
      outcome: 'expired',
      answered_at: '2026-10-04T10:00:00Z',
    });
    await s.reject(turnOf(s).cid, 42);
    expect(gateOf(s)).toMatchObject({ outcome: 'expired', answeredAt: '2026-10-04T10:00:00Z' });
    s.teardown();
  });

  it('an answer the server names no outcome for claims nothing', async () => {
    const s = await parkedLive();
    api.cancelChatTask.mockResolvedValue({ status: 'completed' });
    await s.reject(turnOf(s).cid, 42);
    expect((gateOf(s) as { outcome?: string }).outcome).toBeUndefined();
    s.teardown();
  });

  it('an approval refused because the question closed settles the card', async () => {
    const s = await parkedLive();
    api.confirmChatTask.mockRejectedValue(
      Object.assign(new Error('The room was switched off.'), {
        status: 409,
        body: { detail: 'The room was switched off.', outcome: 'closed' },
      }),
    );
    await s.confirm(turnOf(s).cid, 42);
    expect(turnOf(s)).toMatchObject({ confirmation: false, status: 'cancelled' });
    expect(gateOf(s)).toMatchObject({ outcome: 'closed' });
    s.teardown();
  });

  it('a task already sent streams behind an open question, and its own replaces it', async () => {
    const asks = (prompt: string, extra = {}) => [
      { seq: 1, kind: 'confirmation', payload: { prompt, ...extra } },
      { seq: 2, kind: 'done', payload: {} },
    ];
    const logs: Record<number, Ev[]> = { 42: asks('May I delete it?'), 43: [] };
    api.getTaskEvents.mockImplementation(async (id: number, since: number) => ({
      events: logs[id].filter((e) => e.seq > since),
      next_seq: 0,
    }));
    const slot = (task_id: number) => ({ role: 'assistant', text: '', task_id });
    api.getRoomMessages.mockResolvedValue({
      messages: [
        { ...slot(42), status: 'running' },
        { ...slot(43), status: 'pending' },
      ],
      active_task: { id: 42, status: 'running' },
      active_tasks: [
        { id: 42, status: 'running' },
        { id: 43, status: 'pending' },
      ],
    });
    const s = await freshSession();
    await s.init();
    await vi.waitFor(() =>
      expect(api.getTaskEvents.mock.calls.some((c: unknown[]) => c[0] === 43)).toBe(true),
    );
    expect(turnOf(s).confirmation).toBe(true);

    logs[43] = asks('May I delete both?', { superseded_tasks: [42] });
    await vi.waitFor(() => expect(gateOf(s)).toMatchObject({ outcome: 'superseded' }));
    expect(turnOf(s).confirmation).toBe(false);
    const second = get(s.messages).find((m) => m.taskId === 43)!;
    expect(second.confirmation).toBe(true);
    s.teardown();
  });

  it.each(['approved', 'declined'] as const)('a typed answer settles it: %s', async (outcome) => {
    const s = await parkedLive();
    api.sendChatMessage.mockResolvedValue({
      ok: true,
      task_id: null,
      inline_result: 'ok',
      command_data: {
        kind: 'confirmation_answered',
        user_msg_id: 71,
        system_msg_id: 72,
        task_id: 42,
        outcome,
      },
    });
    await s.send(outcome === 'approved' ? 'yes' : 'no');
    await vi.waitFor(() => expect(gateOf(s)).toMatchObject({ outcome }));
    expect(turnOf(s).confirmation).toBe(false);
    s.teardown();
  });

  it('a newer message leaves the question it replaced marked as unanswered', async () => {
    const s = await parkedLive();
    api.sendChatMessage.mockResolvedValue({ ok: true, task_id: 43, superseded_tasks: [42] });
    await s.send('something else');
    await vi.waitFor(() => expect(gateOf(s)).toMatchObject({ outcome: 'superseded' }));
    expect(turnOf(s).confirmation).toBe(false);
    s.teardown();
  });

  it('an answer from the bell settles the question on screen', async () => {
    const s = await parkedLive();
    const { runAction } = await import('./notifications');
    api.runNotificationAction.mockResolvedValue({ status: 'cancelled', outcome: 'declined' });
    api.listNotifications.mockResolvedValue({ notifications: [], total_open: 0 });
    api.getNotificationCounts.mockResolvedValue({ open: 0, actionable: 0 });
    await runAction(5, {
      id: 'discard',
      label: 'Discard',
      kind: 'danger',
      method: 'POST',
      endpoint: '/chat/tasks/42/cancel',
      href: null,
    });
    expect(gateOf(s)).toMatchObject({ outcome: 'declined' });
    s.teardown();
  });

  it('a steer after approval shows below the question, waiting and then read (ISSUE-1541)', async () => {
    api.fetchChatCommands.mockResolvedValue({
      commands: [{ name: 'steer', help: 'Send a note into the running task' }],
      model_aliases: [],
    });
    const s = await parkedLive();
    const drawn = () =>
      placeSteerNotes(get(s.messages)).rows.map((m) =>
        m.role === 'assistant' ? m.segments.map((x) => x.kind) : m.text,
      );
    log = [
      ...log.slice(0, 2),
      { seq: 3, kind: 'confirmed', payload: { prompt: 'May I delete it?' } },
      { seq: 4, kind: 'task_started', payload: {} },
      { seq: 5, kind: 'tool_start', payload: { tool_call_id: 'b', description: 'delete' } },
    ];
    await s.confirm(turnOf(s).cid, 42);
    await vi.waitFor(() => expect(turnOf(s).segments).toHaveLength(3));
    api.sendChatMessage.mockResolvedValue({
      ok: true,
      task_id: null,
      inline_result: 'Steering task #42',
      command_data: { kind: 'steer_recorded', task_id: 42, user_msg_id: 90, body: 'copy Dana' },
    });
    await s.send('!steer copy Dana');
    expect(drawn()).toEqual([
      'clean up',
      ['tool', 'gate', 'tool'],
      'copy Dana',
      'Steering task #42',
    ]);

    log = [
      ...log,
      { seq: 6, kind: 'steer', payload: { text: 'copy Dana' } },
      { seq: 7, kind: 'result', payload: { text: 'Deleted.' } },
      { seq: 8, kind: 'done', payload: {} },
    ];
    await vi.waitFor(() => expect(turnOf(s).streaming).toBe(false));
    expect(drawn()).toEqual(['clean up', ['tool', 'gate', 'tool', 'steer', 'text']]);
    s.teardown();
  });

  it('a turn drawn from history stays on screen until its replay starts', async () => {
    api.getRoomMessages.mockResolvedValue({
      messages: [
        {
          role: 'assistant',
          text: 'May I delete it?',
          task_id: 42,
          status: 'pending_confirmation',
          confirmation: true,
          created_at: '2026-10-04T10:00:00Z',
          segments: [
            { kind: 'tool', text: 'list' },
            { kind: 'gate', text: 'May I delete it?', action: 'Delete it' },
          ],
        },
      ],
      active_task: null,
      active_tasks: [],
    });
    const s = await freshSession();
    await s.init();
    await vi.waitFor(() => expect(turnOf(s)?.confirmation).toBe(true));

    log = [];
    await s.confirm(turnOf(s).cid, 42);
    expect(turnOf(s).segments.map((x) => x.kind)).toEqual(['tool', 'gate']);
    expect(gateOf(s)).toMatchObject({ outcome: 'approved' });

    log = [
      { seq: 1, kind: 'tool_start', payload: { tool_call_id: 'a', description: 'list' } },
      {
        seq: 2,
        kind: 'confirmed',
        payload: { prompt: 'May I delete it?', approval_action: 'Delete it' },
      },
      { seq: 3, kind: 'result', payload: { text: 'Deleted.' } },
      { seq: 4, kind: 'done', payload: {} },
    ];
    await vi.waitFor(() => expect(turnOf(s).streaming).toBe(false));
    expect(turnOf(s).segments.map((x) => x.kind)).toEqual(['tool', 'gate', 'text']);
    expect(gateOf(s)).toMatchObject({ action: 'Delete it', outcome: 'approved' });
    s.teardown();
  });
});
