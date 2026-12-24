/**
 * The two paints of a room, counted in `renderMarkdown` calls: the saved copy
 * draws each answer once and an identical server page draws none of them again.
 * The real store under the real page, since either half alone can undo it.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, screen, fireEvent } from '@testing-library/svelte';
import { tick } from 'svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ChatHistory, ChatRoom, User } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const offline = vi.hoisted(() => ({ readTranscript: vi.fn(), readRooms: vi.fn() }));
vi.mock('$lib/offline/db', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ...offline,
}));

const markdown = vi.hoisted(() => ({ calls: [] as string[] }));
vi.mock('$lib/markdown', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/markdown')>();
  return {
    ...actual,
    renderMarkdown: (...args: Parameters<typeof actual.renderMarkdown>) => {
      markdown.calls.push(args[0]);
      return actual.renderMarkdown(...args);
    },
  };
});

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

const room = {
  id: 1,
  token: 't1',
  name: 'Room 1',
  archived: false,
  created_at: '',
  updated_at: '',
  origin: 'web',
  unread_count: 0,
} as ChatRoom;

type Row = ChatHistory['messages'][number];

function rows(): Row[] {
  return [1, 2, 3].flatMap((n): Row[] => [
    {
      role: 'user',
      text: `ask ${n}`,
      created_at: '2026-08-30T10:00:00Z',
      task_id: n,
      msg_id: n * 10,
      starred: false,
    },
    {
      role: 'assistant',
      text: `reply ${n}`,
      created_at: '2026-08-30T10:00:00Z',
      task_id: n,
      msg_id: n * 10 + 1,
      starred: false,
      status: 'completed',
      segments: [
        { kind: 'tool', text: `looked up ${n}` },
        { kind: 'text', text: `reply ${n}` },
      ],
    },
  ]);
}

let answerWith: (hist: ChatHistory) => void;

beforeEach(() => {
  localStorage.clear();
  markdown.calls = [];
  __history.reset('/istota/chat/?room=t1');
  vi.stubGlobal('EventSource', undefined);
  api.getChatConfig.mockResolvedValue({ client_poll_interval_ms: 60000, user_id: 'alice' });
  api.chatConfigOnce.mockResolvedValue({});
  api.getChatRooms.mockResolvedValue({ rooms: [room] });
  api.getRoomEvents.mockResolvedValue({ events: [], cursor: 0, gap: false });
  api.markRoomRead.mockResolvedValue({ ok: true, last_read_message_id: 0 });
  api.getRoomMessages.mockReturnValue(
    new Promise<ChatHistory>((resolve) => (answerWith = resolve)),
  );
  offline.readRooms.mockResolvedValue([room]);
  offline.readTranscript.mockResolvedValue({
    roomId: 1,
    roomToken: 't1',
    messages: rows(),
    oldestCursor: null,
    savedAt: 0,
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function openOnSavedCopy() {
  render(Harness, { component: Page, user: person });
  await waitFor(() => expect(screen.getByText('reply 3')).toBeInTheDocument());
  await tick();
}

async function serverAnswers(messages: Row[]) {
  answerWith({
    messages,
    active_task: null,
    active_tasks: [],
    has_more: false,
    oldest_cursor: null,
    event_cursor: 100,
    deletion_cursor: 0,
  });
  // The line that waits for the server, so the second paint has been drawn.
  await waitFor(() => expect(screen.getByText('Beginning of conversation')).toBeInTheDocument());
  await tick();
}

describe('the server page over the saved copy', () => {
  it('renders no markdown again when nothing changed', async () => {
    await openOnSavedCopy();
    expect(markdown.calls.toSorted()).toEqual(['reply 1', 'reply 2', 'reply 3']);
    const drawn = [...document.querySelectorAll('[data-cid]')];

    await serverAnswers(rows());
    expect(markdown.calls).toHaveLength(3);
    expect([...document.querySelectorAll('[data-cid]')]).toEqual(drawn);
  });

  it('renders only the answer that changed, and keeps an opened activity list', async () => {
    await openOnSavedCopy();
    const toggle = screen
      .getAllByRole('button', { expanded: false })
      .find((b) => b.closest('[data-cid]'))!;
    await fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    markdown.calls = [];

    const changed = rows();
    changed[5].segments![1].text = 'reply 3, again';
    await serverAnswers(changed);
    expect(markdown.calls).toEqual(['reply 3, again']);
    expect(toggle.isConnected).toBe(true);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
  });
});

describe('a switch back to a room held in memory', () => {
  it('goes from one room to the other with nothing between, and draws the rows once', async () => {
    const second = { ...room, id: 2, token: 't2', name: 'Room 2' };
    api.getChatRooms.mockResolvedValue({ rooms: [room, second] });
    offline.readTranscript.mockResolvedValue(null);
    const answers = new Map<number, (hist: ChatHistory) => void>();
    api.getRoomMessages.mockImplementation(
      (id: number) => new Promise<ChatHistory>((resolve) => answers.set(id, resolve)),
    );
    const answer = (id: number, messages: Row[]) =>
      answers.get(id)!({
        messages,
        active_task: null,
        active_tasks: [],
        has_more: false,
        oldest_cursor: null,
        event_cursor: 100,
        deletion_cursor: 0,
      });
    const open = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

    render(Harness, { component: Page, user: person });
    await waitFor(() => expect(answers.has(1)).toBe(true));
    answer(1, rows());
    await waitFor(() => expect(screen.getByText('reply 3')).toBeInTheDocument());
    await open('Room 2');
    await waitFor(() => expect(answers.has(2)).toBe(true));
    answer(2, [{ ...rows()[1], text: 'other room', segments: undefined, msg_id: 900 }]);
    await waitFor(() => expect(screen.getByText('other room')).toBeInTheDocument());

    answers.clear();
    markdown.calls = [];
    const list = document.querySelector('[role="log"]')!;
    const placeholders: Node[] = [];
    const watch = new MutationObserver((records) => {
      for (const { addedNodes } of records) {
        for (const node of addedNodes) {
          if (node instanceof Element && node.matches('.chat-placeholder')) placeholders.push(node);
        }
      }
    });
    watch.observe(list, { childList: true, subtree: true });

    await open('Room 1');
    await tick();
    expect(answers.has(1)).toBe(true); // asked, and not answered
    expect(screen.getByText('reply 3')).toBeInTheDocument();
    expect(screen.queryByText('other room')).toBeNull();
    expect(screen.queryByText('Beginning of conversation')).toBeNull();
    const drawn = [...document.querySelectorAll('[data-cid]')];
    expect(drawn).toHaveLength(6);

    answer(1, rows());
    await waitFor(() => expect(screen.getByText('Beginning of conversation')).toBeInTheDocument());
    await tick();
    watch.disconnect();
    expect(placeholders).toEqual([]);
    expect([...document.querySelectorAll('[data-cid]')]).toEqual(drawn);
    expect(markdown.calls.toSorted()).toEqual(['reply 1', 'reply 2', 'reply 3']);
  });
});
