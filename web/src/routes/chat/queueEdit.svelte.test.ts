/**
 * Edit on a queued message while the composer already holds something
 * (ISSUE-1229).
 *
 * Edit takes the entry out of the queue and puts it in the composer. When the
 * composer already held the start of the next message, that text, its chips
 * and its staged reply were replaced with nothing on screen saying so. Edit is
 * now refused with a notice until the composer is empty, and an empty
 * composer edits as before.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent, screen } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { notices, clearNotices } from '@minot/ui/stores/notices';
import { __history } from '../../../vitest-stubs/app-navigation';

vi.mock('$lib/components/chat/autocomplete/providers', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    getSelectableBrains: async () => [
      { kind: 'native', label: 'Native', model_namespace: 'native' },
    ],
  };
});

vi.mock('$lib/stores/chat', async () => {
  const { writable } = await import('svelte/store');
  const stores: Record<string, unknown> = {
    rooms: writable([]),
    activeRoomId: writable(1),
    messages: writable([]),
    status: writable('running'),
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

type Session = Record<string, unknown> & {
  sendReturned: { set: (v: unknown) => void };
  rooms: { set: (v: unknown) => void };
  activeRoomId: { set: (v: unknown) => void };
  messages: { set: (v: unknown) => void };
  editQueued: ReturnType<typeof vi.fn>;
};
const session = () => getChatSession() as unknown as Session;

const ROOM = {
  id: 1,
  token: 'web-1',
  name: 'general',
  origin: 'web',
  talk_token: null,
  model: null,
  effort: null,
  brain: null,
  unread: 0,
  last_activity: new Date().toISOString(),
};

const ANSWER = {
  cid: 1,
  msgId: 40,
  role: 'assistant',
  text: 'the earlier answer',
  taskId: 8,
  roomToken: 'web-1',
  segments: [],
  streaming: false,
};
const QUEUED = {
  cid: 2,
  role: 'user',
  text: 'also check the March invoices',
  roomToken: 'web-1',
  segments: [],
  streaming: false,
  sendState: 'queued',
};

const textarea = () => document.querySelector<HTMLTextAreaElement>('.composer-dock textarea');
const raised = () => get(notices).filter((n) => n.severity === 'warning');

beforeEach(() => {
  __history.reset('/istota/chat/');
  localStorage.clear();
  clearNotices();
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise<Response>(() => {})),
  );
  const s = session();
  s.rooms.set([ROOM]);
  s.activeRoomId.set(1);
  s.messages.set([ANSWER, QUEUED]);
  s.sendReturned.set({ n: 0, token: null, text: '', attachments: [] });
  s.editQueued = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  session().messages.set([]);
  clearNotices();
});

const renderPage = () => render(Harness, { component: Page, user: person });

describe('editing a queued message', () => {
  it('is refused while the composer holds text, and the text stays', async () => {
    renderPage();
    await waitFor(() => expect(textarea()).toBeTruthy());
    await fireEvent.input(textarea()!, { target: { value: 'the second thought, half written' } });
    await fireEvent.click(await screen.findByLabelText('Edit queued message'));
    expect(session().editQueued).not.toHaveBeenCalled();
    expect(raised()).toHaveLength(1);
  });

  it('is refused while a reply is staged', async () => {
    renderPage();
    await fireEvent.click(await screen.findByLabelText('Reply to message'));
    await waitFor(() => expect(document.querySelector('.reply-chip')).toBeTruthy());
    await fireEvent.click(await screen.findByLabelText('Edit queued message'));
    expect(session().editQueued).not.toHaveBeenCalled();
    expect(raised()).toHaveLength(1);
  });

  it('goes ahead when the composer is empty', async () => {
    renderPage();
    await waitFor(() => expect(textarea()).toBeTruthy());
    await fireEvent.click(await screen.findByLabelText('Edit queued message'));
    expect(session().editQueued).toHaveBeenCalledWith(2);
    expect(raised()).toHaveLength(0);
  });
});

describe('a send handed back because its cited message is gone', () => {
  it('lands after what is typed and keeps the reply staged since', async () => {
    renderPage();
    await fireEvent.click(await screen.findByLabelText('Reply to message'));
    await waitFor(() => expect(document.querySelector('.reply-chip')).toBeTruthy());
    await fireEvent.input(textarea()!, { target: { value: 'the next message' } });
    session().sendReturned.set({
      n: 1,
      token: 'web-1',
      text: 'the refused message',
      attachments: [],
    });
    await waitFor(() => expect(textarea()!.value).toBe('the next message\n\nthe refused message'));
    expect(document.querySelector('.reply-chip')).toBeTruthy();
  });
});
