/**
 * A room this tab makes can arrive over the room stream before the answer to
 * its own request (#1649). Listed twice, its id breaks the sidebar's keyed
 * list, and the update that should have drawn a reply is lost with it. The
 * real store under the real page, since the store alone holds the reply.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, screen, fireEvent } from '@testing-library/svelte';
import { tick } from 'svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ChatRoom, User } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  chatRoomStreamUrl: vi.fn(() => '/room-stream'),
  chatStreamUrl: vi.fn(() => '/task-stream'),
});

vi.mock('$lib/offline/db', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  readRooms: vi.fn(async () => null),
  readTranscript: vi.fn(async () => null),
}));

import Page from './+page.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import { __history } from '../../../vitest-stubs/app-navigation';

const person = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: { chat: true },
} as User;

const room = (id: number, name: string) =>
  ({
    id,
    token: `t${id}`,
    name,
    archived: false,
    created_at: '',
    updated_at: '',
    origin: 'web',
    unread_count: 0,
  }) as ChatRoom;

class Stream {
  static open: Stream[] = [];
  listeners = new Map<string, (e: unknown) => void>();
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;
  constructor(public url: string) {
    Stream.open.push(this);
  }
  addEventListener(kind: string, fn: (e: unknown) => void) {
    this.listeners.set(kind, fn);
  }
  close() {}
  emit(kind: string, payload: unknown, lastEventId = '') {
    this.listeners.get(kind)?.({ data: JSON.stringify(payload), lastEventId });
  }
}

beforeEach(() => {
  localStorage.clear();
  Stream.open = [];
  __history.reset('/istota/chat/?room=t1');
  vi.stubGlobal('EventSource', Stream);
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 60000, user_id: 'alice' });
  api.chatConfigOnce.mockResolvedValue({});
  api.getChatRooms.mockResolvedValue({ rooms: [room(1, 'Room 1')] });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.getTaskEvents.mockResolvedValue({ events: [] });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.sendChatMessage.mockResolvedValue({ task_id: 7, status: 'pending' });
  api.getRoomMessages.mockResolvedValue({
    messages: [],
    active_task: null,
    active_tasks: [],
    has_more: false,
    oldest_cursor: null,
    event_cursor: 1,
    deletion_cursor: 0,
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('a room that the stream lists before its own request answers', () => {
  it('is listed once, and a reply in another room is still drawn', async () => {
    let created = (_: ChatRoom) => {};
    api.createChatRoom.mockReturnValue(new Promise<ChatRoom>((done) => (created = done)));
    render(Harness, { component: Page, user: person });
    await waitFor(() => expect(Stream.open.some((s) => s.url === '/room-stream')).toBe(true));
    const stream = Stream.open.find((s) => s.url === '/room-stream')!;

    await fireEvent.click(screen.getByRole('button', { name: 'New room' }));
    const field = screen.getByRole('textbox', { name: 'New room name' });
    await fireEvent.input(field, { target: { value: 'Plans' } });
    await fireEvent.keyDown(field, { key: 'Enter' });
    stream.emit('room', { action: 'upsert', room: room(2, 'Plans') });
    await tick();
    created(room(2, 'Plans'));
    await waitFor(() => expect(api.getRoomMessages).toHaveBeenCalledWith(2, expect.anything()));
    await tick();
    expect(screen.getAllByRole('button', { name: 'Plans' })).toHaveLength(1);

    await fireEvent.click(screen.getByRole('button', { name: 'Room 1' }));
    await tick();
    const say = { room_token: 't1', created_at: '2026-08-30T10:00:00Z', task_id: 7 };
    stream.emit('message', { ...say, role: 'user', text: 'a question', msg_id: 10 }, '10');
    stream.emit('message', { ...say, role: 'assistant', text: 'the reply', msg_id: 11 }, '11');
    await waitFor(() => expect(screen.getByText('the reply')).toBeInTheDocument());
  });
});
