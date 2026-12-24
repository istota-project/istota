/**
 * Where a job's declared network requests show in the transcript (#1336): under
 * the assistant row of the task that wrote the job, and nowhere else. The
 * server decides which task owns a card; the page only places it.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';

vi.mock('$lib/components/chat/autocomplete/providers', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, getSelectableBrains: async () => [] };
});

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

type Settable = { set: (v: unknown) => void };
const session = () => getChatSession() as unknown as Record<string, Settable>;

const room = (over: Record<string, unknown> = {}) => ({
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
  ...over,
});

const question = {
  cid: 1,
  role: 'user',
  text: 'Set up a weekly job that checks the release pages.',
  taskId: 9,
  segments: [],
  streaming: false,
};
const answer = {
  cid: 2,
  role: 'assistant',
  text: 'I added release-watch to your CRON.md.',
  taskId: 9,
  segments: [{ kind: 'text', text: 'I added release-watch to your CRON.md.' }],
  streaming: false,
};

const request = (taskId = 9) => ({
  task_id: taskId,
  room_token: 'web-1',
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
});

const renderPage = () => render(Harness, { component: Page, user: person });
const cards = () => document.querySelectorAll('.network-request-card');

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise<Response>(() => {})),
  );
  session().rooms.set([room()]);
  session().messages.set([question, answer]);
  session().networkRequests.set([request()]);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  session().messages.set([]);
  session().networkRequests.set([]);
  session().view.set('room');
});

describe('a declared-requests card in the transcript', () => {
  it('sits under the assistant row of its task, once', async () => {
    renderPage();
    await waitFor(() => expect(cards()).toHaveLength(1));
    const row = cards()[0].closest('.msg');
    expect(row?.textContent).toContain('I added release-watch');
    expect(row?.textContent).not.toContain('Set up a weekly job');
  });

  it('is not drawn for another task', async () => {
    session().networkRequests.set([request(10)]);
    renderPage();
    await waitFor(() => expect(document.querySelector('.msg')).toBeTruthy());
    expect(cards()).toHaveLength(0);
  });

  it('is not drawn in an aggregate pane', async () => {
    session().view.set('all');
    renderPage();
    await waitFor(() => expect(document.querySelector('.msg')).toBeTruthy());
    expect(cards()).toHaveLength(0);
  });

  it('is not drawn in a read-only email thread', async () => {
    session().rooms.set([room({ origin: 'email', read_only: true, email_thread: true })]);
    renderPage();
    await waitFor(() => expect(document.querySelector('.msg')).toBeTruthy());
    expect(cards()).toHaveLength(0);
  });
});

describe('the line a reply keeps once its card has gone (review of #1336)', () => {
  const settled = {
    task_id: 9,
    subject: 'cron:release-watch',
    name: 'release-watch',
    job_id: 34,
    approved: ['github.com'],
    denied: [],
  };

  afterEach(() => session().settledNetworkRequests.set([]));

  it('says what was decided, in place of the card', async () => {
    session().networkRequests.set([]);
    session().settledNetworkRequests.set([settled]);
    renderPage();
    const line = await screen.findByRole('status');
    expect(line.textContent).toMatch(/release-watch: approved github\.com\./);
    expect(line.closest('.msg')?.textContent).toContain('I added release-watch');
  });

  it('waits while the card is still there', async () => {
    session().settledNetworkRequests.set([settled]);
    renderPage();
    await waitFor(() => expect(cards()).toHaveLength(1));
    expect(document.querySelector('.network-request-settled')).toBeNull();
  });
});
