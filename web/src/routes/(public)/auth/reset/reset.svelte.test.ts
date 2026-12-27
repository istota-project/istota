/**
 * Asking for a password reset link, signed out (`routes/(public)/auth/reset`).
 *
 * The page asks the context for its token and posts the address as JSON; a
 * request that reached the server reads the same whatever the address was.
 * `fetch` is the one thing mocked. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';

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

const CONTEXT: Reply = [200, { state: 'ok', bot_name: 'Ada', mark: null, csrf: 'csrf-reset' }];

function serve(answers: Reply[] = [], view: Reply = CONTEXT) {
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

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

async function ask(email: string) {
  await fireEvent.input(await screen.findByLabelText(/^Email/), { target: { value: email } });
  await fireEvent.click(screen.getByRole('button', { name: 'Send password reset link' }));
}

beforeEach(() => {
  document.title = '';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the reset page', () => {
  it('asks the context for its own token', async () => {
    serve();
    render(Page);
    await waitFor(() => expect(heading()).toBe('Reset your password'));
    expect(calls.map((c) => c.url)).toEqual(['/public/api/context?page=reset']);
    expect(document.title).toBe('Reset your password · Ada');
  });

  it('posts the address with the token and says the same whatever it was', async () => {
    serve([[200, { state: 'sent' }]]);
    render(Page);
    await ask('ada@example.com');
    await waitFor(() => expect(heading()).toBe('Check your email'));
    expect(
      screen.getByText('If this address can sign in, an email with a link will arrive shortly.'),
    ).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Back to sign in' }).getAttribute('href')).toBe(
      '/login',
    );
    const post = calls.find((c) => c.init.method === 'POST')!;
    expect(post.url).toBe('/public/api/reset');
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-reset');
    expect(JSON.parse(String(post.init.body))).toEqual({ email: 'ada@example.com' });
  });

  it('links back to sign-in with the landing key the server recorded', async () => {
    const [status, body] = CONTEXT;
    serve(
      [[200, { state: 'sent' }]],
      [status, { ...(body as Record<string, unknown>), next: 'google-connect' }],
    );
    render(Page);
    const back = () => screen.findByRole('link', { name: 'Back to sign in' });
    expect((await back()).getAttribute('href')).toBe('/login?next=google-connect');
    await ask('ada@example.com');
    await waitFor(() => expect(heading()).toBe('Check your email'));
    expect((await back()).getAttribute('href')).toBe('/login?next=google-connect');
  });

  it.each([
    ['expired', 403, 'This form expired. Reload it and try again.'],
    ['unreachable', 0, 'Couldn’t reach Ada. Check the connection and try again.'],
  ])('words %s and keeps the form', async (state, status, words) => {
    serve([[status, { state }]]);
    render(Page);
    await ask('ada@example.com');
    await screen.findByText(words);
    expect(heading()).toBe('Reset your password');
    expect(screen.getByRole('button', { name: 'Send password reset link' })).toBeTruthy();
  });
});
