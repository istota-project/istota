/**
 * A Google connect link, signed out (`routes/(public)/secret`).
 *
 * The page reads the token from its address, asks what the link is (the
 * lookup, answered here as a live `google_connect` link), asks the Google
 * view, and continues or cancels with the token, the action and the view's
 * CSRF token. Continue's answer is Google's address, which the page navigates
 * to and nowhere else. The server's JSON is the boundary, so `fetch` is the
 * one thing mocked, plus the navigation, which jsdom cannot do. Named without
 * the `+` for the reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import GoogleLink from '$lib/components/public/GoogleLink.svelte';

const TOKEN = 'tok-google';
const LOOKUP = '/public/api/secret-link';
const VIEW = '/public/api/google-link';
const CONSENT = 'https://accounts.google.com/o/oauth2/auth?state=s1';

const GOOGLE = {
  account: 'Alice',
  services: [
    { label: 'Drive', level: 'Read-only' },
    { label: 'Gmail', level: 'Read and write' },
  ],
};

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

const LIVE: Reply = [
  200,
  { state: 'live', intent: 'google_connect', bot_name: 'Ada', mark: null, csrf: 'csrf-1' },
];

function pending(caution: string | null = null): Reply {
  return [
    200,
    {
      state: 'pending',
      bot_name: 'Ada',
      mark: null,
      csrf: 'csrf-1',
      google: GOOGLE,
      expires: '10:59 UTC',
      caution,
    },
  ];
}

function viewState(status: number, state: string): Reply {
  return [status, { state, bot_name: 'Ada', mark: null, csrf: 'csrf-1' }];
}

/** The server: the lookup answers `lookup`, the view `view`, each POST the next of `answers`. */
function serve(view: Reply, answers: Reply[] = [], lookup: Reply = LIVE) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
      if (url.startsWith(LOOKUP)) return json(...lookup);
      if ((init.method ?? 'GET') === 'GET') return json(...view);
      const [status, body] = queue.shift() ?? [500, { state: 'error' }];
      return json(status, body);
    }),
  );
}

function posts() {
  return calls.filter((c) => c.init.method === 'POST');
}

function sent(call: Call) {
  return JSON.parse(String(call.init.body));
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

function continueButton() {
  return screen.getByRole('button', { name: /Continue to Google/ });
}

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
  document.title = '';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the page', () => {
  it('asks what the link is, then its view, and names the account and services', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    expect(calls.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}`, `${VIEW}?token=${TOKEN}`]);
    expect(document.title).toBe('Connect Google · Ada');
    const summary = document.querySelector('dl')!.textContent ?? '';
    for (const words of ['Alice', 'Drive', 'Read-only', 'Gmail', 'Read and write', '10:59 UTC']) {
      expect(summary).toContain(words);
    }
    expect(screen.getByText(/connected to Alice in Ada/)).toBeTruthy();
    expect(continueButton()).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cancel this link' })).toBeTruthy();
  });

  it('shows the caution a link not asked for cleanly carries, ahead of Continue', async () => {
    const caution = 'This link was requested partway through other work.';
    serve(pending(caution));
    render(Page);
    await waitFor(() => expect(screen.getByText(caution)).toBeTruthy());
    const note = screen.getByText(caution);
    expect(
      note.compareDocumentPosition(continueButton()) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it.each([
    [503, 'unavailable', 'Google isn’t set up here', 'Ask whoever runs Ada'],
    [200, 'no_services', 'Choose Google services first', 'Settings, Connections'],
    [400, 'dead', 'This link has expired or was already used', 'Ask Ada for a new one.'],
    [403, 'other_account', 'This link belongs to another account', 'Sign out first'],
  ])('a %s %s view says so and offers nothing to press', async (status, state, title, words) => {
    serve(viewState(status, state));
    render(Page);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Continue to Google/ })).toBeNull();
  });
});

describe('continuing', () => {
  it('posts the token, the action and the CSRF token, then leaves for Google', async () => {
    serve(pending(), [[200, { state: 'redirect', redirect: CONSENT }]]);
    const navigate = vi.fn();
    render(GoogleLink, { token: TOKEN, navigate });
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    await fireEvent.click(continueButton());
    await waitFor(() => expect(navigate).toHaveBeenCalledWith(CONSENT));
    const [post] = posts();
    expect(post.url).toBe(VIEW);
    expect(sent(post)).toEqual({ token: TOKEN, action: 'connect' });
    expect((post.init.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-1');
    // The link is spent: the button stays busy while the browser leaves.
    expect(screen.queryByRole('button', { name: /Continue to Google/ })).toBeNull();
  });

  it('never opens an address that is not a web address', async () => {
    serve(pending(), [[200, { state: 'redirect', redirect: 'javascript:alert(1)' }]]);
    const navigate = vi.fn();
    render(GoogleLink, { token: TOKEN, navigate });
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    await fireEvent.click(continueButton());
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    [502, 'google_unreachable', 'Google couldn’t be reached', 'Try this link again in a minute.'],
    [503, 'unavailable', 'Google isn’t set up here', 'This link still works until it expires.'],
    [400, 'no_services', 'Choose Google services first', 'then open this link again'],
    [400, 'dead', 'This link has expired or was already used', 'Ask Ada for a new one.'],
    [403, 'expired', 'This form expired', 'Nothing was connected.'],
  ])('a %s %s answer is worded and goes nowhere', async (status, state, title, words) => {
    serve(pending(), [[status, { state }]]);
    const navigate = vi.fn();
    render(GoogleLink, { token: TOKEN, navigate });
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    await fireEvent.click(continueButton());
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeTruthy();
    expect(navigate).not.toHaveBeenCalled();
  });

  it('never retries a lost answer, since the link may be spent', async () => {
    serve(pending());
    const navigate = vi.fn();
    render(GoogleLink, { token: TOKEN, navigate });
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('network');
      }),
    );
    await fireEvent.click(continueButton());
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Ada'));
    expect(screen.getByText(/may already be used/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Open the link again' })).toBeTruthy();
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe('the link user’s language', () => {
  const POLISH = {
    'page.google.heading': 'Połącz z Google',
    'page.google.account': 'Konto',
    'page.google.continue': 'Przejdź do Google',
    'page.google.help':
      'Google poprosi o zalogowanie i zgodę. Zatwierdzone konto Google zostanie połączone z {account} w {bot_name}.',
    'page.google.cancelled_heading': 'Link anulowany',
    'page.public.dark_mode': 'Przełącz na tryb ciemny',
    'page.public.light_mode': 'Przełącz na tryb jasny',
  };

  function polish(): Reply {
    const [status, body] = pending('Ten link został wysłany w trakcie innej pracy.');
    return [
      status,
      {
        ...(body as object),
        lang: 'pl',
        strings: POLISH,
        google: {
          account: 'Alice',
          services: [{ label: 'Drive', level: 'Tylko do odczytu' }],
        },
      },
    ];
  }

  it('draws the page in the strings the answer carried, filling in the account', async () => {
    serve(polish());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Połącz z Google'));
    const summary = document.querySelector('dl')!.textContent ?? '';
    expect(summary).toContain('Konto');
    expect(summary).toContain('Tylko do odczytu');
    expect(
      screen.getByText(
        'Google poprosi o zalogowanie i zgodę. Zatwierdzone konto Google zostanie połączone z Alice w Ada.',
      ),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: /Przejdź do Google/ })).toBeTruthy();
    expect(screen.getByText('Ten link został wysłany w trakcie innej pracy.')).toBeTruthy();
    expect(document.documentElement.lang).toBe('pl');
  });

  it('words a cancel with the strings', async () => {
    serve(polish(), [[200, { state: 'cancelled', lang: 'pl', strings: POLISH }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Połącz z Google'));
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel this link' }));
    await waitFor(() => expect(heading()).toBe('Link anulowany'));
  });

  it('stays English without strings', async () => {
    document.documentElement.lang = 'en';
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    expect(continueButton()).toBeTruthy();
    expect(document.documentElement.lang).toBe('en');
  });
});

describe('cancelling', () => {
  it('posts a cancel and says nothing was connected', async () => {
    serve(pending(), [[200, { state: 'cancelled' }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Connect Google'));
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel this link' }));
    await waitFor(() => expect(heading()).toBe('Link cancelled'));
    expect(sent(posts()[0])).toEqual({ token: TOKEN, action: 'cancel' });
    expect(screen.getByText(/Nothing was connected/)).toBeTruthy();
  });
});
