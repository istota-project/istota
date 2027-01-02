import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent, screen, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get, type Writable } from 'svelte/store';
import { __history } from '../../../vitest-stubs/app-navigation';

vi.mock('$lib/stores/chat', async () => {
  const { writable } = await import('svelte/store');
  const stores: Record<string, unknown> = {
    rooms: writable([]),
    activeRoomId: writable(1),
    messages: writable([]),
    status: writable('idle'),
    loaded: writable(true),
    hasMore: writable(false),
    loadingOlder: writable(false),
    view: writable('room'),
    scrollTarget: writable(null),
    sendSettled: writable({ n: 0, token: null }),
    sendReturned: writable({ n: 0, token: null, text: '', attachments: [] }),
    outboundDrafts: writable([]),
    networkRequests: writable([]),
    settledNetworkRequests: writable([]),
    externalTurnDisplay: writable('full'),
    readOnView: writable(false),
    loadRefused: writable(false),
    offlineTranscript: writable(false),
    queuedCounts: writable({}),
  };
  const session = new Proxy(stores, {
    get: (target, key: string) => (target[key] ??= vi.fn(async () => undefined)),
    set: (target, key: string, value) => {
      target[key] = value;
      return true;
    },
  });
  return { getChatSession: () => session };
});

import { getChatSession } from '$lib/stores/chat';
import Page from './+page.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import type { ChatPane, ChatRoom, User } from '$lib/api';
import type { ChatMessage } from '$lib/stores/segments';

const viewLink = (name: string) =>
  within(screen.getByRole('navigation', { name: 'Views' })).getByRole('link', {
    name: new RegExp(`^${name}`),
  });

const person = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: true,
  features: { chat: true, admin: true },
} as User;
const rooms = [
  { id: 1, token: 'room-a', name: 'Room A' },
  { id: 2, token: 'room-b', name: 'Room B' },
].map((room) => ({
  ...room,
  origin: 'web',
  archived: false,
  created_at: '2026-01-01T12:00:00Z',
  updated_at: '2026-01-01T12:00:00Z',
  talk_token: null,
  model: null,
  effort: null,
  brain: null,
  unread: 0,
  last_activity: '2026-01-01T12:00:00Z',
})) as ChatRoom[];
const session = getChatSession() as unknown as {
  rooms: Writable<ChatRoom[]>;
  activeRoomId: Writable<number | null>;
  messages: Writable<ChatMessage[]>;
  view: Writable<'room' | ChatPane>;
  init: ReturnType<typeof vi.fn>;
  selectRoom: ReturnType<typeof vi.fn>;
  selectRoomByToken: ReturnType<typeof vi.fn>;
  selectView: ReturnType<typeof vi.fn>;
  jumpToTask: ReturnType<typeof vi.fn>;
  jumpToMsgId: ReturnType<typeof vi.fn>;
};
const renderPage = () => render(Harness, { component: Page, user: person });
const currentUrl = () => __history.entries[__history.index].url;

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise<Response>(() => {})),
  );
  __history.reset('/istota/chat/');
  session.rooms.set(rooms);
  session.activeRoomId.set(1);
  session.view.set('room');
  session.messages.set([]);
  session.init = vi.fn(async () => undefined);
  session.selectRoom = vi.fn(async (id: number) => {
    session.activeRoomId.set(id);
    session.view.set('room');
    session.messages.set([]);
  });
  session.selectRoomByToken = vi.fn(async (token: string) => {
    const room = get(session.rooms).find((r) => r.token === token);
    if (!room) return false;
    await session.selectRoom(room.id);
    return true;
  });
  session.selectView = vi.fn(async (view: ChatPane) => {
    session.view.set(view);
    session.activeRoomId.set(null);
    session.messages.set([]);
  });
  session.jumpToTask = vi.fn(async (token: string) => {
    await session.selectRoomByToken(token);
    return true;
  });
  session.jumpToMsgId = vi.fn(async () => true);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('chat selection history', () => {
  it('uses feeds count pills for visible-room totals and hides zero counts', async () => {
    session.rooms.set([
      { ...rooms[0], unread_count: 2, starred_count: 120 },
      { ...rooms[1], unread_count: 3, starred_count: 4 },
      {
        ...rooms[1],
        id: 3,
        token: 'hidden',
        email_thread: true,
        listed: false,
        unread_count: 9,
        starred_count: 9,
      },
    ]);
    const { container } = renderPage();
    const views = container.querySelector('nav[aria-label="Views"]')!;
    const unread = views.querySelectorAll('a')[1];
    const starred = views.querySelectorAll('a')[2];
    await waitFor(() => expect(starred.querySelector('.count-pill')).toHaveTextContent('99+'));
    expect(starred.querySelector('.count-pill')).toHaveClass('muted');
    expect(starred.querySelector('.count-pill')).toHaveAttribute('title', '124 starred');
    expect(unread.querySelector('.count-pill')).toHaveTextContent('5');
    expect(unread.querySelector('.count-pill')).not.toHaveClass('muted');
    session.rooms.set(rooms);
    await waitFor(() => expect(starred.querySelector('.count-pill')).toBeNull());
    expect(unread.querySelector('.count-pill')).toBeNull();
  });

  it('replaces a bare URL with the seeded room without adding an entry', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/?room=room-a'));
    expect(__history.entries).toHaveLength(1);
  });

  it('pushes sidebar rooms once and restores the previous room on Back', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    expect(currentUrl()).toBe('/istota/chat/?room=room-b');
    expect(__history.entries).toHaveLength(2);
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    expect(__history.entries).toHaveLength(2);
    session.selectRoomByToken.mockClear();
    __history.back();
    await waitFor(() => expect(session.selectRoomByToken).toHaveBeenCalledWith('room-a'));
    expect(get(session.activeRoomId)).toBe(1);
    expect(__history.entries).toHaveLength(2);
  });

  it('pushes a view and then a room with mutually exclusive params', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(viewLink('Unread'));
    expect(currentUrl()).toBe('/istota/chat/?view=unread');
    expect(get(session.view)).toBe('unread');
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    expect(currentUrl()).toBe('/istota/chat/?room=room-b');
    __history.back();
    await waitFor(() => expect(get(session.view)).toBe('unread'));
  });

  it('waits for initialization before applying the initial task deep link', async () => {
    __history.reset('/istota/chat/?room=room-b&task=5');
    let finish!: () => void;
    session.init = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    renderPage();
    await waitFor(() => expect(session.init).toHaveBeenCalled());
    expect(currentUrl()).toBe('/istota/chat/?room=room-b&task=5');
    expect(session.jumpToTask).not.toHaveBeenCalled();
    finish();
    await waitFor(() => expect(session.jumpToTask).toHaveBeenCalledWith('room-b', 5));
    expect(currentUrl()).toBe('/istota/chat/?room=room-b&task=5');
    expect(__history.entries).toHaveLength(1);
  });

  it.each(['0', '-1', '1.5', '9007199254740992', 'nope'])(
    'drops invalid task id %s while restoring the room',
    async (task) => {
      __history.reset(`/istota/chat/?room=room-b&task=${task}&view=unread`);
      session.init = vi.fn(async () => session.activeRoomId.set(2));
      renderPage();
      await waitFor(() => expect(get(session.activeRoomId)).toBe(2));
      expect(session.init).toHaveBeenCalledWith({
        userId: 'alice',
        room: 'room-b',
        view: null,
        confirmSession: expect.any(Function),
      });
      await waitFor(() => expect(currentUrl()).toContain('room=room-b'));
      expect(session.jumpToTask).not.toHaveBeenCalled();
      expect(get(session.view)).toBe('room');
    },
  );

  it('replaces a store fallback without creating navigation', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    session.rooms.set([rooms[1]]);
    session.activeRoomId.set(2);
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/?room=room-b'));
    expect(__history.entries).toHaveLength(1);
  });

  it('returns to room A after clicking a search result in room B', async () => {
    session.messages.set([
      {
        cid: 1,
        role: 'system',
        text: '',
        segments: [],
        streaming: false,
        searchResults: {
          kind: 'search_results',
          query: 'falcon',
          text: '',
          results: [
            {
              source_type: 'conversation',
              summary: 'the falcon timeline',
              date: '2026-01-01',
              room_token: 'room-b',
              room_name: 'Room B',
              task_id: 42,
              talk_message_id: null,
              talk_link: null,
            },
          ],
        },
      },
    ]);
    const searchMessage = get(session.messages)[0];
    const { container } = renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(container.querySelector('.jump-btn')!);
    expect(session.jumpToTask).toHaveBeenCalledWith('room-b', 42);
    expect(get(session.activeRoomId)).toBe(2);
    expect(currentUrl()).toBe('/istota/chat/?room=room-b&task=42');
    session.messages.set([searchMessage]);
    await waitFor(() => expect(container.querySelector('.jump-btn')).toBeTruthy());
    await fireEvent.click(container.querySelector('.jump-btn')!);
    expect(session.jumpToTask).toHaveBeenCalledTimes(2);
    expect(__history.entries).toHaveLength(2);
    __history.back();
    await waitFor(() => expect(get(session.activeRoomId)).toBe(1));
    expect(session.selectRoomByToken).toHaveBeenLastCalledWith('room-a');
    expect(currentUrl()).toBe('/istota/chat/?room=room-a');
    session.jumpToTask.mockClear();
    __history.forward();
    await waitFor(() => expect(session.jumpToTask).toHaveBeenCalledWith('room-b', 42));
    expect(get(session.activeRoomId)).toBe(2);
    expect(currentUrl()).toBe('/istota/chat/?room=room-b&task=42');
    expect(__history.entries).toHaveLength(2);
  });
  it('keeps the current URL when a saved search result names a missing room', async () => {
    session.rooms.set([rooms[0]]);
    session.messages.set([
      {
        cid: 1,
        role: 'system',
        text: '',
        segments: [],
        streaming: false,
        searchResults: {
          kind: 'search_results',
          query: 'falcon',
          text: '',
          results: [
            {
              source_type: 'conversation',
              summary: 'the falcon timeline',
              date: '2026-01-01',
              room_token: 'room-b',
              room_name: 'Room B',
              task_id: 42,
              talk_message_id: null,
              talk_link: null,
            },
          ],
        },
      },
    ]);
    const { container } = renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(container.querySelector('.jump-btn')!);
    expect(session.jumpToTask).toHaveBeenCalledWith('room-b', 42);
    expect(get(session.activeRoomId)).toBe(1);
    expect(currentUrl()).toBe('/istota/chat/?room=room-a');
    expect(__history.entries).toHaveLength(1);
  });
});

describe('what the page tells init', () => {
  it('names a room the list does not have yet, and opens nothing itself', async () => {
    __history.reset('/istota/chat/?room=room-b');
    session.rooms.set([]);
    session.activeRoomId.set(null);
    session.init = vi.fn(async () => {
      session.rooms.set(rooms);
      session.activeRoomId.set(2);
    });
    renderPage();
    await waitFor(() => expect(session.init).toHaveBeenCalled());
    expect(session.init).toHaveBeenCalledWith({
      userId: 'alice',
      room: 'room-b',
      view: null,
      confirmSession: expect.any(Function),
    });
    await tick();
    expect(session.selectRoomByToken).not.toHaveBeenCalled();
    expect(currentUrl()).toBe('/istota/chat/?room=room-b');
  });

  it.each(['unread', 'archived'] as const)(
    'names the %s view, and does not load it a second time',
    async (pane) => {
      __history.reset(`/istota/chat/?view=${pane}`);
      session.init = vi.fn(async () => {
        session.view.set(pane);
        session.activeRoomId.set(null);
      });
      renderPage();
      await waitFor(() => expect(session.init).toHaveBeenCalled());
      expect(session.init).toHaveBeenCalledWith({
        userId: 'alice',
        room: null,
        view: pane,
        confirmSession: expect.any(Function),
      });
      await tick();
      expect(session.selectView).not.toHaveBeenCalled();
      expect(currentUrl()).toBe(`/istota/chat/?view=${pane}`);
    },
  );

  it('confirms nobody from a remembered identity', async () => {
    render(Harness, { component: Page, user: person, live: false });
    await waitFor(() => expect(session.init).toHaveBeenCalled());
    expect(session.init).toHaveBeenCalledWith({
      userId: null,
      room: null,
      view: null,
      confirmSession: expect.any(Function),
    });
  });
});

describe('a room the server refused to load', () => {
  const stores = getChatSession() as unknown as Record<string, Writable<boolean>>;
  const text = "This room's messages could not be loaded.";

  afterEach(() => {
    stores.loadRefused.set(false);
    stores.loaded.set(true);
  });

  it('says so in place of the loading state, and asks again', async () => {
    const reloadRoom = vi.fn(async () => stores.loadRefused.set(false));
    (session as unknown as { reloadRoom: unknown }).reloadRoom = reloadRoom;
    stores.loaded.set(false);
    stores.loadRefused.set(true);
    renderPage();
    await waitFor(() => expect(screen.getByText(text)).toBeInTheDocument());
    expect(screen.queryByText('Loading messages…')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(reloadRoom).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(text)).toBeNull();
    expect(screen.getByText('Loading messages…')).toBeInTheDocument();
  });

  it('says so above a message waiting to be sent', async () => {
    stores.loaded.set(false);
    stores.loadRefused.set(true);
    session.messages.set([
      { cid: 1, role: 'user', text: 'later', segments: [], streaming: false },
    ] as unknown as ChatMessage[]);
    renderPage();
    await waitFor(() => expect(screen.getByText('later')).toBeInTheDocument());
    expect(screen.getByText(text)).toBeInTheDocument();
  });
});

describe('a room that is still loading', () => {
  const stores = getChatSession() as unknown as Record<string, Writable<boolean>>;
  const message = { cid: 1, role: 'user', text: 'hello', segments: [], streaming: false };

  afterEach(() => {
    stores.loaded.set(true);
    stores.offlineTranscript.set(false);
    stores.hasMore.set(false);
  });

  it('shows the placeholder, and the empty prompt only once it is answered for', async () => {
    stores.loaded.set(false);
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    expect(screen.getByText('Loading messages…')).toBeInTheDocument();
    expect(screen.queryByText(/Ask anything in/)).toBeNull();
    stores.loaded.set(true);
    await waitFor(() => expect(screen.getByText(/Ask anything in/)).toBeInTheDocument());
    expect(screen.queryByText('Loading messages…')).toBeNull();
  });

  it('shows rows as they come, and the beginning only when the server said so', async () => {
    stores.loaded.set(false);
    session.messages.set([message as unknown as ChatMessage]);
    renderPage();
    // A message sent into a room whose load is still out.
    await waitFor(() => expect(screen.getByText('hello')).toBeInTheDocument());
    expect(screen.queryByText('Beginning of conversation')).toBeNull();
    // The saved copy.
    stores.offlineTranscript.set(true);
    stores.loaded.set(true);
    await waitFor(() => expect(screen.getByText('hello')).toBeInTheDocument());
    expect(screen.queryByText('Beginning of conversation')).toBeNull();
    // The server's page, with nothing older.
    stores.offlineTranscript.set(false);
    await waitFor(() => expect(screen.getByText('Beginning of conversation')).toBeInTheDocument());
  });
});

describe('chat jump history', () => {
  it('pushes citations as message jumps and replays them on Forward', async () => {
    session.messages.set([
      {
        cid: 1,
        role: 'user',
        text: 'A follow-up',
        segments: [],
        streaming: false,
        replyTo: { msgId: 22, role: 'assistant', excerpt: 'the earlier answer' },
      },
    ]);
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByTitle('Go to the message this replies to'));
    expect(session.jumpToMsgId).toHaveBeenCalledWith('room-a', 22);
    expect(currentUrl()).toBe('/istota/chat/?room=room-a&msg=22');
    await fireEvent.click(screen.getByTitle('Go to the message this replies to'));
    expect(session.jumpToMsgId).toHaveBeenCalledTimes(2);
    expect(__history.entries).toHaveLength(2);
    __history.back();
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/?room=room-a'));
    session.jumpToMsgId.mockClear();
    __history.forward();
    await waitFor(() => expect(session.jumpToMsgId).toHaveBeenCalledWith('room-a', 22));
    expect(currentUrl()).toBe('/istota/chat/?room=room-a&msg=22');
  });

  it.each(['room chip', 'about chip'])('pushes the room opened by a %s', async (chip) => {
    const aggregate = chip === 'room chip';
    session.view.set(aggregate ? 'all' : 'room');
    session.messages.set([
      {
        cid: 1,
        role: 'user',
        text: 'A message about the trip',
        segments: [],
        streaming: false,
        ...(aggregate
          ? { roomToken: 'room-b', roomName: 'Room B' }
          : { aboutRoom: { token: 'room-b', name: 'Room B' } }),
      },
    ]);
    const { container } = renderPage();
    const initial = aggregate ? '/istota/chat/?view=all' : '/istota/chat/?room=room-a';
    await waitFor(() => expect(currentUrl()).toBe(initial));
    await fireEvent.click(container.querySelector('button.room-chip')!);
    expect(session.selectRoomByToken).toHaveBeenCalledWith('room-b');
    expect(currentUrl()).toBe('/istota/chat/?room=room-b');
    expect(__history.entries).toHaveLength(2);
    __history.back();
    await waitFor(() => expect(get(session.view)).toBe(aggregate ? 'all' : 'room'));
    expect(currentUrl()).toBe(initial);
  });

  it('restores a search cursor from the URL verbatim', async () => {
    __history.reset('/istota/chat/?room=room-b&msg=22&ts=2026-01-01+12%3A00%3A00');
    session.jumpToMsgId = vi.fn(async (token: string) => session.selectRoomByToken(token));
    renderPage();
    await waitFor(() =>
      expect(session.jumpToMsgId).toHaveBeenCalledWith('room-b', 22, {
        ts: '2026-01-01 12:00:00',
        id: 22,
      }),
    );
    expect(currentUrl()).toContain('ts=2026-01-01+12%3A00%3A00');
  });

  it('restores a citation jump from the initial URL', async () => {
    __history.reset('/istota/chat/?room=room-b&msg=22');
    session.jumpToMsgId = vi.fn(async (token: string) => session.selectRoomByToken(token));
    renderPage();
    await waitFor(() => expect(session.jumpToMsgId).toHaveBeenCalledWith('room-b', 22));
    expect(get(session.activeRoomId)).toBe(2);
    expect(currentUrl()).toBe('/istota/chat/?room=room-b&msg=22');
    expect(__history.entries).toHaveLength(1);
  });

  it('keeps history unchanged for a room link whose room disappeared', async () => {
    session.rooms.set([rooms[0]]);
    session.messages.set([
      {
        cid: 1,
        role: 'user',
        text: 'A private reply',
        segments: [],
        streaming: false,
        aboutRoom: { token: 'room-b', name: 'Room B' },
      },
    ]);
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByTitle('Open the room'));
    expect(get(session.activeRoomId)).toBe(1);
    expect(currentUrl()).toBe('/istota/chat/?room=room-a');
    expect(__history.entries).toHaveLength(1);
  });

  it('replaces Back onto a deleted room with the current room', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    session.rooms.set([rooms[1]]);
    session.selectRoomByToken.mockClear();
    __history.back();
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/?room=room-b'));
    expect(get(session.activeRoomId)).toBe(2);
    expect(session.selectRoomByToken).not.toHaveBeenCalled();
    expect(__history.index).toBe(0);
    expect(__history.entries).toHaveLength(2);
  });

  it('clears the URL when the final room disappears, including old Back entries', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    session.rooms.set([]);
    session.activeRoomId.set(null);
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/'));
    expect(__history.entries).toHaveLength(2);
    __history.back();
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/'));
    expect(__history.index).toBe(0);
    expect(get(session.activeRoomId)).toBeNull();
  });
});

describe('closing the room drawer (ISSUE-805)', () => {
  let frames: FrameRequestCallback[] = [];
  const runFrame = () => {
    const pending = frames;
    frames = [];
    for (const callback of pending) callback(0);
  };

  beforeEach(() => {
    frames = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.push(callback);
      return frames.length;
    });
    vi.stubGlobal('cancelAnimationFrame', () => {});
  });

  it('starts the slide before switching the room', async () => {
    renderPage();
    await waitFor(() => expect(currentUrl()).toContain('room=room-a'));
    await fireEvent.click(screen.getByRole('button', { name: /^Open Rooms/ }));
    await fireEvent.click(screen.getByRole('button', { name: 'Room B' }));
    expect(screen.getByRole('button', { name: /^Open Rooms/ })).toBeInTheDocument();
    expect(currentUrl()).toBe('/istota/chat/?room=room-a');
    runFrame();
    runFrame();
    await waitFor(() => expect(currentUrl()).toBe('/istota/chat/?room=room-b'));
  });
});
