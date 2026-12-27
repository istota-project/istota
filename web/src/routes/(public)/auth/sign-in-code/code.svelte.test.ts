/**
 * The emailed code's page, signed out (`routes/(public)/auth/sign-in-code`).
 *
 * The page asks the context for its token, posts the code as JSON with it, and
 * goes where the server says; a wrong code stays on the form, a dead request
 * sends the reader back to sign in. `fetch` and the navigation are the two
 * things mocked. Named without the `+` for the reason `layout.svelte.test.ts`
 * gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import SignInCode from '$lib/components/public/SignInCode.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';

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

function context(sheet = false): Reply {
  return [200, { state: 'ok', bot_name: 'Ada', mark: null, sheet, csrf: 'csrf-code' }];
}

function serve(view: Reply, answers: Reply[] = []) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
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
  return screen.getByLabelText(/^Code/) as HTMLInputElement;
}

async function enter(code: string) {
  await fireEvent.input(codeField(), { target: { value: code } });
  await fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
}

beforeEach(() => {
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the code page', () => {
  it('asks the context for its own token and says where the code went', async () => {
    serve(context());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Check your email'));
    expect(calls.map((c) => c.url)).toEqual(['/public/api/context?page=sign-in-code']);
    expect(screen.getByText(/a 6-digit code is on its way/)).toBeTruthy();
    expect(codeField().getAttribute('autocomplete')).toBe('one-time-code');
    expect(codeField().getAttribute('inputmode')).toBe('numeric');
    const back = screen.getByRole('link', { name: 'Use a different address or send a new code' });
    expect(back.getAttribute('href')).toBe('/login');
  });

  it('links back to sign-in with the landing key the server recorded', async () => {
    serve(
      [
        200,
        { state: 'ok', bot_name: 'Ada', mark: null, csrf: 'csrf-code', next: 'google-connect' },
      ],
      [[400, { state: 'dead' }]],
    );
    render(Page);
    const back = await screen.findByRole('link', {
      name: 'Use a different address or send a new code',
    });
    expect(back.getAttribute('href')).toBe('/login?next=google-connect');
    await enter('123456');
    const restart = await screen.findByRole('link', { name: 'Back to sign in' });
    expect(restart.getAttribute('href')).toBe('/login?next=google-connect');
  });

  it('posts the code with the token and goes where the server says', async () => {
    serve(context(), [[200, { state: 'redirect', redirect: '/istota/' }]]);
    const navigate = vi.fn();
    render(SignInCode, { navigate });
    await screen.findByLabelText(/^Code/);
    await enter('123 456');
    const landing = new URL('/istota/', window.location.href).href;
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(landing));
    const [post] = posts();
    expect(post.url).toBe('/public/api/sign-in-code');
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-code');
    expect(JSON.parse(String(post.init.body))).toEqual({ code: '123 456' });
  });

  it('keeps the form after a wrong code, says so beside the field, and takes another', async () => {
    serve(context(), [
      [400, { state: 'bad' }],
      [200, { state: 'redirect', redirect: '/istota/' }],
    ]);
    const navigate = vi.fn();
    render(SignInCode, { navigate });
    await screen.findByLabelText(/^Code/);
    await enter('000000');
    await screen.findByText('That code was not accepted. Check it and try again.');
    expect(codeField().value).toBe('');
    expect(heading()).toBe('Check your email');
    await enter('123456');
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it('sends the reader back to sign in once the request is dead', async () => {
    serve(context(), [[400, { state: 'dead' }]]);
    render(SignInCode, { navigate: vi.fn() });
    await screen.findByLabelText(/^Code/);
    await enter('000000');
    await waitFor(() => expect(heading()).toBe('This code has expired'));
    expect(screen.getByText(/mistyped too many times\. Request a new code\./)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Back to sign in' }).getAttribute('href')).toBe(
      '/login',
    );
    expect(screen.queryByLabelText(/^Code/)).toBeNull();
  });

  it.each([
    ['expired', 403, 'This form expired'],
    ['unavailable', 503, 'Sign-in is unavailable'],
    ['unreachable', 0, 'Couldn’t reach Ada'],
  ])('words %s', async (state, status, title) => {
    serve(context(), [[status, { state }]]);
    render(SignInCode, { navigate: vi.fn() });
    await screen.findByLabelText(/^Code/);
    await enter('123456');
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByRole('button', { name: 'Reload the form' })).toBeTruthy();
  });

  it('locks the viewport in the app’s sheet', async () => {
    serve(context(true));
    render(Page);
    await screen.findByLabelText(/^Code/);
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).toBe(VIEWPORT_LOCKED);
  });
});
