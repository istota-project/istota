/**
 * The iOS app's approve page, in its sign-in sheet
 * (`routes/(public)/auth/mobile/authorize/[request]`).
 *
 * The page takes the request from its address, asks the context for its token
 * and the view for whom it would connect, and on Connect goes to the app's
 * callback the server answers with, and nowhere else. `fetch` and the
 * navigation are the two things mocked. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import MobileApprove from '$lib/components/public/MobileApprove.svelte';
import { appCallback } from '$lib/publicApi';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';
import { __history } from '../../../../../../../vitest-stubs/app-navigation';

const REQUEST = 'req_ABC-123';
const ADDRESS = `/istota/auth/mobile/authorize/${REQUEST}`;
const CALLBACK = `com.cynium.istota.auth://complete?request_id=${REQUEST}&code=c0de&state=st4te`;

interface Call {
  url: string;
  init: RequestInit;
}
let calls: Call[] = [];

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Reply = [number, unknown];

function context(sheet = true): Reply {
  return [200, { state: 'ok', bot_name: 'Ada', mark: null, sheet, csrf: 'csrf-approve' }];
}

function pending(displayName = 'Alice'): Reply {
  return [
    200,
    {
      state: 'pending',
      bot_name: 'Ada',
      account: { display_name: displayName, username: 'alice' },
      installation: 'https://example.com/istota/',
    },
  ];
}

function serve(view: Reply, answers: Reply[] = [], ctx: Reply = context()) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
      if ((init.method ?? 'GET') === 'GET') {
        return url.startsWith('/public/api/context') ? json(...ctx) : json(...view);
      }
      const [status, body] = queue.shift() ?? [500, { state: 'error' }];
      return json(status, body);
    }),
  );
}

function posts() {
  return calls.filter((c) => c.init.method === 'POST');
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

beforeEach(() => {
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
  __history.reset(ADDRESS);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  __history.reset('/istota/');
});

describe('the iOS app’s approve page', () => {
  it('names the account and installation, then posts the approval with the page’s token', async () => {
    serve(pending(), [[200, { state: 'redirect', redirect: CALLBACK }]]);
    const navigate = vi.fn();
    render(MobileApprove, { navigate });
    await screen.findByRole('button', { name: 'Connect app' });
    expect(heading()).toBe('Connect the Istota app');
    expect(screen.getByText('https://example.com/istota/')).toBeTruthy();
    expect(calls.map((c) => c.url).sort()).toEqual([
      '/public/api/context?page=mobile-approve',
      `/public/api/mobile-approve?request=${REQUEST}`,
    ]);
    expect(posts()).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Connect app' }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(CALLBACK));
    const [post] = posts();
    expect(post.url).toBe('/public/api/mobile-approve');
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-approve');
    expect(JSON.parse(String(post.init.body))).toEqual({ request: REQUEST });
    await waitFor(() => expect(heading()).toBe('Return to the Istota app'));
  });

  it('asks for the view only once the context has answered', async () => {
    // Each answer re-sends the whole session cookie, so a view answering after
    // the context would drop the token the context minted.
    let answerContext: (r: Response) => void = () => {};
    calls = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init: RequestInit = {}) => {
        calls.push({ url, init });
        if (url.startsWith('/public/api/context')) {
          return new Promise<Response>((resolve) => (answerContext = resolve));
        }
        return Promise.resolve(json(...pending()));
      }),
    );
    render(MobileApprove, { navigate: vi.fn() });
    await waitFor(() => expect(calls).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.map((c) => c.url)).toEqual(['/public/api/context?page=mobile-approve']);
    answerContext(json(...context()));
    await screen.findByRole('button', { name: 'Connect app' });
    expect(calls.map((c) => c.url)).toEqual([
      '/public/api/context?page=mobile-approve',
      `/public/api/mobile-approve?request=${REQUEST}`,
    ]);
  });

  it('renders the account name as text', async () => {
    const hostile = '<img src=x onerror="bad()">';
    serve(pending(hostile));
    const { container } = render(MobileApprove, { navigate: vi.fn() });
    await screen.findByRole('button', { name: 'Connect app' });
    expect(container.querySelector('img[src="x"]')).toBeNull();
    expect(screen.getByText(hostile)).toBeTruthy();
  });

  it('approves only on the button, never on load', async () => {
    serve(pending());
    const navigate = vi.fn();
    render(MobileApprove, { navigate });
    await screen.findByRole('button', { name: 'Connect app' });
    expect(posts()).toEqual([]);
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    ['a web address', 'https://example.com/istota/'],
    ['another scheme', `javascript:alert(1)//?request_id=${REQUEST}&code=c&state=s`],
    [
      'another host of the scheme',
      `com.cynium.istota.auth://evil?request_id=${REQUEST}&code=c&state=s`,
    ],
    ['a path', `com.cynium.istota.auth://complete/x?request_id=${REQUEST}&code=c&state=s`],
    ['another request', 'com.cynium.istota.auth://complete?request_id=other&code=c&state=s'],
    ['an extra field', `${CALLBACK}&next=https://example.com/`],
    ['a repeated field', `${CALLBACK}&code=again`],
    ['a fragment', `${CALLBACK}#x`],
  ])('never follows %s', async (_label, redirect) => {
    serve(pending(), [[200, { state: 'redirect', redirect }]]);
    const navigate = vi.fn();
    render(MobileApprove, { navigate });
    await fireEvent.click(await screen.findByRole('button', { name: 'Connect app' }));
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    ['signed_out', 401, 'Sign in to continue', 'Sign in'],
    ['dead', 400, 'This sign-in can’t continue', null],
    ['used', 409, 'This sign-in was already approved', null],
    ['lapsed', 410, 'This sign-in has expired', null],
    ['unavailable', 503, 'Sign-in is unavailable', 'Reload'],
  ])('words a view of %s', async (state, status, title, action) => {
    serve([status, { state, bot_name: 'Ada' }]);
    render(MobileApprove, { navigate: vi.fn() });
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.queryByRole('button', { name: 'Connect app' })).toBeNull();
    if (action) {
      // A reload of the address: the server parks the request and sends to sign in.
      expect(screen.getByRole('link', { name: action }).getAttribute('href')).toBe(ADDRESS);
    } else {
      expect(screen.queryByRole('link')).toBeNull();
    }
  });

  it.each([
    ['expired', 403, 'This form expired'],
    ['forbidden', 403, 'This form was interrupted'],
    ['signed_out', 401, 'Sign in to continue'],
    ['used', 409, 'This sign-in was already approved'],
    ['unreachable', 0, 'Couldn’t reach Ada'],
  ])('words an approval refused as %s and does not retry it', async (state, status, title) => {
    serve(pending(), [[status, { state }]]);
    const navigate = vi.fn();
    render(MobileApprove, { navigate });
    await fireEvent.click(await screen.findByRole('button', { name: 'Connect app' }));
    await waitFor(() => expect(heading()).toBe(title));
    expect(posts()).toHaveLength(1);
    expect(navigate).not.toHaveBeenCalled();
  });

  it('says so when the server cannot be reached', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('offline');
      }),
    );
    render(MobileApprove, { navigate: vi.fn() });
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Istota'));
  });

  it('locks the viewport in the app’s sheet', async () => {
    serve(pending());
    render(Page);
    await screen.findByRole('button', { name: 'Connect app' });
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).toBe(VIEWPORT_LOCKED);
  });
});

describe('the app’s callback', () => {
  it('takes the fixed scheme and host with exactly the three proofs for this request', () => {
    expect(appCallback(CALLBACK, REQUEST)).toBe(CALLBACK);
    expect(appCallback(undefined, REQUEST)).toBeNull();
    expect(appCallback('not a url', REQUEST)).toBeNull();
    expect(
      appCallback(
        `com.cynium.istota.auth://user@complete?request_id=${REQUEST}&code=c&state=s`,
        REQUEST,
      ),
    ).toBeNull();
  });
});
