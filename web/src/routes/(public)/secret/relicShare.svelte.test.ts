/**
 * A link that shares a relic, signed out (`routes/(public)/secret`): what it
 * shows before the tap, and what the tap sends. The server's JSON is the
 * boundary, so `fetch` is the one thing mocked.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent } from '@testing-library/svelte';
import { page } from '../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';

const TOKEN = 'tok-share';
const LOOKUP = '/public/api/secret-link';
const ADDRESS = 'https://istota.example.invalid/r/abc';
const COMMON = { bot_name: 'Ada', mark: null, csrf: 'csrf-1' };

type Reply = [number, unknown];
let calls: { url: string; init: RequestInit }[] = [];

function pending(relic: object = {}, more: object = {}): Reply {
  return [
    200,
    {
      state: 'pending',
      ...COMMON,
      relic: {
        title: 'Trip plan',
        preview: '/istota/relics/preview/key/',
        source: '/istota/relics/preview/key/source',
        shared: false,
        ...relic,
      },
      expires: '10:59 UTC',
      caution: null,
      ...more,
    },
  ];
}

const SHARED: Reply = [200, { state: 'shared', address: ADDRESS, sent: true }];

function serve(view: Reply, ...answers: Reply[]) {
  calls = [];
  const queue = [...answers];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
      const [status, body] = url.startsWith(LOOKUP)
        ? [200, { state: 'live', intent: 'relic_share', ...COMMON }]
        : (init.method ?? 'GET') === 'GET'
          ? view
          : (queue.shift() ?? [500, { state: 'error' }]);
      return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }),
  );
}

const posts = () => calls.filter((c) => c.init.method === 'POST');
const heading = () => screen.getByRole('heading', { level: 1 }).textContent?.trim();
const shareButton = () => screen.findByRole('button', { name: 'Share' });

beforeEach(() => {
  page.url = new URL(`http://localhost/secret?token=${TOKEN}`);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('before the tap', () => {
  it('shows what would be shared and what that means, and sends nothing', async () => {
    serve(pending({}, { caution: 'Only continue if you want this.' }));
    render(Page);
    await shareButton();
    expect(heading()).toBe('Share this page');
    expect(screen.getByText('Trip plan')).toBeInTheDocument();
    expect(screen.getByText('10:59 UTC')).toBeInTheDocument();
    expect(screen.getByText('Only continue if you want this.')).toBeInTheDocument();
    expect(screen.getByText(/Anyone with the link can open it/)).toBeInTheDocument();
    expect(screen.getByText(/Whatever Ada saves here later is visible/)).toBeInTheDocument();
    for (const [name, address] of [
      ['Open the page', '/istota/relics/preview/key/'],
      ['View source', '/istota/relics/preview/key/source'],
    ]) {
      expect(screen.getByRole('link', { name })).toHaveAttribute('href', address);
      expect(screen.getByRole('link', { name })).toHaveAttribute('rel', 'noopener noreferrer');
    }
    expect(screen.queryByText(/shared already/)).toBeNull();
    expect(posts()).toEqual([]);
  });

  it('says that a relic shared already keeps its link', async () => {
    serve(pending({ shared: true }));
    render(Page);
    expect(await screen.findByText(/keeps the same link/)).toBeInTheDocument();
  });
});

describe('the tap', () => {
  it('sends the defaults, once, and shows the address to copy', async () => {
    serve(pending(), SHARED);
    render(Page);
    await fireEvent.click(await shareButton());
    expect(await screen.findByDisplayValue(ADDRESS)).toBeInTheDocument();
    expect(heading()).toBe('The page is shared');
    expect(screen.getByRole('status')).toHaveTextContent('Ada sends it to your chat as well.');
    const [post, ...more] = posts();
    expect(more).toEqual([]);
    expect(JSON.parse(String(post.init.body))).toEqual({
      token: TOKEN,
      action: 'share',
      version: 'this',
      days: '30',
    });
    expect(new Headers(post.init.headers).get('X-CSRF-Token')).toBe('csrf-1');
  });

  it('sends what was chosen', async () => {
    serve(pending(), [200, { state: 'shared', address: ADDRESS, sent: false }]);
    render(Page);
    await shareButton();
    await fireEvent.click(screen.getByRole('radio', { name: /^This and later versions/ }));
    await fireEvent.click(screen.getByRole('radio', { name: 'Until I stop it' }));
    await fireEvent.click(await shareButton());
    expect(await screen.findByText(/Copy it now/)).toBeInTheDocument();
    expect(JSON.parse(String(posts()[0].init.body))).toMatchObject({
      version: 'later',
      days: 'none',
    });
  });

  it.each([
    ['changed', 409, 'The page has changed'],
    ['dead', 400, 'This link has expired or was already used'],
    ['other_account', 403, 'This link belongs to another account'],
    ['error', 500, 'Something went wrong'],
  ])('answered %s shows no address', async (state, status, title) => {
    serve(pending(), [status, { state }]);
    render(Page);
    await fireEvent.click(await shareButton());
    expect(await screen.findByRole('status')).toBeInTheDocument();
    expect(heading()).toBe(title);
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('shows only a web address', async () => {
    serve(pending(), [200, { state: 'shared', address: 'javascript:alert(1)', sent: true }]);
    render(Page);
    await fireEvent.click(await shareButton());
    await screen.findByRole('status');
    expect(heading()).toBe('Something went wrong');
  });

  it('can be the one that cancels', async () => {
    serve(pending(), [200, { state: 'cancelled' }]);
    render(Page);
    await shareButton();
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel this link' }));
    expect(await screen.findByText(/Nothing was shared/)).toBeInTheDocument();
    expect(JSON.parse(String(posts()[0].init.body)).action).toBe('cancel');
  });
});

it('is drawn in the user’s language', async () => {
  serve(
    pending(
      {},
      {
        lang: 'pl',
        strings: {
          'page.relic_share.share': 'Udostępnij',
          'page.relic_choices.days_30': '30 dni',
        },
      },
    ),
  );
  render(Page);
  expect(await screen.findByRole('button', { name: 'Udostępnij' })).toBeInTheDocument();
  expect(screen.getByRole('radio', { name: '30 dni' })).toBeInTheDocument();
});
