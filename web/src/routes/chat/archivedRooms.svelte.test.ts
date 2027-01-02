/**
 * Archived rooms on the chat page: the pane that lists them, the notice where
 * an open one has its composer, Archive in a room's menu with its Undo, and
 * the page with no room left to open.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent, screen, within } from '@testing-library/svelte';
import { get } from 'svelte/store';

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
  });
  return { getChatSession: () => session };
});

import { getChatSession } from '$lib/stores/chat';
import { formatDate } from '@minot/ui/dateFormat';
import { clearNotices, currentNotice, notices } from '@minot/ui/stores/notices';
import Page from './+page.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import type { User } from '$lib/api';

const person: User = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: {
    chat: true,
    feeds: false,
    location: false,
    money: false,
    health: false,
    briefings: false,
    google_workspace: false,
    google_workspace_enabled: false,
    admin: false,
  },
};

type Session = Record<string, { set: (v: unknown) => void }> & {
  setRoomArchived: ReturnType<typeof vi.fn>;
  selectRoomByToken: ReturnType<typeof vi.fn>;
  selectView: ReturnType<typeof vi.fn>;
};
const session = () => getChatSession() as unknown as Session;

const room = (id: number, over: Record<string, unknown> = {}) => ({
  id,
  token: `web-${id}`,
  name: `Room ${id}`,
  origin: 'web',
  talk_token: null,
  archived: false,
  unread_count: 0,
  last_activity: new Date(Date.UTC(2026, 9, 4, 12, 0, 60 - id)).toISOString(),
  ...over,
});

const renderPage = () => render(Harness, { component: Page, user: person });
const composer = () => document.querySelector('.composer-dock textarea');
const notice = () => document.querySelector<HTMLElement>('.composer-dock .readonly-notice');
const pane = () => screen.getByRole('region', { name: 'Archived rooms' });
const rows = () => within(pane()).getAllByRole('listitem');
const archivedEntry = () =>
  within(screen.getByRole('navigation', { name: 'Views' })).getByRole('link', {
    name: /^Archived/,
  });

/** Pick an entry of a row's menu. */
async function pick(row: HTMLElement, label: string) {
  await fireEvent.click(within(row).getByRole('button', { name: 'Room actions' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: label }));
}

const sidebarRow = (name: string) =>
  [...document.querySelectorAll<HTMLElement>('.room-list-main .room-row')].find(
    (row) => row.querySelector('.room-name')?.textContent?.trim() === name,
  )!;

beforeEach(() => {
  localStorage.clear();
  clearNotices();
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise<Response>(() => {})),
  );
  const s = session();
  s.view.set('room');
  s.activeRoomId.set(1);
  s.messages.set([]);
  s.setRoomArchived.mockReset().mockResolvedValue(true);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the Archived pane', () => {
  beforeEach(() => {
    session().view.set('archived');
    session().activeRoomId.set(null);
  });

  it('lists the archived rooms alone, the one archived last first', async () => {
    const year = new Date().getFullYear();
    session().rooms.set([
      room(1),
      room(2, { name: 'Kitchen plans', archived: true, archived_at: `${year}-01-03T12:00:00Z` }),
      room(3, {
        name: 'Trip',
        origin: 'talk',
        archived: true,
        archived_at: `${year}-02-04T12:00:00Z`,
      }),
      room(4, { name: 'Old', archived: true, archived_at: '2019-05-06T12:00:00Z' }),
      room(5, { name: 'Undated', archived: true, archived_at: 'nonsense' }),
    ]);
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(4));
    const byName = (name: string) => rows().find((row) => row.textContent?.includes(name))!;
    const order = ['Trip', 'Kitchen plans', 'Old'].map((name) => rows().indexOf(byName(name)));
    expect(order).toEqual([...order].sort());

    expect(byName('Trip').querySelector('.room-origin')).toHaveClass('talk');
    const day = (iso: string, withYear = false) =>
      formatDate(iso, {
        day: 'numeric',
        month: 'short',
        ...(withYear && { year: 'numeric' }),
      });
    expect(byName('Kitchen plans')).toHaveTextContent(`Archived ${day(`${year}-01-03T12:00:00Z`)}`);
    expect(byName('Kitchen plans')).not.toHaveTextContent(String(year));
    expect(byName('Old')).toHaveTextContent(`Archived ${day('2019-05-06T12:00:00Z', true)}`);
    // A date that cannot be read is left out, not shown raw.
    expect(byName('Undated')).not.toHaveTextContent(/Archived|nonsense/);

    expect(document.querySelector('[role="log"]')).toBeNull();
    expect(composer()).toBeNull();
    expect(archivedEntry()).toHaveAttribute('aria-current', 'page');
    expect(archivedEntry().querySelector('[title="4 archived"]')).toBeTruthy();
  });

  it('opens a room from its row, and unarchives one from its button or its menu', async () => {
    session().rooms.set([room(1), room(2, { name: 'Kitchen plans', archived: true })]);
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(1));
    await fireEvent.click(screen.getByRole('button', { name: 'Unarchive Kitchen plans' }));
    expect(session().setRoomArchived).toHaveBeenLastCalledWith(2, false);
    session().setRoomArchived.mockClear();
    await pick(rows()[0], 'Unarchive');
    expect(session().setRoomArchived).toHaveBeenLastCalledWith(2, false);
    expect(get(notices)).toEqual([]);

    session().selectRoomByToken.mockClear();
    await fireEvent.click(within(rows()[0]).getByRole('button', { name: /^(Web room )?Kitchen/ }));
    await waitFor(() => expect(session().selectRoomByToken).toHaveBeenCalledWith('web-2'));
  });

  it('says how a room gets here when there is none', async () => {
    session().rooms.set([room(1)]);
    renderPage();
    expect(await screen.findByText('No archived rooms')).toBeInTheDocument();
    expect(screen.getByText(/^Archive a room from its menu\. It stays here/)).toBeInTheDocument();
  });

  it('is opened from the sidebar, which a phone closes as for the other views', async () => {
    session().view.set('room');
    session().activeRoomId.set(1);
    session().rooms.set([room(1)]);
    session().selectView.mockClear();
    renderPage();
    await fireEvent.click(await screen.findByRole('button', { name: /^Open Rooms/ }));
    expect(document.querySelector('.sidebar')).toHaveClass('open');
    await fireEvent.click(archivedEntry());
    await waitFor(() => expect(session().selectView).toHaveBeenCalledWith('archived'));
    expect(document.querySelector('.sidebar')).not.toHaveClass('open');
  });
});

describe('an open archived room', () => {
  const turn = (over: Record<string, unknown>) => ({
    role: 'assistant',
    text: '',
    segments: [],
    streaming: false,
    ...over,
  });

  it('has the notice and Unarchive where the composer is, whatever else the room is', async () => {
    session().rooms.set([
      room(1, { archived: true, origin: 'sms', phone_surface: 'sms', read_only: true }),
      room(2),
    ]);
    renderPage();
    await waitFor(() => expect(notice()).toBeTruthy());
    expect(notice()!.textContent?.replace(/\s+/g, ' ').trim()).toBe(
      'This room is archived. Unarchive',
    );
    expect(composer()).toBeNull();
    expect(archivedEntry()).toHaveAttribute('aria-current', 'page');
    await fireEvent.click(within(notice()!).getByRole('button', { name: 'Unarchive' }));
    expect(session().setRoomArchived).toHaveBeenCalledWith(1, false);

    session().rooms.set([room(1), room(2)]);
    await waitFor(() => expect(composer()).toBeTruthy());
    expect(notice()).toBeNull();
    expect(archivedEntry()).not.toHaveAttribute('aria-current');
  });

  it('offers no reply, retry or send, and still takes an answer to a question', async () => {
    session().messages.set([
      turn({
        cid: 1,
        msgId: 11,
        taskId: 5,
        text: 'Shall I?',
        segments: [{ kind: 'text', text: 'Shall I?' }],
        confirmation: { question: 'Shall I?' },
        status: 'pending_confirmation',
      }),
      turn({ cid: 4, taskId: 6, text: 'Broke', errorText: 'Broke', status: 'failed' }),
      turn({ cid: 2, role: 'user', text: 'Lost one', sendState: 'failed' }),
      turn({ cid: 3, role: 'user', text: 'Held one', sendState: 'queued', queueHeld: true }),
    ]);
    session().rooms.set([room(1)]);
    renderPage();
    await waitFor(() => expect(composer()).toBeTruthy());
    const offered = () =>
      [...document.querySelectorAll<HTMLElement>('[role="log"] button')].map(
        (b) => b.getAttribute('aria-label') ?? b.textContent?.trim(),
      );
    const writes = ['Reply to message', 'Retry', 'Send', 'Edit queued message'];
    expect(offered()).toEqual(expect.arrayContaining(writes));
    session().rooms.set([room(1, { archived: true })]);
    await waitFor(() => expect(notice()).toBeTruthy());
    for (const write of writes) expect(offered()).not.toContain(write);
    expect(offered()).toEqual(
      expect.arrayContaining(['Approve', 'Decline', 'Remove queued message']),
    );
  });

  it('asks for no message in an empty one', async () => {
    session().rooms.set([room(1, { archived: true })]);
    renderPage();
    expect(await screen.findByText('No messages yet')).toBeInTheDocument();
    expect(screen.queryByText(/^Ask anything/)).toBeNull();
  });
});

describe('Archive in a room’s menu', () => {
  it('archives the room with no question asked, and Undo brings it back', async () => {
    session().rooms.set([room(1), room(2)]);
    renderPage();
    await waitFor(() => expect(sidebarRow('Room 2')).toBeTruthy());
    await pick(sidebarRow('Room 2'), 'Archive');
    expect(session().setRoomArchived).toHaveBeenCalledWith(2, true);
    await waitFor(() => expect(get(currentNotice)?.message).toBe('Room archived'));
    expect(get(currentNotice)!.action?.label).toBe('Undo');
    get(currentNotice)!.action!.run();
    expect(session().setRoomArchived).toHaveBeenLastCalledWith(2, false);
    await waitFor(() => expect(get(notices)).toEqual([]));
  });

  it('keeps one Undo, for the room archived last', async () => {
    session().rooms.set([room(1), room(2), room(3)]);
    renderPage();
    await waitFor(() => expect(sidebarRow('Room 2')).toBeTruthy());
    await pick(sidebarRow('Room 2'), 'Archive');
    await waitFor(() => expect(get(notices)).toHaveLength(1));
    const first = get(currentNotice)!.id;
    await pick(sidebarRow('Room 3'), 'Archive');
    await waitFor(() => expect(get(currentNotice)?.id).not.toBe(first));
    expect(get(notices)).toHaveLength(1);
    get(currentNotice)!.action!.run();
    expect(session().setRoomArchived).toHaveBeenLastCalledWith(3, false);
  });

  it('says nothing of its own when the server refused', async () => {
    session().setRoomArchived.mockResolvedValue(false);
    session().rooms.set([room(1), room(2)]);
    renderPage();
    await waitFor(() => expect(sidebarRow('Room 2')).toBeTruthy());
    await pick(sidebarRow('Room 2'), 'Archive');
    await session().setRoomArchived.mock.results[0].value;
    expect(get(notices)).toEqual([]);
  });
});

describe('with no room open', () => {
  it('offers a new room instead of a composer that sends nowhere', async () => {
    session().activeRoomId.set(null);
    session().rooms.set([room(2, { archived: true })]);
    renderPage();
    expect(await screen.findByText('No room is open')).toBeInTheDocument();
    expect(screen.getByText('Start a new one, or unarchive a room.')).toBeInTheDocument();
    expect(composer()).toBeNull();
    expect(document.querySelector('.composer-dock')).toBeNull();
    const start = screen
      .getAllByRole('button', { name: 'New room' })
      .find((b) => b.closest('.empty-state'))!;
    start.focus(); // as a real click does, which leaves `autofocus` without effect
    await fireEvent.click(start);
    const field = screen.getByRole('textbox', { name: 'New room name' });
    await waitFor(() => expect(field).toHaveFocus());
    expect(document.querySelector('.sidebar')).toHaveClass('open');
  });
});
