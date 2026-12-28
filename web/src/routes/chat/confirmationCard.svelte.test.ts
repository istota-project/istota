/**
 * The confirmation card follows the task, not the room (#1127).
 *
 * A read-only transcript room (SMS, WhatsApp, the private email room) keeps its
 * notice in place of the composer. Its parked questions are a different
 * question: the server says per task whether the text on its own surface
 * answers one (`answered_by_text`), and only then does the card say to reply
 * by text. Otherwise the card has the buttons a private web room's card has,
 * and a relay hold no private room previews confirms through the bell's digest
 * route.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent } from '@testing-library/svelte';
import type { Writable } from 'svelte/store';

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
import { confirmChatTask } from '$lib/api';
import { applyEvent, type ChatMessage } from '$lib/stores/segments';
import Page from './+page.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import type { User } from '$lib/api';

const person = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: { chat: true },
} as User;

const session = getChatSession() as unknown as {
  rooms: Writable<Record<string, unknown>[]>;
  messages: Writable<ChatMessage[]>;
  confirm: ReturnType<typeof vi.fn>;
};

const DIGEST = 'a'.repeat(64);

function openRoom(phoneSurface: 'sms' | 'whatsapp' | 'email') {
  session.rooms.set([
    {
      id: 1,
      token: `${phoneSurface}-room`,
      name: phoneSurface,
      origin: phoneSurface,
      talk_token: null,
      model: null,
      effort: null,
      brain: null,
      unread: 0,
      last_activity: new Date().toISOString(),
      phone_surface: phoneSurface,
      read_only: true,
    },
  ]);
}

function parked(taskId: number, over: Partial<ChatMessage> = {}): ChatMessage {
  return {
    cid: taskId,
    role: 'assistant',
    text: 'Post this to the shared room?',
    segments: [{ kind: 'text', id: 'q', text: 'Post this to the shared room?', settled: true }],
    streaming: false,
    taskId,
    status: 'pending_confirmation',
    confirmation: true,
    ...over,
  };
}

const card = () => document.querySelector<HTMLElement>('.confirm-card');
const buttons = () =>
  [...(card()?.querySelectorAll('button') ?? [])].map((b) => b.textContent?.trim());
const notice = () => document.querySelector<HTMLElement>('.composer-dock .readonly-notice');

async function show(phoneSurface: 'sms' | 'whatsapp' | 'email', message: ChatMessage) {
  openRoom(phoneSurface);
  session.messages.set([message]);
  render(Harness, { component: Page, user: person });
  await waitFor(() => expect(card()).toBeTruthy());
}

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(() => new Promise<Response>(() => {})),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  session.confirm.mockClear();
});

describe('the card in the private email room', () => {
  it('offers Approve and Decline: the email room answers nothing by text', async () => {
    await show('email', parked(5, { answeredByText: null }));
    expect(buttons()).toEqual(['Approve', 'Decline']);
    expect(card()!.textContent).not.toContain('Reply by');
    // The room is still a read-only transcript.
    expect(notice()!.textContent).toContain('read-only');
  });

  it('confirms a relay hold through the card', async () => {
    await show('email', parked(6, { answeredByText: null, confirmDigest: DIGEST }));
    expect(buttons()).toEqual(['Approve', 'Decline']);
    await fireEvent.click(card()!.querySelector('button')!);
    expect(session.confirm).toHaveBeenCalledWith(6, 6);
  });
});

describe('the card in the SMS chat', () => {
  it("says to reply by SMS for the SMS task's own question", async () => {
    await show('sms', parked(7, { answeredByText: 'sms' }));
    expect(card()!.textContent).toContain('Reply by SMS to answer.');
    expect(buttons()).toEqual([]);
  });

  it('offers the buttons for a question SMS may not approve', async () => {
    await show('sms', parked(8, { answeredByText: null, confirmDigest: DIGEST }));
    expect(card()!.textContent).not.toContain('Reply by');
    expect(buttons()).toEqual(['Approve', 'Decline']);
    expect(notice()!.textContent).toContain('read-only');
  });
});

describe('the card in the WhatsApp chat', () => {
  it('names WhatsApp from the task, not the room', async () => {
    await show('whatsapp', parked(9, { answeredByText: 'whatsapp' }));
    expect(card()!.textContent).toContain('Reply by WhatsApp to answer.');
    expect(buttons()).toEqual([]);
  });
});

describe('a declared approval action (#1345)', () => {
  it('names the action above the buttons, as text', async () => {
    await show(
      'email',
      parked(12, { answeredByText: null, approvalAction: 'Delete <b>five</b> files' }),
    );
    const action = card()!.querySelector('.confirm-action');
    expect(action?.textContent).toBe('Delete <b>five</b> files');
    expect(action?.querySelector('b')).toBeNull();
    expect(card()!.textContent).toContain('Approval asked for:');
    expect(buttons()).toEqual(['Approve', 'Decline']);
  });

  it('keeps the sentence beside the phone reply line', async () => {
    await show('sms', parked(13, { answeredByText: 'sms', approvalAction: 'Delete five files' }));
    expect(card()!.querySelector('.confirm-action')?.textContent).toBe('Delete five files');
    expect(card()!.textContent).toContain('Reply by SMS to answer.');
  });

  it('shows the question alone without one', async () => {
    await show('email', parked(14, { answeredByText: null }));
    expect(card()!.querySelector('.confirm-action')).toBeNull();
    expect(card()!.textContent).not.toContain('Approval asked for:');
  });
});

describe('where the per-task value comes from', () => {
  it('holds the request alone, under the answer it closes', async () => {
    await show(
      'email',
      parked(9, {
        approvalAction: 'Publish two edits',
        segments: [
          {
            kind: 'gate',
            id: 'g1',
            text: 'Two edits are ready.\n\nShould I publish them?',
            question: 'Should I publish them?',
            action: 'Publish two edits',
          },
        ],
      }),
    );
    const answer = card()!.previousElementSibling!;
    expect(answer.matches('.body.markdown')).toBe(true);
    expect(answer.textContent?.trim()).toBe('Two edits are ready.');
    expect(card()!.querySelector('.body')?.textContent?.trim()).toBe('Should I publish them?');
    expect(card()!.textContent).toContain('Approval asked for: Publish two edits');
  });

  it('holds only the action where the answer asks nothing in words', async () => {
    await show(
      'email',
      parked(9, {
        segments: [
          { kind: 'gate', id: 'g1', text: 'Ready.', question: '', action: 'Publish two edits' },
        ],
      }),
    );
    expect(card()!.querySelector('.body')).toBeNull();
    expect(card()!.previousElementSibling?.textContent?.trim()).toBe('Ready.');
    expect(buttons()).toEqual(['Approve', 'Decline']);
  });

  it('reads the declared action off the frame', () => {
    const live = parked(15, { confirmation: false, segments: [], text: '' });
    applyEvent(live, 'confirmation', {
      prompt: 'Sure?',
      answered_by_text: null,
      approval_action: 'Delete five files',
    });
    expect(live.approvalAction).toBe('Delete five files');

    const plain = parked(16, { confirmation: false, segments: [], text: '' });
    applyEvent(plain, 'confirmation', { prompt: 'Sure?', approval_action: 42 });
    expect(plain.approvalAction).toBeNull();
  });

  it('is read off the confirmation frame', () => {
    const live = parked(10, { confirmation: false, segments: [], text: '' });
    applyEvent(live, 'confirmation', { prompt: 'Sure?', answered_by_text: 'sms' });
    expect(live.answeredByText).toBe('sms');
    expect(live.confirmDigest).toBeUndefined();

    const held = parked(11, { confirmation: false, segments: [], text: '' });
    applyEvent(held, 'confirmation', {
      prompt: 'Sure?',
      answered_by_text: null,
      confirm_digest: DIGEST,
    });
    expect(held.answeredByText).toBeNull();
    expect(held.confirmDigest).toBe(DIGEST);
  });
});

describe('the Confirm request', () => {
  it("posts a digest to the bell's route and a room to the plain one", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify({ status: 'ok' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    );
    vi.stubGlobal('fetch', fetchMock);

    await confirmChatTask(8, 'sms-room', DIGEST);
    await confirmChatTask(5, 'email-room');

    const urls = fetchMock.mock.calls.map((call) => String((call as unknown[])[0]));
    expect(urls[0]).toMatch(new RegExp(`/chat/tasks/8/confirm/${DIGEST}$`));
    expect(urls[1]).toMatch(/\/chat\/tasks\/5\/confirm$/);
    const plain = (fetchMock.mock.calls[1] as unknown[])[1] as RequestInit;
    expect(JSON.parse(String(plain.body))).toEqual({ room: 'email-room' });
  });
});
