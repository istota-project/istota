/**
 * The sign-in page, signed out (`routes/(public)/login`).
 *
 * The page asks the context for the enabled methods, the sheet flag and the
 * two CSRF tokens, posts the password form or the code request as JSON with
 * the token of its own purpose, and goes where the server says. The server's
 * JSON is the boundary, so `fetch` is the one thing mocked, plus the
 * navigation, which jsdom cannot do. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import SignIn from '$lib/components/public/SignIn.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';

const CONTEXT = '/public/api/context?page=login';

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

function context(overrides: Record<string, unknown> = {}): Reply {
  return [
    200,
    {
      state: 'ok',
      bot_name: 'Ada',
      mark: null,
      methods: ['nextcloud', 'email'],
      sheet: false,
      csrf: 'csrf-login',
      code_csrf: 'csrf-code',
      next: null,
      ...overrides,
    },
  ];
}

/** The server: the context answers `view`, each POST the next of `answers`. */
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

function header(call: Call, name: string) {
  return new Headers(call.init.headers).get(name);
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

function emailField() {
  return screen.getByLabelText(/^Email/) as HTMLInputElement;
}

async function typePassword(email: string, password: string) {
  await fireEvent.input(emailField(), { target: { value: email } });
  await fireEvent.input(screen.getByLabelText(/^Password/), { target: { value: password } });
}

beforeEach(() => {
  page.url = new URL('http://localhost/istota/login');
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the sign-in page', () => {
  it('asks the context for the sign-in page and offers what it enables', async () => {
    serve(context());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Sign in to continue'));
    expect(calls.map((c) => c.url)).toEqual([CONTEXT]);
    expect(document.title).toBe('Sign in to continue · Ada');
    const nextcloud = screen.getByRole('link', { name: /Log in with Nextcloud/ });
    expect(nextcloud.getAttribute('href')).toBe('/login?go=1');
    expect(screen.getByRole('radio', { name: 'Password' })).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Email code' })).toBeTruthy();
    expect(screen.getByText('or')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Forgot password?' }).getAttribute('href')).toBe(
      '/auth/reset',
    );
    expect(screen.getByRole('link', { name: 'Istota' })).toBeTruthy();
  });

  it('names the software in its footer and no version (ISSUE-569)', async () => {
    serve(context());
    render(Page);
    const link = await screen.findByRole('link', { name: 'Istota' });
    expect(link.closest('footer')?.textContent?.trim()).toBe('Running Istota');
    expect(document.body.textContent).not.toMatch(/\bv?\d+\.\d+\.\d+/);
  });

  it('offers only Nextcloud when email sign-in is off', async () => {
    serve(context({ methods: ['nextcloud'] }));
    render(Page);
    await screen.findByRole('link', { name: /Log in with Nextcloud/ });
    expect(screen.queryByLabelText(/^Password/)).toBeNull();
    expect(screen.queryByText('or')).toBeNull();
  });

  it('offers only email when Nextcloud sign-in is off', async () => {
    serve(context({ methods: ['email'] }));
    render(Page);
    await screen.findByLabelText(/^Password/);
    expect(screen.queryByRole('link', { name: /Log in with Nextcloud/ })).toBeNull();
    expect(screen.queryByText('or')).toBeNull();
  });

  it('says where to sign in when only the Mac app’s codes are on', async () => {
    serve(context({ methods: ['local_code'] }));
    render(Page);
    await screen.findByText('Open Istota from the app on this Mac to sign in.');
    expect(screen.queryByLabelText(/^Email/)).toBeNull();
  });

  it('carries the landing key the server recorded on the Nextcloud link', async () => {
    serve(context({ next: 'notes-new' }));
    render(Page);
    const link = await screen.findByRole('link', { name: /Log in with Nextcloud/ });
    expect(link.getAttribute('href')).toBe('/login?go=1&next=notes-new');
  });

  it('fills the address first-run setup hands it, and keeps it across the two forms', async () => {
    page.url = new URL('http://localhost/istota/login?email=ada%40example.com');
    serve(context());
    render(Page);
    await waitFor(() => expect(emailField().value).toBe('ada@example.com'));
    await fireEvent.click(screen.getByRole('radio', { name: 'Email code' }));
    await waitFor(() => expect(screen.queryByLabelText(/^Password/)).toBeNull());
    expect(emailField().value).toBe('ada@example.com');
  });

  it('ignores an address no address could be', async () => {
    page.url = new URL(`http://localhost/istota/login?email=${'a'.repeat(321)}`);
    serve(context());
    render(Page);
    await waitFor(() => expect(emailField().value).toBe(''));
  });
});

describe('a password sign-in', () => {
  it('posts the address and password with the password form’s token and goes where told', async () => {
    serve(context(), [
      [200, { state: 'redirect', bot_name: 'Ada', redirect: '/istota/settings/' }],
    ]);
    const navigate = vi.fn();
    render(SignIn, { navigate });
    await screen.findByLabelText(/^Password/);
    await typePassword('ada@example.com', 'a long example passphrase');
    await fireEvent.click(screen.getByRole('button', { name: 'Log in' }));
    const landing = new URL('/istota/settings/', window.location.href).href;
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(landing));
    const [post] = posts();
    expect(post.url).toBe('/public/api/sign-in');
    expect(header(post, 'X-CSRF-Token')).toBe('csrf-login');
    expect(header(post, 'Content-Type')).toBe('application/json');
    expect(JSON.parse(String(post.init.body))).toEqual({
      email: 'ada@example.com',
      password: 'a long example passphrase',
    });
  });

  it('never goes to an address that is not a web one', async () => {
    serve(context(), [[200, { state: 'redirect', redirect: 'javascript:alert(1)' }]]);
    const navigate = vi.fn();
    render(SignIn, { navigate });
    await screen.findByLabelText(/^Password/);
    await typePassword('ada@example.com', 'x');
    await fireEvent.click(screen.getByRole('button', { name: 'Log in' }));
    await screen.findByText('Something went wrong. Try again in a moment.');
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    ['failed', 400, 'Email or password was not accepted.'],
    ['expired', 403, 'This form expired. Reload it and try again.'],
    ['forbidden', 403, 'This form was interrupted. Reload it and try again.'],
    ['method_off', 404, 'Email sign-in is turned off here.'],
    ['unreachable', 0, 'Couldn’t reach Ada. Check the connection and try again.'],
  ])('words %s and clears the password', async (state, status, words) => {
    serve(context(), [[status, { state, bot_name: 'Ada' }]]);
    render(SignIn, { navigate: vi.fn() });
    await screen.findByLabelText(/^Password/);
    await typePassword('ada@example.com', 'wrong');
    await fireEvent.click(screen.getByRole('button', { name: 'Log in' }));
    await screen.findByText(words);
    expect((screen.getByLabelText(/^Password/) as HTMLInputElement).value).toBe('');
    expect(emailField().value).toBe('ada@example.com');
  });

  it('offers to reload an expired form, which reads the context again', async () => {
    serve(context(), [[403, { state: 'expired' }]]);
    render(SignIn, { navigate: vi.fn() });
    await screen.findByLabelText(/^Password/);
    await typePassword('ada@example.com', 'x');
    await fireEvent.click(screen.getByRole('button', { name: 'Log in' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Reload the form' }));
    await waitFor(() => expect(calls.filter((c) => c.url === CONTEXT)).toHaveLength(2));
  });
});

it('moves to the code page when the password is right and a code is asked for', async () => {
  serve(context(), [[200, { state: 'code_required' }]]);
  const navigate = vi.fn();
  render(SignIn, { navigate });
  await fireEvent.input(await screen.findByLabelText(/^Email/), {
    target: { value: 'ada@example.com' },
  });
  await fireEvent.input(screen.getByLabelText(/^Password/, { selector: 'input' }), {
    target: { value: 'a long example passphrase' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Log in' }));
  await waitFor(() => expect(navigate).toHaveBeenCalledWith('/auth/sign-in-code'));
});

describe('an email code', () => {
  async function askForCode(answers: Reply[]) {
    serve(context(), answers);
    const navigate = vi.fn();
    render(SignIn, { navigate });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Email code' }));
    await fireEvent.input(emailField(), { target: { value: 'ada@example.com' } });
    await fireEvent.click(screen.getByRole('button', { name: /Email me a code/ }));
    return navigate;
  }

  it('posts the address with the code request’s own token, then moves to the code page', async () => {
    const navigate = await askForCode([[200, { state: 'sent' }]]);
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/auth/sign-in-code'));
    const [post] = posts();
    expect(post.url).toBe('/public/api/sign-in-code/request');
    expect(header(post, 'X-CSRF-Token')).toBe('csrf-code');
    expect(JSON.parse(String(post.init.body))).toEqual({ email: 'ada@example.com' });
  });

  it.each([
    ['invalid_email', 400, 'Enter a valid email address.'],
    ['throttled', 429, 'Too many attempts. Wait a few minutes and try again.'],
    ['unavailable', 503, 'Sign-in is unavailable. Try again in a moment.'],
  ])('words %s', async (state, status, words) => {
    const navigate = await askForCode([[status, { state }]]);
    await screen.findByText(words);
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe('the iOS app’s sign-in sheet', () => {
  it('drops the footer and locks the viewport when the context says sheet', async () => {
    serve(context({ sheet: true }));
    render(Page);
    await screen.findByLabelText(/^Password/);
    expect(screen.queryByRole('link', { name: 'Istota' })).toBeNull();
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).toBe(VIEWPORT_LOCKED);
  });

  it('leaves a browser’s viewport alone', async () => {
    serve(context());
    render(Page);
    await screen.findByLabelText(/^Password/);
    const viewport = document.querySelector('meta[name="viewport"]');
    expect(viewport?.getAttribute('content')).not.toBe(VIEWPORT_LOCKED);
  });
});

describe('a context that does not answer', () => {
  it('says so and tries again on request', async () => {
    // No answer names the bot, so the page falls back to the product's name.
    serve([502, { state: 'error' }]);
    render(Page);
    await screen.findByText('Couldn’t reach Istota. Check the connection and try again.');
    serve(context());
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await screen.findByLabelText(/^Password/);
  });
});
