/**
 * The held-mail review link, signed out (`routes/(public)/secret`).
 *
 * The page reads the token from its address, asks what the link is (the
 * lookup, answered here as a live `draft_review` link and kept apart in
 * `lookups`), asks the view, and answers with the token, the action, the
 * digest of what it showed and the view's CSRF token. The credential link's
 * cases are in `credential.svelte.test.ts`. The server's JSON is the boundary, so `fetch` is the one thing
 * mocked. Named without the `+` for the reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';

const TOKEN = 'tok-123';

const PLAIN = {
  from: 'Istota (istota@example.com)',
  to: ['dana@example.org'],
  cc: ['sam@example.org'],
  bcc: ['records@example.net', 'hidden@example.net'],
  subject: 'Re: Thursday',
  hold_reason: 'untrusted_recipient',
  html: false,
  body: 'Thursday works.\n\nAlex',
  text: null,
  urls: [],
  attachments: ['agenda.pdf'],
  digest: 'digest-plain',
};

const HTML = {
  ...PLAIN,
  html: true,
  body: '<p>Thanks, your account is <b>active</b>.</p><img src="https://t.example/open.gif" width="1">',
  text: 'Thanks, your account is **active**.\n\nRead the [terms](https://example.org/terms).',
  urls: [
    { url: 'https://example.org/terms', kind: 'link' },
    { url: 'https://t.example/open.gif', kind: 'loaded' },
  ],
  digest: 'digest-html',
};

interface Call {
  url: string;
  init: RequestInit;
}
let calls: Call[] = [];
let lookups: Call[] = [];

const LOOKUP = '/public/api/secret-link';
const LIVE_DRAFT = {
  state: 'live',
  intent: 'draft_review',
  bot_name: 'Ada',
  mark: null,
  csrf: 'csrf-0',
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** The server: the lookup says a draft link, the view answers `view`, a POST `answer`. */
function serve(view: [number, unknown], answer: [number, unknown] = [200, { state: 'sent' }]) {
  calls = [];
  lookups = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      if (url.startsWith(LOOKUP)) {
        lookups.push({ url, init });
        return json(200, LIVE_DRAFT);
      }
      calls.push({ url, init });
      const [status, body] = (init.method ?? 'GET') === 'GET' ? view : answer;
      return json(status, body);
    }),
  );
}

const pending = (draft: unknown) =>
  [
    200,
    {
      state: 'pending',
      bot_name: 'Ada',
      mark: null,
      csrf: 'csrf-1',
      draft,
      expires: 'Sat 19 Dec, 10:59',
    },
  ] as [number, unknown];

function button(name: string) {
  return screen.getByRole('button', { name });
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
  document.title = '';
  document.documentElement.lang = 'en';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('a pending draft', () => {
  it('asks the view with the token from its address', async () => {
    serve(pending(PLAIN));
    render(Page);
    await screen.findByText('Re: Thursday');
    expect(lookups.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}`]);
    expect(calls[0].url).toBe(`/public/api/draft-review?token=${TOKEN}`);
    expect(calls[0].init.method).toBe('GET');
  });

  it('shows every recipient, Bcc in full, the subject, the body and the attachment', async () => {
    serve(pending(PLAIN));
    const { container } = render(Page);
    await screen.findByText('Re: Thursday');
    const text = container.textContent ?? '';
    for (const part of [
      'Istota (istota@example.com)',
      'dana@example.org',
      'sam@example.org',
      'records@example.net, hidden@example.net',
      'agenda.pdf',
      'Ada',
    ]) {
      expect(text).toContain(part);
    }
    expect(container.querySelector('.draft-body')?.textContent).toBe('Thursday works.\n\nAlex');
    expect(text).toContain('This link works once, until Sat 19 Dec, 10:59.');
  });

  it('heads the page once, says why the email is held, and titles the tab', async () => {
    serve(pending(PLAIN));
    const { container } = render(Page);
    await screen.findByText('Re: Thursday');
    expect(heading()).toBe('An email waiting for your approval');
    expect(screen.getByText('Held because a recipient is not on your trusted list.')).toBeVisible();
    // The card's own "Held for approval" head row is the chat's, not the page's.
    expect(container.textContent).not.toMatch(/held for approval/i);
    expect(document.title).toBe('An email waiting for your approval · Ada');
  });

  it('says so when every outbound email is held', async () => {
    serve(pending({ ...PLAIN, hold_reason: 'all_mode' }));
    render(Page);
    await screen.findByText('Held because every outbound message needs approval.');
  });

  it('offers full-size Send and Discard side by side at one weight, and no Edit', async () => {
    serve(pending(PLAIN));
    const { container } = render(Page);
    await screen.findByText('Re: Thursday');
    expect(button('Send')).toBeInTheDocument();
    expect(button('Discard')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
    // The page's row is the field tier, and neither button is the chat's small one.
    const row = container.querySelector('.draft-actions')!;
    expect(row.classList.contains('page-actions')).toBe(true);
    expect(row.classList.contains('control-row')).toBe(true);
    for (const name of ['Send', 'Discard']) {
      expect(button(name).className).not.toMatch(/\bsm\b|size-sm|btn-sm/);
      expect(button(name).classList.contains('draft-action')).toBe(true);
    }
  });

  it('renders what the server sent as text, never as markup', async () => {
    serve(pending({ ...PLAIN, subject: '<b>bold</b>', body: '<img src=x onerror=alert(1)>' }));
    const { container } = render(Page);
    await screen.findByText('<b>bold</b>');
    expect(container.querySelector('img[src="x"]')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });
});

describe('an HTML draft', () => {
  it('renders its text as the mail card does, not as raw markdown', async () => {
    serve(pending(HTML));
    const { container } = render(Page);
    await screen.findByText('Addresses this email loads or links to');
    const text = container.querySelector('.draft-text')!;
    expect(text.querySelector('strong')?.textContent).toBe('active');
    expect(text.textContent).not.toContain('**');
    expect(text.textContent).not.toContain('](');
    // A labelled link names where it goes.
    expect(text.textContent).toContain('example.org');
  });

  it('labels each address with what it is, loads first, as text', async () => {
    serve(pending(HTML));
    const { container } = render(Page);
    await screen.findByText('Addresses this email loads or links to');
    const rows = [...container.querySelectorAll('.draft-urls li')].map((li) =>
      li.textContent?.replace(/\s+/g, ' ').trim(),
    );
    expect(rows).toEqual([
      'Loaded when opened https://t.example/open.gif',
      'Link https://example.org/terms',
    ]);
    expect(container.textContent?.replace(/\s+/g, ' ')).toContain(
      'can tell its sender it was read',
    );
    // Never a link: opening one is what a tracking address waits for.
    expect(container.querySelector('.draft-urls a')).toBeNull();
    const source = container.querySelector('details .draft-source');
    expect(source?.textContent).toBe(HTML.body);
    expect(container.querySelector('img[src="https://t.example/open.gif"]')).toBeNull();
  });
});

describe('answering', () => {
  it.each([
    [
      'Send',
      'send',
      'sent',
      'Email sent',
      'Sent “Re: Thursday” to dana@example.org, sam@example.org.',
    ],
    [
      'Discard',
      'discard',
      'discarded',
      'Email discarded',
      'Discarded “Re: Thursday”. Nothing was sent to dana@example.org, sam@example.org.',
    ],
  ])(
    '%s posts the token, the action, the digest and the CSRF token, then says what was answered',
    async (label, action, state, title, words) => {
      serve(pending(PLAIN), [200, { state, bot_name: 'Ada' }]);
      render(Page);
      await screen.findByText('Re: Thursday');
      await fireEvent.click(button(label));
      await screen.findByText(words);
      expect(heading()).toBe(title);
      expect(document.title).toBe(`${title} · Ada`);
      // Bcc is never named in the result, as the card's To line never was.
      expect(screen.getByText(words).textContent).not.toContain('records@example.net');
      const post = calls.find((c) => c.init.method === 'POST')!;
      expect(post.url).toBe('/public/api/draft-review');
      expect(JSON.parse(post.init.body as string)).toEqual({
        token: TOKEN,
        action,
        digest: 'digest-plain',
      });
      const headers = post.init.headers as Record<string, string>;
      expect(headers['X-CSRF-Token']).toBe('csrf-1');
      expect(headers['Content-Type']).toBe('application/json');
      expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
    },
  );

  it.each([
    ['Send', 'sent', 'Sent the email to dana@example.org, sam@example.org.'],
    [
      'Discard',
      'discarded',
      'Discarded the email. Nothing was sent to dana@example.org, sam@example.org.',
    ],
  ])('%s of a draft with no subject says "the email"', async (label, state, words) => {
    serve(pending({ ...PLAIN, subject: '' }), [200, { state, bot_name: 'Ada' }]);
    render(Page);
    await screen.findByText('(no subject)');
    await fireEvent.click(button(label));
    await screen.findByText(words);
  });

  it('draws a result with no empty head row above its text', async () => {
    serve(pending(PLAIN), [200, { state: 'sent', bot_name: 'Ada' }]);
    const { container } = render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Send'));
    await waitFor(() => expect(heading()).toBe('Email sent'));
    // An Alert given a title or actions draws a head row; the heading has the title.
    expect(container.querySelector('.ui-alert')).not.toBeNull();
    expect(container.querySelector('.ui-alert-head')).toBeNull();
  });

  it('offers to read a changed draft again, and reads it', async () => {
    serve(pending(PLAIN), [409, { state: 'changed', bot_name: 'Ada' }]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Send'));
    await waitFor(() => expect(heading()).toBe('This email changed'));
    const before = calls.length;
    await fireEvent.click(button('Read it again'));
    await waitFor(() => expect(calls.length).toBe(before + 1));
    await screen.findByText('Re: Thursday');
    expect(heading()).toBe('An email waiting for your approval');
  });
});

describe('every state has its own heading and words', () => {
  it.each([
    [[404, { state: 'dead', bot_name: 'Ada' }], 'This link can’t be used', 'already used'],
    [
      [200, { state: 'resolved', bot_name: 'Ada' }],
      'This email isn’t waiting any more',
      'already sent or discarded',
    ],
    [
      [403, { state: 'other_account', bot_name: 'Ada' }],
      'This link belongs to another account',
      'Sign out first',
    ],
    [[500, { nonsense: true }], 'Something went wrong', 'Try again in a moment.'],
  ] as [[number, unknown], string, string][])('the view: %#', async (view, title, words) => {
    serve(view);
    render(Page);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
  });

  it('words a dead link without asking for a new one or saying what became of the email', async () => {
    serve([404, { state: 'dead', bot_name: 'Ada' }]);
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('This link can’t be used'));
    const text = container.textContent ?? '';
    expect(text).toContain('It was already used, or it has expired.');
    expect(text).toContain('notification bell');
    expect(text).toContain('!drafts');
    expect(text).not.toMatch(/new one|was sent|was discarded/i);
  });

  it.each([
    ['changed_while_sending', 'This email changed', 'nothing was sent. This link is used up'],
    ['send_failed', 'This email couldn’t be sent', 'this link is used up'],
    ['sent_unrecorded', 'Sent, but not recorded', 'Do not send it again.'],
    ['resolved', 'This email isn’t waiting any more', 'answered somewhere else'],
    ['expired', 'This page was interrupted', 'Nothing was sent or discarded'],
    ['dead', 'This link can’t be used', 'already used'],
  ])('the answer: %s', async (state, title, words) => {
    serve(pending(PLAIN), [409, { state, bot_name: 'Ada' }]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Send'));
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
    expect(document.title).toBe(`${title} · Ada`);
  });

  it('says the server could not be reached, and tries again', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Promise.reject(new TypeError('offline'))),
    );
    render(Page);
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Istota'));
    serve(pending(PLAIN));
    await fireEvent.click(button('Try again'));
    await screen.findByText('Re: Thursday');
  });

  it('asks nothing without a token', async () => {
    page.url = new URL('http://localhost/secret');
    serve(pending(PLAIN));
    render(Page);
    await waitFor(() => expect(heading()).toBe('This link has expired or was already used'));
    expect(calls).toEqual([]);
    expect(lookups).toEqual([]);
  });
});

describe('the link user’s language', () => {
  const POLISH = {
    'page.draft_review.pending_heading': 'E-mail czekający na Twoją zgodę',
    'page.draft_review.held_because': 'Wstrzymany, ponieważ {reason}.',
    'page.draft_review.expires': 'Ten link działa raz, do {expires}.',
    'page.draft_review.dead_heading': 'Tego linku nie można użyć',
    'page.draft_review.discarded_heading': 'E-mail odrzucony',
    'page.draft_review.discarded_body': 'Odrzucono {email}. Nic nie wysłano do {recipients}.',
    'page.draft_review.email_named': '„{subject}”',
    'page.draft_card.subject': 'Temat',
    'page.draft_card.send': 'Wyślij',
    'page.draft_card.discard': 'Odrzuć',
    'page.hold_reason.untrusted_recipient': 'odbiorcy nie ma na Twojej liście zaufanych',
    'page.public.dark_mode': 'Przełącz na tryb ciemny',
    'page.public.light_mode': 'Przełącz na tryb jasny',
  };

  const polish = (draft: unknown) => {
    const [status, body] = pending(draft);
    return [
      status,
      { ...(body as object), lang: 'pl', strings: POLISH, expires: 'sob. 19 gru, 11:59' },
    ] as [number, unknown];
  };

  it('draws the page in the strings the answer carried and marks the document', async () => {
    serve(polish(PLAIN));
    const { container } = render(Page);
    await screen.findByText('Re: Thursday');
    expect(heading()).toBe('E-mail czekający na Twoją zgodę');
    expect(
      screen.getByText('Wstrzymany, ponieważ odbiorcy nie ma na Twojej liście zaufanych.'),
    ).toBeVisible();
    expect(container.textContent).toContain('Ten link działa raz, do sob. 19 gru, 11:59.');
    expect(container.querySelector('.draft-fields')!.textContent).toContain('Temat');
    expect(button('Wyślij')).toBeInTheDocument();
    expect(button('Odrzuć')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Przełącz na tryb/ })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('pl');
    expect(document.title).toBe('E-mail czekający na Twoją zgodę · Ada');
    // The draft's own words are never translated.
    expect(container.querySelector('.draft-body')?.textContent).toBe('Thursday works.\n\nAlex');
  });

  it('words the result with the strings, filling in the draft', async () => {
    serve(polish(PLAIN), [
      200,
      { state: 'discarded', bot_name: 'Ada', lang: 'pl', strings: POLISH },
    ]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Odrzuć'));
    await screen.findByText(
      'Odrzucono „Re: Thursday”. Nic nie wysłano do dana@example.org, sam@example.org.',
    );
    expect(heading()).toBe('E-mail odrzucony');
  });

  it('keeps the page’s language when a later answer carries none', async () => {
    serve(polish(PLAIN), [404, { state: 'dead', bot_name: 'Ada', lang: 'en' }]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Wyślij'));
    await waitFor(() => expect(heading()).toBe('Tego linku nie można użyć'));
    expect(document.documentElement.lang).toBe('pl');
  });

  it('stays English, and leaves the document English, without strings', async () => {
    serve(pending(PLAIN));
    render(Page);
    await screen.findByText('Re: Thursday');
    expect(heading()).toBe('An email waiting for your approval');
    expect(button('Send')).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('en');
  });
});

describe('the route’s own states in the link’s language', () => {
  const ROUTE_POLISH = {
    'page.secret_route.dead_heading': 'Ten link wygasł lub został już użyty',
    'page.secret_route.dead_body': 'Poproś {bot_name} o nowy.',
    'page.secret_route.error_heading': 'Coś poszło nie tak',
    'page.secret_route.error_body': 'Spróbuj ponownie za chwilę.',
    'page.secret_route.try_again': 'Spróbuj ponownie',
    'page.public.dark_mode': 'Przełącz na tryb ciemny',
    'page.public.light_mode': 'Przełącz na tryb jasny',
  };

  /** The server: every lookup answers `answer`, recorded in `lookups`. */
  function lookupAnswers(status: number, answer: unknown) {
    lookups = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit = {}) => {
        lookups.push({ url, init });
        return json(status, answer);
      }),
    );
  }

  it('forwards the address’s hint and words a dead link in the strings it got back', async () => {
    page.url = new URL(`http://localhost/secret?token=${TOKEN}&lang=pl`);
    lookupAnswers(404, { state: 'dead', bot_name: 'Ada', lang: 'pl', strings: ROUTE_POLISH });
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('Ten link wygasł lub został już użyty'));
    expect(lookups.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}&lang=pl`]);
    expect(container.textContent).toContain('Poproś Ada o nowy.');
    expect(screen.getByRole('button', { name: /Przełącz na tryb/ })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('pl');
    expect(document.title).toBe('Ten link wygasł lub został już użyty · Ada');
  });

  it('words an error and its button in the strings, and tries again', async () => {
    page.url = new URL(`http://localhost/secret?token=${TOKEN}&lang=pl`);
    lookupAnswers(400, {
      state: 'invalid_request',
      bot_name: 'Ada',
      lang: 'pl',
      strings: ROUTE_POLISH,
    });
    render(Page);
    await waitFor(() => expect(heading()).toBe('Coś poszło nie tak'));
    expect(screen.getByText('Spróbuj ponownie za chwilę.')).toBeInTheDocument();
    await fireEvent.click(button('Spróbuj ponownie'));
    await waitFor(() => expect(lookups.length).toBe(2));
  });

  it('stays English, and leaves the document English, when the server cannot be reached', async () => {
    page.url = new URL(`http://localhost/secret?token=${TOKEN}&lang=pl`);
    lookups = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        lookups.push({ url, init: {} });
        throw new TypeError('offline');
      }),
    );
    render(Page);
    await waitFor(() => expect(heading()).toBe('Couldn’t reach Istota'));
    expect(lookups.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}&lang=pl`]);
    expect(screen.getByText('Check the connection and try again.')).toBeInTheDocument();
    expect(button('Try again')).toBeInTheDocument();
    expect(document.documentElement.lang).toBe('en');
  });

  it('stays English with no strings, and sends no hint the address did not carry', async () => {
    lookupAnswers(404, { state: 'dead', bot_name: 'Ada', lang: 'en' });
    const { container } = render(Page);
    await waitFor(() => expect(heading()).toBe('This link has expired or was already used'));
    expect(lookups.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}`]);
    expect(container.textContent).toContain('Ask Ada for a new one.');
    expect(document.documentElement.lang).toBe('en');
  });

  it('leaves a live link’s strings to its own page', async () => {
    page.url = new URL(`http://localhost/secret?token=${TOKEN}&lang=de`);
    serve(pending(PLAIN));
    render(Page);
    await screen.findByText('Re: Thursday');
    expect(lookups.map((c) => c.url)).toEqual([`${LOOKUP}?token=${TOKEN}&lang=de`]);
    expect(heading()).toBe('An email waiting for your approval');
    expect(document.documentElement.lang).toBe('en');
  });
});
