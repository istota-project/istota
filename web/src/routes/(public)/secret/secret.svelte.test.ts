/**
 * The held-mail review link, signed out (`routes/(public)/secret`).
 *
 * The page reads the token from its address, asks the view, and answers with
 * the token, the action, the digest of what it showed and the view's CSRF
 * token. The server's JSON is the boundary, so `fetch` is the one thing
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
  body: '<p>Thanks</p><img src="https://t.example/open.gif" width="1">',
  text: 'Thanks',
  urls: ['https://t.example/open.gif', 'https://example.org/terms'],
  digest: 'digest-html',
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

/** The server: the view answers `view`, a POST answers `answer`. */
function serve(view: [number, unknown], answer: [number, unknown] = [200, { state: 'sent' }]) {
  calls = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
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

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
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

  it('offers Send and Discard, and no Edit', async () => {
    serve(pending(PLAIN));
    render(Page);
    await screen.findByText('Re: Thursday');
    expect(button('Send')).toBeInTheDocument();
    expect(button('Discard')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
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
  it('shows its text, then the addresses it reaches as text, then the source behind a disclosure', async () => {
    serve(pending(HTML));
    const { container } = render(Page);
    await screen.findByText('Addresses this email loads or links to');
    expect(container.querySelector('.draft-body')?.textContent).toBe('Thanks');
    const listed = [...container.querySelectorAll('.draft-urls li')].map((li) => li.textContent);
    expect(listed).toEqual(HTML.urls);
    // Never a link: opening one is what a tracking address waits for.
    expect(container.querySelector('.draft-urls a')).toBeNull();
    const source = container.querySelector('details .draft-source');
    expect(source?.textContent).toBe(HTML.body);
    expect(container.querySelector('img[src="https://t.example/open.gif"]')).toBeNull();
  });
});

describe('answering', () => {
  it.each([
    ['Send', 'send', 'sent', 'The email is on its way.'],
    ['Discard', 'discard', 'discarded', 'Nothing was sent.'],
  ])(
    '%s posts the token, the action, the digest and the CSRF token',
    async (label, action, state, words) => {
      serve(pending(PLAIN), [200, { state, bot_name: 'Ada' }]);
      render(Page);
      await screen.findByText('Re: Thursday');
      await fireEvent.click(button(label));
      await screen.findByText(new RegExp(words));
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

  it('offers to read a changed draft again, and reads it', async () => {
    serve(pending(PLAIN), [409, { state: 'changed', bot_name: 'Ada' }]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Send'));
    await screen.findByText('This email changed');
    const before = calls.length;
    await fireEvent.click(button('Read it again'));
    await waitFor(() => expect(calls.length).toBe(before + 1));
    await screen.findByText('Re: Thursday');
  });
});

describe('every state has its own words', () => {
  it.each([
    [
      [404, { state: 'dead', bot_name: 'Ada' }],
      'This link has expired or was already used',
      'Ask Ada for a new one.',
    ],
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
    await screen.findByText(title);
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
  });

  it.each([
    ['changed_while_sending', 'This email changed', 'nothing was sent. This link is used up'],
    ['send_failed', 'This email couldn’t be sent', 'still waiting for your approval'],
    ['sent_unrecorded', 'Sent, but not recorded', 'Do not send it again.'],
    ['resolved', 'This email isn’t waiting any more', 'answered somewhere else'],
    ['expired', 'This page was interrupted', 'Nothing was sent or discarded'],
    ['dead', 'This link has expired or was already used', 'Ask Ada for a new one.'],
  ])('the answer: %s', async (state, title, words) => {
    serve(pending(PLAIN), [409, { state, bot_name: 'Ada' }]);
    render(Page);
    await screen.findByText('Re: Thursday');
    await fireEvent.click(button('Send'));
    await screen.findByText(title);
    expect(screen.getByText(new RegExp(words))).toBeInTheDocument();
  });

  it('says the server could not be reached, and tries again', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Promise.reject(new TypeError('offline'))),
    );
    render(Page);
    await screen.findByText('Couldn’t reach Istota');
    serve(pending(PLAIN));
    await fireEvent.click(button('Try again'));
    await screen.findByText('Re: Thursday');
  });

  it('asks nothing without a token', async () => {
    page.url = new URL('http://localhost/secret');
    serve(pending(PLAIN));
    render(Page);
    await screen.findByText('This link has expired or was already used');
    expect(calls).toEqual([]);
  });
});
