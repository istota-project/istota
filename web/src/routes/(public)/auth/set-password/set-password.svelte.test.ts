/**
 * The emailed set-password link's page, signed out (`routes/(public)/auth/set-password`).
 *
 * The page reads the token from its address, asks the context for its CSRF
 * token and the link's view whether it is live, posts both passwords with the
 * token, and goes where the server says. A mismatch or a refused password stays
 * on the form beside its field; a dead link reads the same whatever it was.
 * `fetch` and the navigation are the two things mocked. Named without the `+`
 * for the reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import SetPassword from '$lib/components/public/SetPassword.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';

const TOKEN = 'link-token-123';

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
  return [200, { state: 'ok', bot_name: 'Ada', mark: null, sheet, csrf: 'csrf-set' }];
}

function link(purpose: 'enrol' | 'reset' = 'enrol'): Reply {
  return [200, { state: 'pending', bot_name: 'Ada', purpose }];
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

function newPassword() {
  return screen.getByLabelText(/^New password/) as HTMLInputElement;
}

function confirmPassword() {
  return screen.getByLabelText(/^Confirm password/) as HTMLInputElement;
}

async function fill(password: string, confirm = password) {
  await fireEvent.input(newPassword(), { target: { value: password } });
  await fireEvent.input(confirmPassword(), { target: { value: confirm } });
  await fireEvent.click(screen.getByRole('button', { name: 'Set password and sign in' }));
}

beforeEach(() => {
  page.url = new URL(`http://localhost/auth/set-password?token=${TOKEN}`);
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the set-password page', () => {
  it('reads the token from its address and asks the context and the link', async () => {
    serve(link('enrol'));
    render(Page);
    await waitFor(() => expect(heading()).toBe('Set your password'));
    expect(calls.map((c) => c.url).sort()).toEqual([
      '/public/api/context?page=set-password',
      `/public/api/set-password?token=${TOKEN}`,
    ]);
    expect(document.title).toBe('Set your password · Ada');
    expect(newPassword().getAttribute('autocomplete')).toBe('new-password');
    expect(confirmPassword().getAttribute('autocomplete')).toBe('new-password');
    expect(newPassword().type).toBe('password');
  });

  it('asks for the link only once the context has answered', async () => {
    // Each answer re-sends the whole session cookie, so a link view answering
    // after the context would drop the token the context minted.
    let answerContext: (r: Response) => void = () => {};
    calls = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init: RequestInit = {}) => {
        calls.push({ url, init });
        if (url.startsWith('/public/api/context')) {
          return new Promise<Response>((resolve) => (answerContext = resolve));
        }
        return Promise.resolve(json(...link('enrol')));
      }),
    );
    render(Page);
    await waitFor(() => expect(calls).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls.map((c) => c.url)).toEqual(['/public/api/context?page=set-password']);
    answerContext(json(...context()));
    await waitFor(() => expect(heading()).toBe('Set your password'));
    expect(calls.map((c) => c.url)).toEqual([
      '/public/api/context?page=set-password',
      `/public/api/set-password?token=${TOKEN}`,
    ]);
  });

  it('heads a reset link as a reset', async () => {
    serve(link('reset'));
    render(Page);
    await waitFor(() => expect(heading()).toBe('Reset your password'));
  });

  it('posts both passwords with the token and goes where the server says', async () => {
    serve(link(), [[200, { state: 'redirect', redirect: '/istota/settings/connections' }]]);
    const navigate = vi.fn();
    render(SetPassword, { token: TOKEN, navigate });
    await screen.findByLabelText(/^New password/);
    await fill('a long example passphrase');
    const landing = new URL('/istota/settings/connections', window.location.href).href;
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(landing));
    const [post] = posts();
    expect(post.url).toBe('/public/api/set-password');
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-set');
    expect(JSON.parse(String(post.init.body))).toEqual({
      token: TOKEN,
      password: 'a long example passphrase',
      confirm_password: 'a long example passphrase',
    });
  });

  it('never navigates to an address that is not a web one', async () => {
    serve(link(), [[200, { state: 'redirect', redirect: 'javascript:alert(1)' }]]);
    const navigate = vi.fn();
    render(SetPassword, { token: TOKEN, navigate });
    await screen.findByLabelText(/^New password/);
    await fill('a long example passphrase');
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(navigate).not.toHaveBeenCalled();
  });

  it('says beside the field when the passwords differ, and takes another try', async () => {
    serve(link(), [
      [400, { state: 'mismatch' }],
      [200, { state: 'redirect', redirect: '/istota/' }],
    ]);
    const navigate = vi.fn();
    render(SetPassword, { token: TOKEN, navigate });
    await screen.findByLabelText(/^New password/);
    await fill('a long example passphrase', 'another passphrase');
    await screen.findByText('Passwords must match.');
    expect(newPassword().value).toBe('');
    expect(confirmPassword().value).toBe('');
    expect(heading()).toBe('Set your password');
    await fill('a long example passphrase');
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it('shows the policy’s own sentence beside the new password', async () => {
    serve(link(), [[400, { state: 'weak', message: 'Password must be at least 12 characters' }]]);
    render(SetPassword, { token: TOKEN, navigate: vi.fn() });
    await screen.findByLabelText(/^New password/);
    await fill('short');
    await screen.findByText('Password must be at least 12 characters');
    expect(newPassword().getAttribute('aria-invalid')).toBe('true');
  });

  it('words a dead link the same whatever it was, and offers a new one', async () => {
    serve([400, { state: 'dead', bot_name: 'Ada' }]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('This link is invalid'));
    expect(screen.getByText(/expired or already been used\. Request a new link\./)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Request a new link' }).getAttribute('href')).toBe(
      '/auth/reset',
    );
    expect(screen.queryByLabelText(/^New password/)).toBeNull();
  });

  it('asks nothing for an address with no token', async () => {
    page.url = new URL('http://localhost/auth/set-password');
    serve(link());
    render(Page);
    await waitFor(() => expect(heading()).toBe('This link is invalid'));
    expect(calls).toEqual([]);
  });

  it('ends on the dead link when the post finds it spent', async () => {
    serve(link(), [[400, { state: 'dead' }]]);
    render(SetPassword, { token: TOKEN, navigate: vi.fn() });
    await screen.findByLabelText(/^New password/);
    await fill('a long example passphrase');
    await waitFor(() => expect(heading()).toBe('This link is invalid'));
  });

  it.each([
    ['expired', 403, 'This form expired'],
    ['forbidden', 403, 'This form was interrupted'],
    ['unreachable', 0, 'Couldn’t reach Ada'],
    ['unavailable', 503, 'Something went wrong'],
  ])('words %s and offers the form again', async (state, status, title) => {
    serve(link(), [[status, { state }]]);
    render(SetPassword, { token: TOKEN, navigate: vi.fn() });
    await screen.findByLabelText(/^New password/);
    await fill('a long example passphrase');
    await waitFor(() => expect(heading()).toBe(title));
    await fireEvent.click(screen.getByRole('button', { name: 'Reload the form' }));
    await screen.findByLabelText(/^New password/);
  });

  it('links back to sign-in with the landing key the server recorded', async () => {
    const [status, body] = context();
    serve(
      [404, { state: 'method_off', bot_name: 'Ada' }],
      [],
      [status, { ...(body as Record<string, unknown>), next: 'google-connect' }],
    );
    render(Page);
    const back = await screen.findByRole('link', { name: 'Back to sign in' });
    expect(back.getAttribute('href')).toBe('/login?next=google-connect');
  });

  it('sends the reader to sign in when email sign-in is off', async () => {
    serve([404, { state: 'method_off', bot_name: 'Ada' }]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Email sign-in is off'));
    expect(screen.getByRole('link', { name: 'Back to sign in' }).getAttribute('href')).toBe(
      '/login',
    );
  });

  it('locks the viewport in the app’s sheet', async () => {
    serve(link(), [], context(true));
    render(Page);
    await screen.findByLabelText(/^New password/);
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).toBe(VIEWPORT_LOCKED);
  });
});
