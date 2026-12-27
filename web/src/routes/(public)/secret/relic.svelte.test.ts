/**
 * A link that lets one device open a relic, signed out (`routes/(public)/secret`).
 *
 * The page asks what the link is, then its view, then at the relic's own
 * address whether this browser was let in already: the device's cookie is sent
 * nowhere else. Allowing is a POST and its answer is the relic's address. The
 * server's JSON is the boundary, so `fetch` is the one thing mocked, plus the
 * navigation, which jsdom cannot do. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import RelicDevice from '$lib/components/public/RelicDevice.svelte';

const TOKEN = 'tok-relic';
const LOOKUP = '/public/api/secret-link';
const VIEW = '/public/api/relic-device';
const RELIC = '/istota/relics/0123456789abcdef/';

type Reply = [number, unknown];
interface Call {
  url: string;
  init: RequestInit;
}
let calls: Call[] = [];

const COMMON = { bot_name: 'Ada', mark: null, csrf: 'csrf-1' };
const NOT_HERE: Reply = [401, { error: 'unauthorized' }];

function pending(fields: object = {}): Reply {
  return [
    200,
    {
      state: 'pending',
      ...COMMON,
      relic: { title: 'Trip plan', address: RELIC },
      expires: '10:59 UTC',
      caution: null,
      ...fields,
    },
  ];
}

const USED: Reply = [200, { state: 'used', ...COMMON, relic: { address: RELIC } }];

/** The server: `view` for the link, `here` for what this browser may open, then each POST's answer. */
function serve(view: Reply, { here = NOT_HERE, answers = [] as Reply[] } = {}) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
      const [status, body] = url.startsWith(LOOKUP)
        ? [200, { state: 'live', intent: 'relic_device', ...COMMON }]
        : new URL(url, 'http://localhost').pathname === `${RELIC}version`
          ? here
          : (init.method ?? 'GET') === 'GET'
            ? view
            : (queue.shift() ?? [500, { state: 'error' }]);
      return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }),
  );
}

const posts = () => calls.filter((c) => c.init.method === 'POST');
const heading = () => screen.getByRole('heading', { level: 1 }).textContent?.trim();
const openButton = () => screen.getByRole('button', { name: 'Open on this device' });

const went = (navigate: ReturnType<typeof vi.fn>) =>
  navigate.mock.calls.map(([address]) => new URL(address).pathname);

function show() {
  const navigate = vi.fn();
  render(RelicDevice, { token: TOKEN, navigate });
  return navigate;
}

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('a link that was not used', () => {
  it('names the page and waits for a tap', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(openButton()).toBeTruthy());
    expect(heading()).toBe('Open on this device');
    const summary = document.querySelector('dl')!.textContent ?? '';
    expect(summary).toContain('Trip plan');
    expect(summary).toContain('10:59 UTC');
    expect(screen.getByText(/without signing in/)).toBeTruthy();
    expect(posts()).toEqual([]);
  });

  it('shows the caution ahead of the button', async () => {
    serve(pending({ caution: 'This link was requested partway through other work.' }));
    show();
    const note = await screen.findByText(/partway through/);
    expect(
      note.compareDocumentPosition(openButton()) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it('lets this browser in and goes to the page', async () => {
    serve(pending(), { answers: [[200, { state: 'redirect', redirect: RELIC }]] });
    const navigate = show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Open on this device' }));
    await waitFor(() => expect(went(navigate)).toEqual([RELIC]));
    const [post] = posts();
    expect(post.url).toBe(VIEW);
    expect(JSON.parse(String(post.init.body))).toEqual({ token: TOKEN, action: 'allow' });
    expect((post.init.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-1');
    // The link is spent, so a second tap has nothing to press.
    expect(screen.queryByRole('button', { name: 'Open on this device' })).toBeNull();
  });

  it('is not used up by a browser that was let in before', async () => {
    serve(pending(), { here: [200, { version: 'v1', device: true }] });
    const navigate = show();
    await waitFor(() => expect(went(navigate)).toEqual([RELIC]));
    expect(posts()).toEqual([]);
  });

  it('still asks where only the owner’s sign-in opens the page, since that ends', async () => {
    serve(pending(), { here: [200, { version: 'v1', device: false }] });
    const navigate = show();
    await waitFor(() => expect(openButton()).toBeTruthy());
    expect(navigate).not.toHaveBeenCalled();
  });

  it('can be put away', async () => {
    serve(pending(), { answers: [[200, { state: 'cancelled' }]] });
    show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Cancel this link' }));
    await waitFor(() => expect(heading()).toBe('Link cancelled'));
    expect(JSON.parse(String(posts()[0].init.body))).toEqual({ token: TOKEN, action: 'cancel' });
  });

  it('never goes to an address that is not a web address', async () => {
    serve(pending(), { answers: [[200, { state: 'redirect', redirect: 'javascript:alert(1)' }]] });
    const navigate = show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Open on this device' }));
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    [409, 'too_many', 'Too many devices', 'under Files > Relics'],
    [400, 'used', 'This link was already used', 'Ask Ada for a new link'],
    [400, 'dead', 'This link has expired or was already used', 'Ask Ada for a new one.'],
    [403, 'expired', 'This page was interrupted', 'No device was let in.'],
    [500, 'error', 'Something went wrong', 'No device was let in.'],
  ])('a %s %s answer is worded and goes nowhere', async (status, state, title, words) => {
    serve(pending(), { answers: [[status, { state }]] });
    const navigate = show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Open on this device' }));
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeTruthy();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe('a link that was used', () => {
  it('goes on to the page in the browser that was let in', async () => {
    serve(USED, { here: [200, { version: 'v1', device: true }] });
    const navigate = show();
    await waitFor(() => expect(went(navigate)).toEqual([RELIC]));
  });

  it('says so in any other', async () => {
    serve(USED);
    const navigate = show();
    await waitFor(() => expect(heading()).toBe('This link was already used'));
    expect(screen.getByText(/another browser/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Open on this device' })).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });
});

it.each([
  [400, 'dead', 'This link has expired or was already used'],
  [403, 'other_account', 'This link belongs to another account'],
])('a %s %s view says so and offers nothing to press', async (status, state, title) => {
  serve([status, { state, ...COMMON }]);
  show();
  await waitFor(() => expect(heading()).toBe(title));
  expect(screen.queryByRole('button', { name: 'Open on this device' })).toBeNull();
});
