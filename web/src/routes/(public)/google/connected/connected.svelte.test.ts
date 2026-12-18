/**
 * The end of a Google connection started from a link
 * (`routes/(public)/google/connected`): the bot's name from the context call,
 * and a sentence that names no account. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';

function serve(reply: (url: string) => Promise<Response>) {
  const fetch = vi.fn(reply);
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the connected page', () => {
  it('asks the context alone and says the connection is done', async () => {
    const fetch = serve(
      async () =>
        new Response(JSON.stringify({ state: 'ok', bot_name: 'Ada', mark: null }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    );
    render(Page);
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 1 }).textContent?.trim()).toBe(
        'Google connected',
      ),
    );
    expect(fetch.mock.calls.map((call) => call[0])).toEqual(['/public/api/context']);
    expect(screen.getByText('You can close this page and go back to the chat.')).toBeTruthy();
    expect(document.title).toBe('Google connected · Ada');
  });

  it('still says so when the context cannot be reached', async () => {
    serve(async () => {
      throw new TypeError('network');
    });
    render(Page);
    await waitFor(() =>
      expect(screen.getByText('You can close this page and go back to the chat.')).toBeTruthy(),
    );
  });
});
