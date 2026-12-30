import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/svelte';
import { writable, type Writable } from 'svelte/store';
import { tick } from 'svelte';
import { applyEvent, type ChatMessage, type Segment } from '$lib/stores/segments';
import Message from './Message.svelte';
import StreamHarness from './StreamHarness.svelte';

afterEach(cleanup);

function assistant(): ChatMessage {
  return { cid: 1, role: 'assistant', text: '', segments: [], streaming: true };
}

// Mirror chat.ts updateMsg: mutate via the real reducer, then rebuild references
// at every keyed level so Svelte's `{#each}` re-renders.
const cloneSeg = (s: Segment): Segment =>
  s.kind === 'tool' ? { ...s, tool: { ...s.tool } } : { ...s };

function freshRefsUpdate(
  store: Writable<ChatMessage[]>,
  kind: string,
  payload: Record<string, unknown>,
) {
  store.update((arr) => {
    const m = arr[0];
    applyEvent(m, kind, payload);
    const next = arr.slice();
    next[0] = { ...m, segments: m.segments.map(cloneSeg) };
    return next;
  });
}

// The pre-fix path: mutate in place, return the same array (same message + seg refs).
function inPlaceUpdate(
  store: Writable<ChatMessage[]>,
  kind: string,
  payload: Record<string, unknown>,
) {
  store.update((arr) => {
    applyEvent(arr[0], kind, payload);
    return arr;
  });
}

describe('live streaming reaches the DOM (Message + keyed each)', () => {
  it('result overwrites the streamed answer in the DOM (fresh-ref update)', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'text_delta', { text: 'I understand.\n\n**' });
    await tick();
    expect(container.textContent).toContain('I understand.');

    freshRefsUpdate(store, 'tool_start', {
      tool_name: 'Bash',
      description: 'do thing',
      tool_call_id: 'c1',
    });
    freshRefsUpdate(store, 'tool_end', { tool_call_id: 'c1', success: true });
    freshRefsUpdate(store, 'text_delta', { text: 'Round 1: 42' });
    await tick();

    // The canonical result must overwrite the partial streamed answer live.
    freshRefsUpdate(store, 'result', { text: 'Final answer: **42**' });
    freshRefsUpdate(store, 'done', { duration_seconds: 3 });
    await tick();

    expect(container.textContent).toContain('Final answer: 42');
    // Markdown is parsed (bold rendered), not shown raw.
    expect(container.querySelector('strong')?.textContent).toBe('42');
    expect(container.textContent).not.toContain('**');
    // A tool chip rendered inline.
    expect(container.textContent).toContain('do thing');
  });

  it('the body recomputes from segments on every store emit (no stale memo barrier)', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    // The body is derived through `renderGroups(message)`, which reads the
    // segment list afresh on each re-render — there is no intermediate
    // reference-equal `$derived(message.segments)` hop to short-circuit
    // propagation. So even an in-place mutation that returns the same array
    // reaches the DOM once the store emits. (Production still rebuilds refs in
    // chat.ts:updateMsg for the page-level keyed `{#each}` — belt and braces.)
    inPlaceUpdate(store, 'result', { text: 'THE REAL ANSWER' });
    inPlaceUpdate(store, 'done', { duration_seconds: 1 });
    await tick();

    expect(container.textContent).toContain('THE REAL ANSWER');
  });

  it('a substantial intermediate block survives a tool boundary into the body', async () => {
    // The 179848 regression: meaty analysis → edit tool → terse final summary.
    // The analysis must stay visible (its own prose block), not vanish into the
    // tool-only chip when the edit settles it.
    const meaty = 'Two sharpenings worth making explicit. ' + 'detail '.repeat(40);
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'text_delta', { text: meaty });
    freshRefsUpdate(store, 'tool_start', {
      tool_name: 'Edit',
      description: 'edit note',
      tool_call_id: 'e1',
    });
    freshRefsUpdate(store, 'tool_end', { tool_call_id: 'e1', success: true });
    freshRefsUpdate(store, 'result', { text: 'Added it as the Guiding principle.' });
    freshRefsUpdate(store, 'done', { duration_seconds: 4 });
    await tick();

    // Both the meaty analysis and the final summary are present in the body.
    expect(container.textContent).toContain('Two sharpenings worth making explicit.');
    expect(container.textContent).toContain('Added it as the Guiding principle.');
    // Two distinct prose bodies (intermediate + answer), plus the edit chip.
    expect(container.querySelectorAll('.body.markdown').length).toBe(2);
    expect(container.querySelector('.activity')?.textContent ?? '').toContain('edit note');
  });

  it('a short lead-in before a tool is NOT shown in the body', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'text_delta', { text: 'Let me check the calendar.' });
    freshRefsUpdate(store, 'tool_start', {
      tool_name: 'Bash',
      description: 'calendar list',
      tool_call_id: 'c1',
    });
    freshRefsUpdate(store, 'tool_end', { tool_call_id: 'c1', success: true });
    freshRefsUpdate(store, 'result', { text: 'You have 2 events today.' });
    freshRefsUpdate(store, 'done', { duration_seconds: 1 });
    await tick();

    const body = container.querySelector('.body.markdown');
    expect(body?.textContent).toContain('You have 2 events today.');
    // Only the answer renders as a body; the lead-in is dropped.
    expect(container.querySelectorAll('.body.markdown').length).toBe(1);
    expect(container.textContent).not.toContain('Let me check the calendar.');
  });

  it('reasoning is shown nowhere; the chip carries only the tool action', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    // A turn: reasoning lead-in → tool → answer → result.
    freshRefsUpdate(store, 'thinking', { text: 'REASONING_LEADIN' });
    freshRefsUpdate(store, 'tool_start', {
      tool_name: 'WebSearch',
      description: 'web search',
      tool_call_id: 'c1',
    });
    freshRefsUpdate(store, 'tool_end', { tool_call_id: 'c1', success: true });
    freshRefsUpdate(store, 'text_delta', { text: 'PROMINENT_ANSWER' });
    freshRefsUpdate(store, 'result', { text: 'PROMINENT_ANSWER' });
    freshRefsUpdate(store, 'done', { duration_seconds: 2 });
    await tick();

    // The answer lives in the prominent `.body.markdown` area.
    const body = container.querySelector('.body.markdown');
    expect(body?.textContent).toContain('PROMINENT_ANSWER');
    // The reasoning must NOT be in the prominent answer area …
    expect(body?.textContent ?? '').not.toContain('REASONING_LEADIN');
    // … nor in the activity chip (reasoning is not rendered anywhere) …
    const chip = container.querySelector('.activity');
    expect(chip?.textContent ?? '').not.toContain('REASONING_LEADIN');
    // … the chip carries only the tool action.
    expect(chip?.textContent ?? '').toContain('web search');
  });
});

// ---------------------------------------------------------------------------
// Per-message starring + cross-room labels
// ---------------------------------------------------------------------------

function finished(over: Partial<ChatMessage> = {}): ChatMessage {
  return {
    cid: 1,
    role: 'assistant',
    text: 'the answer',
    streaming: false,
    segments: [{ kind: 'text', id: 's1', text: 'the answer', settled: false }],
    createdAt: '2026-07-10T12:00:00Z',
    ...over,
  };
}

const noop = () => {};

describe('star affordance', () => {
  it('renders no star button without msgId', () => {
    const { container } = render(Message, {
      message: finished(),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
    });
    expect(container.querySelector('.turn-action.star')).toBeNull();
  });

  it('renders no star button without an onToggleStar handler', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.turn-action.star')).toBeNull();
  });

  it('renders a star button in the action row for a durable message', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42, starred: false }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
    });
    const btn = container.querySelector('.turn-action.star');
    expect(btn).not.toBeNull();
    expect(btn?.getAttribute('aria-label')).toBe('Star message');
    expect(btn?.classList.contains('touch-target')).toBe(true);
    expect(btn?.getAttribute('aria-pressed')).toBe('false');
    // Hidden at rest (hover/focus reveals it via CSS); not marked starred.
    expect(btn?.classList.contains('starred')).toBe(false);
  });

  it('shows the filled / at-rest state when starred', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42, starred: true }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
    });
    const btn = container.querySelector('.turn-action.star');
    expect(btn?.classList.contains('starred')).toBe(true);
    expect(btn?.getAttribute('aria-label')).toBe('Unstar message');
    expect(btn?.getAttribute('aria-pressed')).toBe('true');
    expect(btn?.querySelector('svg')?.getAttribute('fill')).toBe('currentColor');
  });

  it('fires onToggleStar with the message cid', async () => {
    const onToggleStar = vi.fn();
    const { container } = render(Message, {
      message: finished({ cid: 7, msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar,
    });
    await fireEvent.click(container.querySelector('.turn-action.star')!);
    expect(onToggleStar).toHaveBeenCalledWith(7);
  });

  it('drops focus after a pointer tap but keeps it for keyboard activation', async () => {
    // A focus ring that also reveals the icon is a second way for a star to sit
    // lit after the user moved on (Safari has shipped :focus-visible on tap).
    // detail > 0 is the pointer's signature; a keyboard click reports 0.
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
    });
    const btn = container.querySelector<HTMLButtonElement>('.turn-action.star')!;

    btn.focus();
    await fireEvent.click(btn, { detail: 1 });
    expect(document.activeElement).not.toBe(btn);

    btn.focus();
    await fireEvent.click(btn, { detail: 0 });
    expect(document.activeElement).toBe(btn);
  });
});

// The touch surrogate for hover: on a device with no hover the list marks one
// row active, which is what reveals the metadata + star there. Only the class
// is asserted — the reveal itself is CSS, and jsdom applies no stylesheet.
describe('tap activation (touch)', () => {
  it('is off by default', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
    });
    expect(container.querySelector('.msg')?.classList.contains('active')).toBe(false);
  });

  it('marks the row active when the list activates it', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      active: true,
    });
    expect(container.querySelector('.msg')?.classList.contains('active')).toBe(true);
  });

  it('keeps the only star in the action row on an unrevealed touch row', () => {
    // The regression: a hover-bar star at the row's top-right was hit-testable
    // at zero opacity, so a tap that clipped it starred the message outright.
    // That bar is gone; the action row's star is the only one, and the row is
    // not hit-testable until it is revealed.
    const { container } = render(Message, {
      message: finished({ msgId: 42, taskId: 7 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      touch: true,
    });
    const stars = container.querySelectorAll('button[aria-pressed]');
    expect(stars).toHaveLength(1);
    expect(stars[0].closest('.turn-actions')?.classList.contains('revealed')).toBe(false);
  });

  it('renders the star on the active touch row', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      touch: true,
      active: true,
    });
    expect(container.querySelector('.turn-action.star')).not.toBeNull();
  });

  it('marks an already-starred message on the row while unrevealed', () => {
    // Starred is state, not an affordance — the row's edge mark carries it at
    // rest, so the toggle can stay hidden with the rest of the action row.
    const { container } = render(Message, {
      message: finished({ msgId: 42, starred: true }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      touch: true,
    });
    expect(container.querySelector('.msg')?.classList.contains('starred')).toBe(true);
  });

  it('renders no star outside the action row on an unrevealed touch system row', () => {
    const { container } = render(Message, {
      message: finished({ role: 'system', msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      touch: true,
    });
    const stars = container.querySelectorAll('button[aria-pressed]');
    expect(stars).toHaveLength(1);
    expect(stars[0].closest('.turn-actions')).not.toBeNull();
  });

  it('marks the row touch-driven so the hover reveal stands down', () => {
    // The second guard, for a device that reports hover *and* has a finger on
    // it (touchscreen laptop, iPad + trackpad) — where the media query alone
    // still lets a synthesized :hover stick.
    const { container } = render(Message, {
      message: finished({ msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      touch: true,
    });
    expect(container.querySelector('.msg')?.classList.contains('touch')).toBe(true);
  });

  it('marks a system row active too', () => {
    const { container } = render(Message, {
      message: finished({ role: 'system', msgId: 42 }),
      onConfirm: noop,
      onReject: noop,
      onToggleStar: noop,
      active: true,
    });
    expect(container.querySelector('.cmd-row')?.classList.contains('active')).toBe(true);
  });
});

describe('system rows carry the turn action row', () => {
  // Withheld for a while on the reading that a notice is not a turn. Every
  // button does something the server already supports on a `role='system'`
  // row, so the row is back and gated exactly as it is on a turn.
  const systemRow = (over: Partial<ChatMessage> = {}): ChatMessage =>
    finished({ role: 'system', msgId: 42, text: 'Backup finished.', ...over });

  const everyHandler = {
    onConfirm: noop,
    onReject: noop,
    onToggleStar: noop,
    onDelete: noop,
    onReply: noop,
    onRetry: noop,
  };

  it('renders the same four buttons in the same order a turn gets', () => {
    const { container } = render(Message, { message: systemRow(), ...everyHandler });

    expect(container.querySelector('.cmd-row')).not.toBeNull();
    const labels = Array.from(
      container.querySelectorAll<HTMLButtonElement>('.turn-actions .turn-action'),
    ).map((b) => b.getAttribute('aria-label'));

    expect(labels).toEqual(['Copy message', 'Star message', 'Reply to message', 'Delete message']);
  });

  it('puts the row inside the content column, not the row itself', () => {
    // The gutter holds the mark and the content column holds everything the
    // notice is; a third flex child would sit beside the card rather than
    // under it, which is the layout the row was withheld over.
    const { container } = render(Message, { message: systemRow(), ...everyHandler });

    expect(container.querySelector('.cmd-row > .content > .turn-actions')).not.toBeNull();
  });

  it('withholds it from a search-results row, which has no markdown source', () => {
    const { container } = render(Message, {
      message: systemRow({
        searchResults: { kind: 'search_results', query: 'x', results: [], text: 'no hits' },
      }),
      ...everyHandler,
    });

    expect(container.querySelector('.turn-actions')).toBeNull();
  });
});

describe('system rows share the turn geometry', () => {
  // A notice sits in the same two columns a turn does, so its card starts where
  // every message body starts. What differs is the left column's contents: a
  // mark rather than an avatar, and no author/time header, because a notice has
  // no author and naming one would say something false about it.
  const systemRow = (over: Partial<ChatMessage> = {}): ChatMessage =>
    finished({ role: 'system', msgId: 42, text: 'Backup finished.', ...over });

  it('renders the gutter and content columns around the card', () => {
    const { container } = render(Message, {
      message: systemRow(),
      onConfirm: noop,
      onReject: noop,
    });

    const row = container.querySelector('.cmd-row');
    expect(row?.querySelector(':scope > .gutter')).not.toBeNull();
    // The card is inside the content column, not a direct child of the row —
    // that indent is the whole alignment fix.
    expect(row?.querySelector(':scope > .content > .cmd-output')).not.toBeNull();
  });

  it('puts a mark in the gutter, not an avatar or an author header', () => {
    const { container } = render(Message, {
      message: systemRow(),
      onConfirm: noop,
      onReject: noop,
      botName: 'Istota',
    });

    expect(container.querySelector('.gutter .sys-mark')).not.toBeNull();
    // Re-pointed at what the `Avatar` primitive renders, and scoped to the
    // gutter. The old `.avatar` selector named a class `Message.svelte` used to
    // own and no longer writes anywhere; an assertion phrased against the class
    // a component *used* to render is the repo's own no-op-probe class, and
    // this one has to stay able to fail. Both of the primitive's states are
    // named because they are alternatives — an `<img>` when there is a picture,
    // `.fallback` when there is not — so naming one leaves the other free.
    expect(container.querySelector('.gutter img')).toBeNull();
    expect(container.querySelector('.gutter .fallback')).toBeNull();
    expect(container.querySelector('.meta')).toBeNull();
    expect(container.querySelector('.author')).toBeNull();
    // The stamp is deliberately *not* in that list any more (ISSUE-502). The
    // author header went because a notice has no author; the time went with it
    // only because the two shared one `.meta` element. A notice has a perfectly
    // definite time, and without it a delivered alert cannot be ordered against
    // the conversation it landed in.
    expect(container.querySelector('.stamp')).not.toBeNull();
  });

  it('renders the delivery time in the content column, always visible', () => {
    const { container } = render(Message, {
      message: systemRow(),
      onConfirm: noop,
      onReject: noop,
    });

    // In the content column, beside where a turn's header sits — not in the
    // gutter, and not the hover-gated `.hover-time` a continuation row uses.
    // A stamp on an alert exists to be scanned without interacting with the
    // row, and under a finger a hover affordance is unreachable anyway.
    expect(container.querySelector('.cmd-row > .content > .stamp')).not.toBeNull();
    expect(container.querySelector('.hover-time')).toBeNull();
  });

  it('renders the same stamp a turn gets for the same timestamp', () => {
    const at = '2026-07-10T12:00:00Z';
    const sys = render(Message, {
      message: systemRow({ createdAt: at }),
      onConfirm: noop,
      onReject: noop,
    });
    const turn = render(Message, {
      message: finished({ createdAt: at }),
      onConfirm: noop,
      onReject: noop,
    });

    // Compared against the turn branch rather than against a literal: the
    // rendered text is the runner's own locale and timezone, and a literal
    // would either pin those or be computed the same way the component does,
    // which passes just as happily when both sides render nothing.
    const sysText = sys.container.querySelector('.stamp')?.textContent?.trim();
    expect(sysText).toMatch(/\d/);
    expect(sysText).toBe(turn.container.querySelector('.stamp')?.textContent?.trim());
  });

  it('renders no stamp on a row that carries no timestamp', () => {
    const { container } = render(Message, {
      message: systemRow({ createdAt: undefined }),
      onConfirm: noop,
      onReject: noop,
    });

    // An empty `<time>` is worse than none: it holds the header line open and
    // reads as a stamp that failed to load.
    expect(container.querySelector('.stamp')).toBeNull();
  });

  it('keeps the room chip in the content column in an aggregate view', () => {
    const { container } = render(Message, {
      message: systemRow({ roomToken: 'tok-1', roomName: 'general' }),
      onConfirm: noop,
      onReject: noop,
      onRoomClick: noop,
    });

    expect(container.querySelector('.cmd-row > .content > .room-chip')).not.toBeNull();
  });
});

describe('room label chip (aggregate views)', () => {
  it('renders a clickable room chip when roomName is set and a handler is passed', async () => {
    const onRoomClick = vi.fn();
    const { container } = render(Message, {
      message: finished({ msgId: 42, roomToken: 'tok-1', roomName: 'general' }),
      onConfirm: noop,
      onReject: noop,
      onRoomClick,
    });
    const chip = container.querySelector('.room-chip');
    expect(chip).not.toBeNull();
    expect(chip?.textContent).toContain('general');
    await fireEvent.click(chip!);
    expect(onRoomClick).toHaveBeenCalledWith('tok-1');
  });

  it('renders no room chip without a handler (room mode)', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42, roomToken: 'tok-1', roomName: 'general' }),
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.room-chip')).toBeNull();
  });

  it('renders the room name without a leading hash', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 42, roomToken: 'tok-1', roomName: 'general' }),
      onConfirm: noop,
      onReject: noop,
      onRoomClick: noop,
    });
    expect(container.querySelector('.room-chip')?.textContent?.trim()).toBe('general');
  });
});

describe('search results + anchors', () => {
  function systemSearch(over: Partial<ChatMessage> = {}): ChatMessage {
    return {
      cid: 9,
      role: 'system',
      text: 'fallback text',
      streaming: false,
      segments: [],
      searchResults: {
        kind: 'search_results',
        query: 'falcon',
        text: 'fallback text',
        results: [
          {
            source_type: 'conversation',
            summary: 'falcon migration timeline',
            date: '2026-07-15',
            room_token: 'room1',
            room_name: 'Falcon planning',
            task_id: 42,
            talk_message_id: null,
            talk_link: null,
          },
        ],
      },
      ...over,
    };
  }

  it('renders SearchResults cards when a system row carries search_results data', () => {
    const { container } = render(Message, {
      message: systemSearch(),
      onConfirm: noop,
      onReject: noop,
      onJump: noop,
    });
    expect(container.querySelector('.search-results')).not.toBeNull();
    expect(container.textContent).toContain('falcon migration timeline');
    // The markdown fallback body is not rendered when cards are shown.
    expect(container.querySelector('.cmd-output')).toBeNull();
  });

  it('renders markdown for a system row without search_results data', () => {
    const { container } = render(Message, {
      message: { cid: 3, role: 'system', text: '**hi there**', streaming: false, segments: [] },
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.search-results')).toBeNull();
    expect(container.querySelector('.cmd-output')).not.toBeNull();
    expect(container.textContent).toContain('hi there');
  });

  it('exposes a data-cid anchor on the assistant message root', () => {
    const { container } = render(Message, {
      message: finished({ cid: 77, taskId: 55 }),
      onConfirm: noop,
      onReject: noop,
    });
    const el = container.querySelector('[data-cid="77"]');
    expect(el).not.toBeNull();
    expect(el?.getAttribute('data-task-id')).toBe('55');
  });

  it('exposes a data-cid anchor on the system row root', () => {
    const { container } = render(Message, {
      message: systemSearch({ cid: 88 }),
      onConfirm: noop,
      onReject: noop,
      onJump: noop,
    });
    expect(container.querySelector('[data-cid="88"]')).not.toBeNull();
  });
});

describe('a steer note in the turn (ISSUE-1541)', () => {
  const steered = (): ChatMessage => ({
    ...assistant(),
    streaming: false,
    segments: [
      {
        kind: 'tool',
        id: 't1',
        tool: { id: 't1', name: 'Bash', description: 'look', running: false },
      },
      { kind: 'steer', id: 'e1', text: 'copy Da…' },
      { kind: 'text', id: 's1', text: 'Done.', settled: false },
    ],
  });
  const row = (over: Partial<ChatMessage> = {}) =>
    ({
      cid: 77,
      role: 'user',
      text: 'copy Dana',
      segments: [],
      streaming: false,
      ...over,
    }) as ChatMessage;

  it('is on screen with the activity list closed, whole and with a jump anchor', () => {
    const { container } = render(Message, {
      message: steered(),
      steerNotes: { e1: row() },
      onConfirm: noop,
      onReject: noop,
    });
    const note = container.querySelector('.steer-note')!;
    expect(note.querySelector('.steer-note-label')?.textContent).toBe('Your note');
    expect(note.querySelector('.user-text')?.textContent).toBe('copy Dana');
    expect(note.getAttribute('data-note-cid')).toBe('77');
    expect(container.querySelector('.activity .head')?.getAttribute('aria-expanded')).toBe('false');
  });

  it('names a co-member who wrote it', () => {
    const { container } = render(Message, {
      message: steered(),
      steerNotes: { e1: row({ author: 'Dave' }) },
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.steer-note-label')?.textContent).toBe('Note from Dave');
  });

  it('shows the excerpt when the row is gone', () => {
    const { container } = render(Message, {
      message: steered(),
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.steer-note')?.textContent).toContain('copy Da…');
  });
});

describe('brain fallback notice reaches the DOM (ISSUE-278)', () => {
  const NOTICE = '`claude_code` is unavailable. Continuing on `native`.';

  it('renders the notice as its own aside, distinct from the answer body', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'brain_fallback', { text: NOTICE });
    freshRefsUpdate(store, 'text_delta', { text: 'The answer is 42.' });
    freshRefsUpdate(store, 'result', { text: 'The answer is 42.' });
    await tick();

    const notice = container.querySelector('.run-notice');
    expect(notice).not.toBeNull();
    expect(notice?.textContent).toContain('is unavailable');
    // The backticked brain names render as code, not as literal backticks.
    expect(notice?.querySelectorAll('code').length).toBe(2);
    expect(notice?.textContent).not.toContain('`');
    // Announced rather than silently substituted.
    expect(notice?.getAttribute('role')).toBe('status');
    // The answer is a separate body block — the notice did not absorb it and
    // the result did not overwrite the notice.
    // The notice is deliberately not a `.body` — that class owns the answer's
    // type size and colour, both of which the notice overrides.
    const bodies = [...container.querySelectorAll('.body')];
    expect(bodies.map((b) => b.textContent?.trim())).toEqual(['The answer is 42.']);
  });

  it('survives the answer arriving after it', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'text_delta', { text: 'starting' });
    freshRefsUpdate(store, 'brain_fallback', { text: NOTICE });
    freshRefsUpdate(store, 'result', { text: 'done at last' });
    freshRefsUpdate(store, 'done', {});
    await tick();

    expect(container.querySelectorAll('.run-notice').length).toBe(1);
    expect(container.textContent).toContain('done at last');
  });

  it('keeps the live cue alive while the fallback runs', async () => {
    // The failure ISSUE-278 opens with is a turn that shows no sign of life.
    // A notice is a static sentence and the fallback run that follows it is the
    // long part of the wait, so the notice must not retire the pulsing dot the
    // way a real content group does.
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'task_started', {});
    store.update((arr) => {
      const next = arr.slice();
      next[0] = { ...arr[0], progress: 'Probing…' };
      return next;
    });
    freshRefsUpdate(store, 'brain_fallback', { text: NOTICE });
    await tick();

    expect(container.querySelector('.run-notice')).not.toBeNull();
    // Still streaming, still saying so.
    expect(container.querySelector('.progress .dot')).not.toBeNull();
    expect(container.querySelector('.progress .status-text')?.textContent).toBe('Probing…');
  });

  it('retires the live cue once real content follows the notice', async () => {
    const store = writable<ChatMessage[]>([assistant()]);
    const { container } = render(StreamHarness, { store });

    freshRefsUpdate(store, 'brain_fallback', { text: NOTICE });
    freshRefsUpdate(store, 'tool_start', {
      tool_call_id: 'c1',
      tool_name: 'Read',
      description: 'Reading',
    });
    await tick();

    // An activity group carries its own streaming cue, so the standalone dot
    // stands down.
    expect(container.querySelector('.progress .dot')).toBeNull();
  });
});

// Multiplayer Stage 17: in a shared room a member deletes their own rows only.
describe('delete follows the server owner rule', () => {
  const handlers = { onConfirm: noop, onReject: noop, onDelete: noop };
  const deleteButton = (container: HTMLElement) =>
    container.querySelector('[aria-label="Delete message"]');

  it('hides delete on a row the server marked as somebody else’s', () => {
    const { container } = render(Message, {
      message: finished({ msgId: 9, deletable: false }),
      ...handlers,
    });
    expect(deleteButton(container)).toBeNull();
  });

  it('offers it where the server said nothing', () => {
    const { container } = render(Message, { message: finished({ msgId: 9 }), ...handlers });
    expect(deleteButton(container)).not.toBeNull();
  });
});

// ISSUE-608: a private reply names the shared room it is about.
describe('the chip on a private reply', () => {
  it('names the room and opens it', async () => {
    const onOpenRoom = vi.fn();
    const { container } = render(Message, {
      message: finished({ aboutRoom: { token: 'rm-family', name: 'family' } }),
      onConfirm: noop,
      onReject: noop,
      onOpenRoom,
    });
    const chip = container.querySelector('button.about-chip') as HTMLButtonElement;
    expect(chip.textContent?.trim()).toBe('re: family');
    await fireEvent.click(chip);
    expect(onOpenRoom).toHaveBeenCalledWith('rm-family');
  });

  it('names nothing and opens nothing for a room the reader left', () => {
    const { container } = render(Message, {
      message: finished({ aboutRoom: { token: 'rm-family', name: null } }),
      onConfirm: noop,
      onReject: noop,
      onOpenRoom: vi.fn(),
    });
    expect(container.querySelector('button.about-chip')).toBeNull();
    expect(container.querySelector('span.about-chip')?.textContent?.trim()).toBe(
      're: a room you left',
    );
  });

  it('names the account of a note that has no room to open', () => {
    const { container } = render(Message, {
      message: finished({ role: 'system', aboutRoom: { token: null, name: 'Front desk' } }),
      onConfirm: noop,
      onReject: noop,
      onOpenRoom: vi.fn(),
    });
    expect(container.querySelector('button.about-chip')).toBeNull();
    expect(container.querySelector('span.about-chip')?.textContent?.trim()).toBe('re: Front desk');
    // In the bot's voice, as every note is.
    expect(container.querySelector('.cmd-output')).toBeNull();
  });

  it('renders no chip on an untagged row', () => {
    const { container } = render(Message, {
      message: finished({}),
      onConfirm: noop,
      onReject: noop,
    });
    expect(container.querySelector('.about-chip')).toBeNull();
  });
});
