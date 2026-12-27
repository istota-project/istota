/**
 * The Mac app's sign-in page, signed out (`routes/(public)/auth/local`).
 *
 * The app opens the page with its login code in the fragment. The page takes
 * the code out of the address before anything else, asks the context for its
 * token, posts the code as JSON with it and goes where the server says; with
 * no code it offers a field. `fetch` and the navigation are the two things
 * mocked. Named without the `+` for the reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import LocalSignIn from '$lib/components/public/LocalSignIn.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';
import { __history } from '../../../../../vitest-stubs/app-navigation';

interface Call {
  url: string;
  init: RequestInit;
  /** The fragment the address held when the request went out. */
  hash: string;
}
let calls: Call[] = [];

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Reply = [number, unknown];

function context(sheet = false): Reply {
  return [200, { state: 'ok', bot_name: 'Ada', mark: null, sheet, csrf: 'csrf-local' }];
}

function serve(view: Reply, answers: Reply[] = []) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init, hash: window.location.hash });
      if ((init.method ?? 'GET') === 'GET') return json(...view);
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

function codeField() {
  return screen.getByLabelText(/^Login code/) as HTMLInputElement;
}

beforeEach(() => {
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  __history.reset('/istota/');
});

describe('the Mac app’s sign-in page', () => {
  it('takes the code out of the address, then posts it with the page’s token', async () => {
    __history.reset('/istota/auth/local#mac-code_123');
    serve(context(), [[200, { state: 'redirect', redirect: '/istota/' }]]);
    const navigate = vi.fn();
    render(LocalSignIn, { navigate });
    const landing = new URL('/istota/', window.location.href).href;
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(landing));
    expect(window.location.hash).toBe('');
    expect(window.location.pathname).toBe('/istota/auth/local');
    expect(calls.map((c) => c.url)).toEqual([
      '/public/api/context?page=local',
      '/public/api/local-sign-in',
    ]);
    // Cleared before the first request left, not after the answer came back.
    expect(calls.every((c) => c.hash === '')).toBe(true);
    const [post] = posts();
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-local');
    expect(JSON.parse(String(post.init.body))).toEqual({ code: 'mac-code_123' });
  });

  it('draws no card while it hands off', async () => {
    __history.reset('/istota/auth/local#mac-code');
    serve(context(), [[200, { state: 'redirect', redirect: '/istota/' }]]);
    const navigate = vi.fn();
    render(LocalSignIn, { navigate });
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(screen.queryByRole('heading', { level: 1 })).toBeNull();
    expect(screen.queryByLabelText(/^Login code/)).toBeNull();
    expect(screen.getByText('Signing in…')).toBeTruthy();
  });

  it('decodes an escaped fragment', async () => {
    __history.reset('/istota/auth/local#a%2Db');
    serve(context(), [[200, { state: 'redirect', redirect: '/istota/' }]]);
    const navigate = vi.fn();
    render(LocalSignIn, { navigate });
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(JSON.parse(String(posts()[0].init.body))).toEqual({ code: 'a-b' });
  });

  it('offers a field when the address carries no code, and posts what is typed', async () => {
    __history.reset('/istota/auth/local');
    serve(context(), [[200, { state: 'redirect', redirect: '/istota/settings/' }]]);
    const navigate = vi.fn();
    render(LocalSignIn, { navigate });
    await screen.findByLabelText(/^Login code/);
    expect(heading()).toBe('Signing in on this Mac');
    expect(posts()).toEqual([]);
    await fireEvent.input(codeField(), { target: { value: 'typed-code' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(JSON.parse(String(posts()[0].init.body))).toEqual({ code: 'typed-code' });
  });

  it('links back to sign-in with the landing key the server recorded', async () => {
    __history.reset('/istota/auth/local#used');
    const [status, body] = context();
    serve(
      [status, { ...(body as Record<string, unknown>), next: 'google-connect' }],
      [[400, { state: 'dead' }]],
    );
    render(LocalSignIn, { navigate: vi.fn() });
    const back = await screen.findByRole('link', { name: 'Back to sign in' });
    expect(back.getAttribute('href')).toBe('/login?next=google-connect');
  });

  it('says a spent code has expired and sends the reader back to sign in', async () => {
    __history.reset('/istota/auth/local#used');
    serve(context(), [[400, { state: 'dead' }]]);
    render(LocalSignIn, { navigate: vi.fn() });
    await waitFor(() => expect(heading()).toBe('This login code has expired'));
    expect(screen.getByText(/works once, for a minute/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Back to sign in' }).getAttribute('href')).toBe(
      '/login',
    );
    expect(window.location.hash).toBe('');
  });

  it.each([
    ['expired', 403, 'This form expired'],
    ['forbidden', 403, 'This form was interrupted'],
    ['unavailable', 503, 'Sign-in is unavailable'],
    ['method_off', 404, 'Login codes are off'],
    ['unreachable', 0, 'Couldn’t reach Ada'],
  ])('words %s', async (state, status, title) => {
    __history.reset('/istota/auth/local#code');
    serve(context(), [[status, { state }]]);
    render(LocalSignIn, { navigate: vi.fn() });
    await waitFor(() => expect(heading()).toBe(title));
  });

  it('never follows a redirect that is not a web address', async () => {
    __history.reset('/istota/auth/local#code');
    serve(context(), [[200, { state: 'redirect', redirect: 'javascript:alert(1)' }]]);
    const navigate = vi.fn();
    render(LocalSignIn, { navigate });
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(navigate).not.toHaveBeenCalled();
  });

  it('posts nothing when the context cannot be read', async () => {
    __history.reset('/istota/auth/local#code');
    const offline = vi.fn(async () => {
      throw new TypeError('offline');
    });
    vi.stubGlobal('fetch', offline);
    render(LocalSignIn, { navigate: vi.fn() });
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Istota'));
    expect(offline).toHaveBeenCalledTimes(1);
    expect(window.location.hash).toBe('');
  });

  it('locks the viewport in the app’s sheet', async () => {
    __history.reset('/istota/auth/local');
    serve(context(true));
    render(Page);
    await screen.findByLabelText(/^Login code/);
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).toBe(VIEWPORT_LOCKED);
  });
});
