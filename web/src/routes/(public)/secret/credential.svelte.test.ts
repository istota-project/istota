/**
 * A credential link, signed out (`routes/(public)/secret`).
 *
 * The page reads the token from its address, asks what the link is (the
 * lookup, answered here as a live `credential` link), asks the credential
 * view, and saves or cancels with the token, every field and the view's CSRF
 * token. The server's JSON is the boundary, so `fetch` is the one thing
 * mocked. Named without the `+` for the reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';

const TOKEN = 'tok-cred';
const LOOKUP = '/public/api/secret-link';
const VIEW = '/public/api/credential-link';

const CREDENTIAL = {
  name: 'acme',
  hosts: ['acme.example'],
  existing: false,
  asks_username: true,
  username_set: false,
  display_name: 'Alice',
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
  { state: 'live', intent: 'credential', bot_name: 'Ada', mark: null, csrf: 'csrf-1' },
];

function pending(credential: object = CREDENTIAL, caution: string | null = null): Reply {
  return [
    200,
    {
      state: 'pending',
      bot_name: 'Ada',
      mark: null,
      csrf: 'csrf-1',
      credential,
      expires: '10:59 UTC',
      caution,
    },
  ];
}

/** The server: the lookup answers `lookup`, the view `view`, each POST the next of `answers`. */
function serve(view: Reply, answers: Reply[] = [[200, { state: 'stored' }]], lookup: Reply = LIVE) {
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

function password() {
  return document.querySelector('input[name="value"]') as HTMLInputElement;
}

function username() {
  return document.querySelector('input[name="username"]') as HTMLInputElement | null;
}

async function fill(value: string, user?: string) {
  await fireEvent.input(password(), { target: { value } });
  if (user !== undefined) await fireEvent.input(username()!, { target: { value: user } });
}

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
  document.title = '';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the form', () => {
  it('asks what the link is, then its view, with the token from the address', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    expect(calls.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}`, `${VIEW}?token=${TOKEN}`]);
    expect(document.title).toBe('Enter a password · Ada');
  });

  it('names what it stores, where, for whom and until when', async () => {
    serve(pending());
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    const summary = container.querySelector('dl')!.textContent ?? '';
    for (const part of ['acme', 'acme.example', 'Alice', '10:59 UTC']) {
      expect(summary).toContain(part);
    }
    expect(container.textContent).toContain('This goes straight to Ada’s credential store');
  });

  it('takes the password as a password, with a reveal, and the username as a username', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    expect(password().type).toBe('password');
    expect(password().autocomplete).toBe('current-password');
    expect(username()!.autocomplete).toBe('username');
    await fireEvent.click(screen.getByRole('button', { name: /show/i }));
    expect(password().type).toBe('text');
  });

  it('has no username field unless the link asks for one', async () => {
    serve(pending({ ...CREDENTIAL, asks_username: false }));
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    expect(username()).toBeNull();
  });

  it('says an existing credential is updated, and that an empty username keeps the stored one', async () => {
    serve(pending({ ...CREDENTIAL, existing: true, username_set: true, hosts: [] }));
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('Update a password'));
    expect(container.textContent).toContain('Leave it empty to keep the stored one.');
    expect(container.querySelector('dl')!.textContent).toContain('No site yet');
  });

  it('shows the caution a link not asked for cleanly carries, and none otherwise', async () => {
    serve(pending(CREDENTIAL, 'I sent this partway through other work.'));
    const cautioned = render(Page);
    await screen.findByText('I sent this partway through other work.');
    expect(cautioned.container.querySelector('.ui-alert')).not.toBeNull();
    cleanup();
    serve(pending());
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    expect(container.querySelector('.ui-alert')).toBeNull();
  });
});

describe('saving', () => {
  it('posts the token, every field and the view’s CSRF token, then says it is saved', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('s3cret value', 'alice-at-acme');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe('Saved'));
    const [post] = posts();
    expect(post.url).toBe(VIEW);
    expect(post.init.headers).toMatchObject({
      'Content-Type': 'application/json',
      'X-CSRF-Token': 'csrf-1',
    });
    expect(sent(post)).toEqual({
      token: TOKEN,
      action: 'save',
      value: 's3cret value',
      username: 'alice-at-acme',
    });
    expect(screen.getByText(/The password for acme is stored/)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('s3cret value');
  });

  it('sends an empty username when the link asked for none', async () => {
    serve(pending({ ...CREDENTIAL, asks_username: false }));
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('s3cret');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe('Saved'));
    expect(sent(posts()[0]).username).toBe('');
  });

  it('shows a refused password beside its field, clears it, and keeps the username', async () => {
    serve(pending(), [
      [
        400,
        {
          state: 'retry',
          field: 'value',
          message: 'The password cannot start or end with whitespace.',
          tries_left: 4,
        },
      ],
      [200, { state: 'stored' }],
    ]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill(' padded ', 'alice-at-acme');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('The password cannot start or end with whitespace. 4 tries left.');
    expect(heading()).toBe('Enter a password');
    expect(password().value).toBe('');
    expect(password().getAttribute('aria-invalid')).toBe('true');
    expect(username()!.value).toBe('alice-at-acme');
    expect(document.body.textContent).not.toContain(' padded ');
    await fill('fixed');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe('Saved'));
  });

  it('puts a refusal about neither field above the form', async () => {
    serve(pending(), [
      [400, { state: 'retry', field: null, message: 'Something about the site.', tries_left: 1 }],
    ]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('x');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Something about the site. 1 try left.');
    expect(password().getAttribute('aria-invalid')).not.toBe('true');
  });
});

describe('cancelling', () => {
  it('posts the cancel with empty fields and says nothing was stored', async () => {
    serve(pending(), [[200, { state: 'cancelled', bot_name: 'Ada' }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('typed but not sent');
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel this link' }));
    await waitFor(() => expect(heading()).toBe('Link cancelled'));
    expect(sent(posts()[0])).toEqual({ token: TOKEN, action: 'cancel', value: '', username: '' });
    expect(screen.getByText(/Nothing was stored/)).toBeInTheDocument();
  });
});

describe('every state has its own heading and words', () => {
  it.each([
    [
      [400, { state: 'dead', bot_name: 'Ada' }],
      'This link has expired or was already used',
      'Ask Ada for a new one.',
    ],
    [
      [403, { state: 'other_account', bot_name: 'Ada' }],
      'This link belongs to another account',
      'Sign out first',
    ],
    [[500, { nonsense: true }], 'Something went wrong', 'Try again in a moment.'],
  ] as [Reply, string, string][])('the view: %#', async (view, title, words) => {
    serve(view);
    render(Page);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
  });

  it.each([
    ['closed', 'This link is closed', 'It failed too many times'],
    ['dead', 'This link has expired or was already used', 'Ask Ada for a new one.'],
    ['other_account', 'This link belongs to another account', 'Sign out first'],
    ['expired', 'This form expired', 'Nothing was stored'],
    ['invalid_request', 'This form was interrupted', 'Nothing was stored'],
    ['error', 'Something went wrong', 'Nothing was stored'],
  ])('the answer: %s', async (state, title, words) => {
    serve(pending(), [[400, { state, bot_name: 'Ada' }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('x');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
    expect(document.title).toBe(`${title} · Ada`);
  });

  it('opens the form again after it expired', async () => {
    serve(pending(), [[403, { state: 'expired', bot_name: 'Ada' }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    await fill('x');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe('This form expired'));
    await fireEvent.click(screen.getByRole('button', { name: 'Open the form again' }));
    await waitFor(() => expect(heading()).toBe('Enter a password'));
  });

  it('says a lost answer may not have saved anything, without trying again by itself', async () => {
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Promise.reject(new TypeError('offline'))),
    );
    await fill('x');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Ada'));
    expect(screen.getByText(/may not have been saved/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Open the link again' })).toBeInTheDocument();
  });

  it('words a dead lookup the same, and asks no view', async () => {
    serve(pending(), [], [404, { state: 'dead', bot_name: 'Ada', mark: null, csrf: 'c' }]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('This link has expired or was already used'));
    expect(screen.getByText('Ask Ada for a new one.')).toBeInTheDocument();
    expect(calls.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}`]);
  });
});

describe('the link user’s language', () => {
  const POLISH = {
    'page.secret.enter_heading': 'Wpisz hasło',
    'page.secret.credential': 'Dane logowania',
    'page.secret.password': 'Hasło',
    'page.secret.save': 'Zapisz',
    'page.secret.cancelled_heading': 'Link anulowany',
    'page.secret.tries_left_other': 'Pozostało prób: {count}.',
    'page.public.dark_mode': 'Przełącz na tryb ciemny',
    'page.public.light_mode': 'Przełącz na tryb jasny',
  };
  const CAUTION = 'Ten link został wysłany w trakcie innej pracy.';

  function polish(): Reply {
    const [status, body] = pending(CREDENTIAL, CAUTION);
    return [status, { ...(body as object), lang: 'pl', strings: POLISH }];
  }

  it('draws the page in the strings the answer carried and marks the document', async () => {
    serve(polish());
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('Wpisz hasło'));
    expect(container.querySelector('dl')!.textContent).toContain('Dane logowania');
    expect(screen.getByRole('button', { name: 'Zapisz' })).toBeInTheDocument();
    expect(screen.getByText(CAUTION)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Przełącz na tryb/ })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('pl');
    // A string with no row reads as its English.
    expect(screen.getByRole('button', { name: 'Cancel this link' })).toBeInTheDocument();
  });

  it('counts the tries left in the strings, beside the server’s own sentence', async () => {
    serve(polish(), [
      [
        400,
        {
          state: 'retry',
          field: 'value',
          message: 'The password cannot be empty.',
          tries_left: 3,
          lang: 'pl',
          strings: POLISH,
        },
      ],
    ]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Wpisz hasło'));
    await fill('x', 'u');
    await fireEvent.click(screen.getByRole('button', { name: 'Zapisz' }));
    await screen.findByText('The password cannot be empty. Pozostało prób: 3.');
  });

  it('keeps the page’s language when a later answer carries none', async () => {
    serve(polish(), [[400, { state: 'dead', bot_name: 'Ada', lang: 'en' }]]);
    render(Page);
    await waitFor(() => expect(heading()).toBe('Wpisz hasło'));
    await fill('x', 'u');
    await fireEvent.click(screen.getByRole('button', { name: 'Zapisz' }));
    await waitFor(() => expect(heading()).toBe('This link has expired or was already used'));
    expect(document.documentElement.lang).toBe('pl');
  });

  it('stays English without strings', async () => {
    document.documentElement.lang = 'en';
    serve(pending());
    render(Page);
    await waitFor(() => expect(heading()).toBe('Enter a password'));
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('en');
  });
});
