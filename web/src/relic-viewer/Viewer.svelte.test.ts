import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import Viewer from './Viewer.svelte';
import type { OpenView } from './view';

const VIEW = {
  state: 'open',
  title: 'Words',
  sandbox: 'allow-scripts allow-modals',
  version: 'v1',
  data_version: 7,
  document: '/istota/relics/0123456789abcdef/document',
  data: '/istota/relics/0123456789abcdef/data',
  check: '/istota/relics/0123456789abcdef/version',
  sign_in: '/istota/login?next=relic-0123456789abcdef',
  device: false,
} satisfies OpenView;

let status = { data: 200, check: 200 };
let version = 'v1';
/** What a refusal says, which tells one 403 from another. */
let refused: { error?: string } = {};
/** The server's counter. Every save here changes something. */
let entries: number | null = 7;
const requests = vi.fn(async (address: string, _init?: RequestInit) => {
  if (address !== VIEW.data)
    return new Response(JSON.stringify({ version, data_version: entries, ...refused }), {
      status: status.check,
    });
  if (status.data !== 200) return new Response(JSON.stringify(refused), { status: status.data });
  const before = entries ?? 0;
  entries = before + 1;
  return new Response(JSON.stringify({ before, after: entries }));
});
const saves = () =>
  requests.mock.calls
    .filter(([address]) => address === VIEW.data)
    .map(([, init]) => JSON.parse(String(init?.body)));

function open(reload = vi.fn(), view: OpenView = VIEW) {
  render(Viewer, { view, reload });
  const frame = document.querySelector('iframe')!;
  return { frame, reload };
}

async function say(data: unknown, source: MessageEventSource | null) {
  window.dispatchEvent(new MessageEvent('message', { data, source, origin: 'null' }));
  await tick();
}

function visibility(state: 'visible' | 'hidden') {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state);
  document.dispatchEvent(new Event('visibilitychange'));
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', requests);
  requests.mockClear();
  status = { data: 200, check: 200 };
  version = 'v1';
  refused = {};
  entries = 7;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('the frame', () => {
  it('has its sandbox before it has an address, and starts after the viewer listens', () => {
    const steps: string[] = [];
    const real = window.addEventListener.bind(window);
    vi.spyOn(window, 'addEventListener').mockImplementation(((type: string, ...rest: unknown[]) => {
      if (type === 'message') steps.push('listen');
      return (real as (...args: unknown[]) => void)(type, ...rest);
    }) as typeof window.addEventListener);
    const setAttribute = Element.prototype.setAttribute;
    vi.spyOn(Element.prototype, 'setAttribute').mockImplementation(function (
      this: Element,
      name: string,
      value: string,
    ) {
      if (this.tagName === 'IFRAME' && (name === 'sandbox' || name === 'src')) steps.push(name);
      return setAttribute.call(this, name, value);
    });
    const { frame } = open();
    expect(steps).toEqual(['listen', 'sandbox', 'src']);
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts allow-modals');
    expect(frame.getAttribute('src')).toBe(VIEW.document);
    expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(frame.title).toBe('Words');
  });
});

describe('messages', () => {
  it('counts only when they come from the frame itself', async () => {
    const { frame } = open();
    const other = document.body.appendChild(document.createElement('iframe'));
    for (const source of [window, other.contentWindow, null]) {
      await say({ type: 'set', key: 'a', value: '1' }, source);
      await say({ type: 'open', url: 'https://example.com/' }, source);
    }
    await vi.advanceTimersByTimeAsync(1000);
    expect(saves()).toEqual([]);
    expect(screen.queryByText('Open example.com?')).toBeNull();

    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(saves()).toEqual([{ set: { a: '1' } }]);
    other.remove();
  });

  it('are not acted on when they are of another kind', async () => {
    const { frame } = open();
    await say({ type: 'navigate', url: 'https://example.com/' }, frame.contentWindow);
    await say({ type: 'open', url: 'javascript:alert(1)' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(1000);
    expect(screen.queryByRole('status')).toBeNull();
    expect(requests).not.toHaveBeenCalled();
  });
});

describe('a link out', () => {
  it('opens from the viewer’s own link, which shows the whole address', async () => {
    const opened = vi.spyOn(window, 'open');
    const { frame } = open();
    const url = 'https://example.com/a?data=<b>1</b>';
    await say({ type: 'open', url }, frame.contentWindow);
    const shown = 'https://example.com/a?data=%3Cb%3E1%3C/b%3E';
    expect(screen.getByText(shown)).toBeInTheDocument();
    // Not at once: a tap meant for the page must not land on it.
    expect(screen.queryByRole('link', { name: 'Open' })).toBeNull();
    await vi.advanceTimersByTimeAsync(600);
    const link = screen.getByRole('link', { name: 'Open' });
    expect(link).toHaveAttribute('href', shown);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(opened).not.toHaveBeenCalled();

    link.addEventListener('click', (event) => event.preventDefault());
    await fireEvent.click(link);
    // Still in the page while the browser follows it.
    expect(link.isConnected).toBe(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.queryByText(shown)).toBeNull();
  });

  it('cannot be swapped under a finger', async () => {
    const { frame } = open();
    await say({ type: 'open', url: 'https://example.com/' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(600);
    await say({ type: 'open', url: 'https://evil.example/?data' }, frame.contentWindow);
    expect(screen.getByText('Open evil.example?')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Open' })).toBeNull();
    await vi.advanceTimersByTimeAsync(600);
    expect(screen.getByRole('link', { name: 'Open' })).toHaveAttribute(
      'href',
      'https://evil.example/?data',
    );
  });

  it('can be refused', async () => {
    const { frame } = open();
    await say({ type: 'open', url: 'https://example.com/' }, frame.contentWindow);
    await fireEvent.click(screen.getByRole('button', { name: 'Not now' }));
    expect(screen.queryByText('Open example.com?')).toBeNull();
  });
});

describe('saving', () => {
  it('puts the change where the server takes it', async () => {
    const { frame } = open();
    await say({ type: 'clear' }, frame.contentWindow);
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    const [address, init] = requests.mock.calls[0];
    expect(address).toBe(VIEW.data);
    expect(init).toMatchObject({ method: 'PUT', redirect: 'error', keepalive: true });
    // A `mode` other than the default would send `Origin: null` under no-referrer.
    expect(init).not.toHaveProperty('mode');
    expect(saves()).toEqual([{ clear: true, set: { a: '1' } }]);
  });

  it('leaves a large change out of keepalive, which has a cap', async () => {
    const { frame } = open();
    await say({ type: 'set', key: 'a', value: 'ł'.repeat(40_000) }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(requests.mock.calls[0][1]).toMatchObject({ keepalive: false });
  });

  it('shows a mark while a change is not saved, and takes it away', async () => {
    const { frame } = open();
    status.data = 500;
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    expect(screen.queryByText('Not saved')).toBeNull();
    await vi.advanceTimersByTimeAsync(500);
    expect(screen.getByText('Not saved')).toBeInTheDocument();
    status.data = 200;
    await vi.advanceTimersByTimeAsync(2000);
    expect(screen.queryByText('Not saved')).toBeNull();
    expect(saves()).toEqual([{ set: { a: '1' } }, { set: { a: '1' } }]);
  });

  it('offers to sign in when access is gone, and keeps the page and the change', async () => {
    const { frame } = open();
    status.data = 401;
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    const link = screen.getByRole('link', { name: 'Sign in' });
    expect(link).toHaveAttribute('href', VIEW.sign_in);
    expect(link).toHaveAttribute('target', '_blank');
    expect(frame.isConnected).toBe(true);
    // Back from signing in, in the other tab.
    status.data = 200;
    visibility('visible');
    await vi.advanceTimersByTimeAsync(0);
    expect(saves()).toHaveLength(2);
    expect(screen.queryByRole('link', { name: 'Sign in' })).toBeNull();
  });

  it('tells a device that was removed how to come back, not to sign in', async () => {
    const { frame } = open(undefined, { ...VIEW, device: true });
    status.data = 401;
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(screen.getByText('This device can no longer open this page')).toBeInTheDocument();
    expect(screen.queryByRole('link')).toBeNull();
    expect(frame.isConnected).toBe(true);
    // Back from the new link, in the other tab.
    status.data = 200;
    visibility('visible');
    await vi.advanceTimersByTimeAsync(0);
    expect(saves()).toEqual([{ set: { a: '1' } }, { set: { a: '1' } }]);
    expect(screen.queryByText('This device can no longer open this page')).toBeNull();
  });

  it.each([
    [false, 'You can no longer open this page'],
    [true, 'This device can no longer open this page'],
  ])(
    'says it was refused, not signed out, in a signed-in browser: device %s',
    async (device, title) => {
      const { frame } = open(undefined, { ...VIEW, device });
      status.data = 403;
      refused = { error: 'no_access' };
      await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
      await vi.advanceTimersByTimeAsync(500);
      expect(screen.getByText(title)).toBeInTheDocument();
      expect(screen.getByText(/What you change here isn’t saved/)).toBeInTheDocument();
      expect(screen.queryByText('Not saved')).toBeNull();
      expect(screen.queryByRole('link')).toBeNull();
      status.data = 200;
      await vi.advanceTimersByTimeAsync(2000);
      expect(screen.queryByRole('status')).toBeNull();
    },
  );

  it('takes no other 403 for that', async () => {
    const { frame } = open();
    status.data = 403;
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(screen.getByText('Not saved')).toBeInTheDocument();
  });

  it('does not wait when the page is put away', async () => {
    const { frame } = open();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    visibility('hidden');
    await vi.advanceTimersByTimeAsync(0);
    expect(saves()).toEqual([{ set: { a: '1' } }]);
  });
});

describe('a newer version', () => {
  it('is looked for every five minutes and when the page comes back', async () => {
    open();
    await vi.advanceTimersByTimeAsync(299_000);
    expect(requests).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1000);
    expect(requests).toHaveBeenCalledTimes(1);
    visibility('hidden');
    await vi.advanceTimersByTimeAsync(900_000);
    expect(requests).toHaveBeenCalledTimes(1);
    visibility('visible');
    await vi.advanceTimersByTimeAsync(0);
    expect(requests).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('Updated')).toBeNull();
  });

  it('is offered and never loaded by itself, and a reload saves first', async () => {
    const { frame, reload } = open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('Updated')).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    reload.mockImplementation(() => expect(saves()).toEqual([{ set: { a: '1' } }]));
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('is not offered twice after it was put off, until there is another', async () => {
    open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    await fireEvent.click(screen.getByRole('button', { name: 'Later' }));
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByText('Updated')).toBeNull();
    version = 'v3';
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('Updated')).toBeInTheDocument();
  });

  it('says nothing when the check fails, and offers to sign in when access is gone', async () => {
    open();
    requests.mockRejectedValueOnce(new TypeError('no network'));
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByRole('status')).toBeNull();
    status.check = 401;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByRole('link', { name: 'Sign in' })).toBeInTheDocument();
    status.check = 200;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByRole('link', { name: 'Sign in' })).toBeNull();
  });
});

describe('the line under the frame', () => {
  it('is not there for the owner', () => {
    open();
    expect(document.querySelector('footer')).toBeNull();
  });

  it.each([
    [1, 0, '1 person'],
    [3, 0, '3 people'],
    [0, 1, '1 group'],
    [0, 2, '2 groups'],
    [1, 1, '1 person and 1 group'],
    [2, 3, '2 people and 3 groups'],
  ])('tells the owner who has their entries: %i people, %i groups', (people, groups, who) => {
    open(undefined, { ...VIEW, line: { kind: 'owner_together', people, groups } });
    expect(document.querySelector('footer')!.textContent!.trim()).toBe(
      `What you enter is shared with ${who}`,
    );
  });
});

describe('entries changed on another device', () => {
  const CHANGED = 'Changed on another device';
  const set = (frame: HTMLIFrameElement, key = 'a') =>
    say({ type: 'set', key, value: '1' }, frame.contentWindow);

  it('are noticed at the next check, and offered but not loaded', async () => {
    const { reload } = open();
    // Lower than before, as after a restored database.
    entries = 3;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText(CHANGED)).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('are noticed at the next save', async () => {
    const { frame } = open();
    entries = 8;
    await set(frame);
    await vi.advanceTimersByTimeAsync(500);
    expect(screen.getByText(CHANGED)).toBeInTheDocument();
  });

  it('are not this page’s own', async () => {
    const { frame } = open();
    for (const key of ['a', 'b', 'c']) {
      await set(frame, key);
      await vi.advanceTimersByTimeAsync(500);
    }
    await vi.advanceTimersByTimeAsync(300_000);
    expect(entries).toBe(10);
    expect(requests).toHaveBeenCalledTimes(4);
    expect(screen.queryByRole('status')).toBeNull();
  });

  it.each(['before', 'during'])(
    'are not read off a check that began %s this page’s own save',
    async (began) => {
      const { frame } = open();
      let answerCheck = (_: Response) => {};
      const check = () => {
        requests.mockImplementationOnce(() => new Promise((resolve) => (answerCheck = resolve)));
        visibility('hidden');
        visibility('visible');
      };
      let answerSave = (_: Response) => {};
      if (began === 'before') check();
      await set(frame);
      requests.mockImplementationOnce(() => new Promise((resolve) => (answerSave = resolve)));
      await vi.advanceTimersByTimeAsync(500);
      if (began === 'during') check();
      answerSave(new Response('{"before":7,"after":8}'));
      await vi.advanceTimersByTimeAsync(0);
      const seen = began === 'before' ? 7 : 8;
      answerCheck(
        new Response(JSON.stringify({ version: 'v2', data_version: seen === 7 ? 7 : 9 })),
      );
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.queryByText(CHANGED)).toBeNull();
      // What it says of the page itself still counts.
      expect(screen.getByText('Updated')).toBeInTheDocument();
    },
  );

  it('are not offered twice after they were put off, until there are more', async () => {
    open();
    entries = 8;
    await vi.advanceTimersByTimeAsync(300_000);
    await fireEvent.click(screen.getByRole('button', { name: 'Later' }));
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByText(CHANGED)).toBeNull();
    entries = 9;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText(CHANGED)).toBeInTheDocument();
  });

  it('share one notice with a newer version of the page', async () => {
    open();
    entries = 8;
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getAllByRole('status')).toHaveLength(1);
    expect(screen.getByText('Updated')).toBeInTheDocument();
    expect(screen.getByText(/changed on another device/)).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Later' }));
    expect(screen.queryByRole('status')).toBeNull();
  });
});

describe('entries used together', () => {
  const READER: OpenView = { ...VIEW, line: { kind: 'reader_together', name: 'Alice' } };
  const OWNER: OpenView = { ...VIEW, line: { kind: 'owner_together', people: 1, groups: 0 } };
  const enter = async (frame: HTMLIFrameElement) => {
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
  };

  beforeEach(() => localStorage.clear());

  it('go to the server for a reader too, and they are told who sees them', async () => {
    const { frame } = open(undefined, READER);
    expect(document.querySelector('footer')!.textContent!.trim()).toBe(
      'Shared by Alice. Everyone it is shared with sees what you enter.',
    );
    expect(frame.hasAttribute('name')).toBe(false);
    await enter(frame);
    expect(saves()).toEqual([{ set: { a: '1' } }]);
    expect(localStorage).toHaveLength(0);
  });

  it.each([
    ['a reader', READER],
    ['the owner', OWNER],
  ])('may have been changed by somebody else, which %s is told', async (_who, view) => {
    open(undefined, view);
    entries = 8;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('Changed by someone else or on another device')).toBeInTheDocument();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('Updated')).toBeInTheDocument();
    expect(
      screen.getByText(/was changed by someone else or on another device\.$/),
    ).toBeInTheDocument();
  });

  it('end for a reader with the share, and what they enter then is not said to be saved', async () => {
    const { frame } = open(undefined, READER);
    status.data = 403;
    refused = { error: 'no_access' };
    await enter(frame);
    const notice = screen.getByRole('status');
    expect(notice).toHaveTextContent('This page is no longer shared with you');
    expect(notice).toHaveTextContent('What you change here isn’t saved.');
    expect(notice).not.toHaveTextContent(/removed|signed in as somebody else/);
    expect(frame.isConnected).toBe(true);
  });

  it('can stop being shared while the page still is', async () => {
    const { frame } = open(undefined, READER);
    status.data = 403;
    refused = { error: 'apart' };
    await enter(frame);
    expect(screen.getByText('Not saved')).toBeInTheDocument();
    expect(screen.getByText(/Everybody has their own entries here now/)).toBeInTheDocument();
    expect(screen.queryByText(/no longer shared with you|keeps trying/)).toBeNull();
  });

  it('say so before anything is entered, and not that somebody changed them', async () => {
    const { frame } = open(undefined, READER);
    entries = null;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByRole('status')).toHaveTextContent(
      /Everybody has their own entries here now/,
    );
    expect(screen.queryByText(/^Changed/)).toBeNull();

    // Shared again, with what was entered meanwhile by somebody else.
    entries = 9;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByText(/Everybody has their own entries/)).toBeNull();
    expect(screen.getByText(/^Changed/)).toBeInTheDocument();
    expect(frame.isConnected).toBe(true);
  });

  it('are used together again once a save goes through', async () => {
    const { frame } = open(undefined, READER);
    entries = null;
    await vi.advanceTimersByTimeAsync(300_000);
    entries = 7;
    await enter(frame);
    expect(screen.queryByRole('status')).toBeNull();
  });
});

describe('what is not saved', () => {
  /** Whether the browser would ask before it closes the page. */
  const asks = () => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }));
  const set = (frame: HTMLIFrameElement, key = 'a') =>
    say({ type: 'set', key, value: '1' }, frame.contentWindow);

  it('is asked about before the page closes, once a save has failed', async () => {
    const { frame } = open();
    expect(asks()).toBe(false);
    status.data = 500;
    await set(frame);
    // The half second before a save is not a failure.
    expect(asks()).toBe(false);
    await vi.advanceTimersByTimeAsync(500);
    expect(asks()).toBe(true);
    expect(screen.getByText(/If you close it/)).toBeInTheDocument();
    status.data = 200;
    await vi.advanceTimersByTimeAsync(2000);
    expect(asks()).toBe(false);
  });

  it.each([
    ['fails', 0, () => void (status.data = 500)],
    ['never ends', 2000, () => requests.mockImplementationOnce(() => new Promise(() => {}))],
  ])('is not dropped by a reload when the save %s', async (_how, wait, breakIt) => {
    const { frame, reload } = open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    breakIt();
    await set(frame);
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(wait);
    expect(reload).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Reload' })).toBeNull();
    expect(screen.getByText(/isn’t saved yet/)).toBeInTheDocument();

    // A second tap on Reload must not land on it.
    expect(screen.getByRole('button', { name: 'Reload anyway' })).toBeDisabled();
    await vi.advanceTimersByTimeAsync(600);
    // Somebody who says so is not asked a second time by the browser.
    reload.mockImplementation(() => expect(asks()).toBe(false));
    await fireEvent.click(screen.getByRole('button', { name: 'Reload anyway' }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('is waited for with neither button, so that no reload follows a Later', async () => {
    const { frame } = open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    requests.mockImplementationOnce(() => new Promise(() => {}));
    await set(frame);
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    expect(screen.getByRole('button', { name: 'Reload' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Later' })).toBeDisabled();
    await vi.advanceTimersByTimeAsync(2000);
    expect(screen.getByRole('button', { name: 'Later' })).toBeEnabled();
  });

  it('can be reloaded as before once it is saved after all', async () => {
    const { frame, reload } = open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    status.data = 500;
    await set(frame);
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByRole('button', { name: 'Reload anyway' })).toBeInTheDocument();
    status.data = 200;
    await vi.advanceTimersByTimeAsync(2000);
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('includes what is written while the reload waits', async () => {
    const { frame, reload } = open();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    let answer = (_: Response) => {};
    requests.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await set(frame, 'a');
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await set(frame, 'b');
    answer(new Response('{"before":7,"after":8}'));
    entries = 8;
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(saves()).toEqual([{ set: { a: '1' } }, { set: { b: '1' } }]);
  });
});

describe('a relic somebody shared by link', () => {
  const KEY = 'istota:relic-share:fedcba9876543210';
  const SHARED: OpenView = {
    state: 'open',
    shared: 'fedcba9876543210',
    title: 'Words',
    sandbox: VIEW.sandbox,
    document: '/r/the-key/document',
    line: { kind: 'link', name: 'Zoe' },
  };

  beforeEach(() => localStorage.clear());

  it('says so under the frame, where the page cannot reach', () => {
    const { frame } = open(undefined, SHARED);
    const line = screen.getByText('Shared from Zoe');
    expect(line.compareDocumentPosition(frame)).toBe(Node.DOCUMENT_POSITION_PRECEDING);
    expect(frame.parentElement!.contains(line)).toBe(false);
  });

  it('starts with what this browser entered before, and keeps more of it', async () => {
    localStorage.setItem(KEY, '[["a","1"]]');
    const { frame } = open(undefined, SHARED);
    expect(frame.name).toBe('[["a","1"]]');
    await say({ type: 'set', key: 'b', value: '2' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(localStorage.getItem(KEY)).toBe('[["a","1"],["b","2"]]');
    expect(screen.queryByText('Not saved')).toBeNull();
  });

  it('asks the server for nothing, however long it is open', async () => {
    const { frame } = open(undefined, SHARED);
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(600_000);
    visibility('hidden');
    visibility('visible');
    await vi.advanceTimersByTimeAsync(0);
    expect(requests).not.toHaveBeenCalled();
    expect(screen.queryByRole('link', { name: 'Sign in' })).toBeNull();
  });

  it('works and says so when the browser keeps nothing', async () => {
    vi.spyOn(window, 'localStorage', 'get').mockImplementation(() => {
      throw new DOMException('blocked', 'SecurityError');
    });
    const { frame } = open(undefined, SHARED);
    expect(frame.name).toBe('[]');
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(screen.getByText('Not saved')).toBeInTheDocument();
    expect(screen.getByText(/gone when you close the page/)).toBeInTheDocument();
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
  });

  it('is in the owner’s preview a page that keeps nothing anywhere', async () => {
    localStorage.setItem('istota:relic-share:null', '[["a","1"]]');
    const { frame } = open(undefined, {
      ...SHARED,
      shared: undefined,
      line: { kind: 'preview' },
    });
    expect(frame.hasAttribute('name')).toBe(false);
    await say({ type: 'set', key: 'b', value: '2' }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
    expect(localStorage).toHaveLength(1);
    expect(localStorage.getItem('istota:relic-share:null')).toBe('[["a","1"]]');
    expect(requests).not.toHaveBeenCalled();
    expect(screen.queryByText('Not saved')).toBeNull();
    expect(screen.getByText('Preview: what anyone with the link would see')).toBeInTheDocument();
    expect(screen.queryByText(/Shared from/)).toBeNull();
  });
});

describe('a relic shared with this reader', () => {
  const NAME = 'fedcba9876543210:bob';
  const KEY = `istota:relic-share:${NAME}`;
  const READER: OpenView = {
    state: 'open',
    title: 'Words',
    sandbox: VIEW.sandbox,
    version: 'v1',
    document: VIEW.document,
    check: VIEW.check,
    sign_in: VIEW.sign_in,
    device: false,
    shared: NAME,
    line: { kind: 'reader', name: 'Alice' },
  };
  const enter = async (frame: HTMLIFrameElement, value = '1') => {
    await say({ type: 'set', key: 'a', value }, frame.contentWindow);
    await vi.advanceTimersByTimeAsync(500);
  };

  beforeEach(() => localStorage.clear());

  it('names who shared it under the frame, where the page cannot reach', () => {
    const { frame } = open(undefined, READER);
    const line = screen.getByText('Shared by Alice');
    expect(line.compareDocumentPosition(frame)).toBe(Node.DOCUMENT_POSITION_PRECEDING);
    expect(frame.parentElement!.contains(line)).toBe(false);
  });

  it('keeps the entries in this browser, apart from another reader’s', async () => {
    localStorage.setItem(KEY, '[["a","mine"]]');
    localStorage.setItem('istota:relic-share:fedcba9876543210:carol', '[["a","hers"]]');
    const { frame } = open(undefined, READER);
    expect(frame.name).toBe('[["a","mine"]]');
    await enter(frame, 'new');
    expect(localStorage.getItem(KEY)).toBe('[["a","new"]]');
    expect(localStorage.getItem('istota:relic-share:fedcba9876543210:carol')).toContain('hers');
    expect(saves()).toEqual([]);
  });

  it('learns of a newer version, and never of what somebody else entered', async () => {
    const { frame, reload } = open(undefined, READER);
    entries = 9;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(requests).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('status')).toBeNull();
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('Updated')).toBeInTheDocument();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await vi.advanceTimersByTimeAsync(0);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem(KEY)).toBe('[["a","1"]]');
  });

  it('says when it is no longer shared, until it is again', async () => {
    const { frame } = open(undefined, READER);
    version = 'v2';
    await vi.advanceTimersByTimeAsync(300_000);
    status.check = 403;
    refused = { error: 'no_access' };
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('This page is no longer shared with you')).toBeInTheDocument();
    expect(screen.queryByText('You are signed out')).toBeNull();
    // A reload would only take the page away.
    expect(screen.queryByRole('button', { name: 'Reload' })).toBeNull();
    // What is entered is kept here as before, and that says nothing of the access.
    await enter(frame);
    expect(localStorage.getItem(KEY)).toBe('[["a","1"]]');
    expect(screen.getByText('This page is no longer shared with you')).toBeInTheDocument();
    expect(frame.isConnected).toBe(true);
    status.check = 200;
    refused = {};
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.queryByText('This page is no longer shared with you')).toBeNull();
  });

  it('says when they are signed out, and that nothing they enter is lost by it', async () => {
    open(undefined, READER);
    status.check = 401;
    await vi.advanceTimersByTimeAsync(300_000);
    expect(screen.getByText('You are signed out')).toBeInTheDocument();
    expect(screen.getByText(/kept in this browser/)).toBeInTheDocument();
    expect(screen.queryByText(/isn’t saved/)).toBeNull();
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', VIEW.sign_in);
  });

  it('says that this browser keeps nothing, also when access is gone', async () => {
    vi.spyOn(window, 'localStorage', 'get').mockImplementation(() => {
      throw new DOMException('blocked', 'SecurityError');
    });
    const { frame } = open(undefined, READER);
    status.check = 403;
    refused = { error: 'no_access' };
    await vi.advanceTimersByTimeAsync(300_000);
    await enter(frame);
    expect(screen.getByText('This page is no longer shared with you')).toBeInTheDocument();
    expect(screen.getByText(/gone when you close the page/)).toBeInTheDocument();
  });
});

describe('the way back', () => {
  const RELICS = '/istota/files?view=relics';

  function openWithBack() {
    const leave = vi.fn();
    render(Viewer, { view: VIEW, reload: vi.fn(), back: RELICS, leave });
    return { frame: document.querySelector('iframe')!, leave };
  }
  const back = () => screen.getByRole('link', { name: 'Back' });

  it('is drawn only where the window has none', () => {
    open();
    expect(screen.queryByRole('link', { name: 'Back' })).toBeNull();
    cleanup();
    openWithBack();
    expect(back()).toHaveAttribute('href', RELICS);
    expect(screen.getByRole('heading', { name: 'Words' })).toBeInTheDocument();
  });

  it('is an ordinary link while everything is saved', async () => {
    const { leave } = openWithBack();
    expect(await fireEvent.click(back())).toBe(true);
    expect(leave).not.toHaveBeenCalled();
  });

  it('saves what was entered before it leaves', async () => {
    const { frame, leave } = openWithBack();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    expect(await fireEvent.click(back())).toBe(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(saves()).toEqual([{ set: { a: '1' } }]);
    expect(leave).toHaveBeenCalledExactlyOnceWith(RELICS);
  });

  it('asks before it loses something', async () => {
    status.data = 500;
    const { frame, leave } = openWithBack();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await fireEvent.click(back());
    await vi.advanceTimersByTimeAsync(0);
    expect(leave).not.toHaveBeenCalled();
    const anyway = screen.getByRole('button', { name: 'Leave anyway' });
    expect(anyway).toBeDisabled();
    await vi.advanceTimersByTimeAsync(600);
    await fireEvent.click(anyway);
    expect(leave).toHaveBeenCalledExactlyOnceWith(RELICS);
  });

  it('stops asking once it is saved', async () => {
    status.data = 500;
    const { frame } = openWithBack();
    await say({ type: 'set', key: 'a', value: '1' }, frame.contentWindow);
    await fireEvent.click(back());
    await vi.advanceTimersByTimeAsync(2000);
    expect(screen.getByText('Leave this page?')).toBeInTheDocument();
    status.data = 200;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(screen.queryByText('Leave this page?')).toBeNull();
  });
});

describe('the iOS app’s keyboard', () => {
  it('takes its height off the page while it is up', async () => {
    open();
    const viewer = document.querySelector<HTMLElement>('.viewer')!;
    window.dispatchEvent(Object.assign(new Event('keyboardWillShow'), { keyboardHeight: 336 }));
    await tick();
    expect(viewer.style.bottom).toBe('336px');
    window.dispatchEvent(new Event('keyboardWillHide'));
    await tick();
    expect(viewer.style.bottom).toBe('0px');
  });
});
