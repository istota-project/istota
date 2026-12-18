/**
 * Where the iOS app's exchange lands (`routes/(public)/auth/mobile/complete`).
 * The app's view runs no script; a browser that opens the address gets the
 * old card's sentence in the sheet's frame. Named without the `+` for the
 * reason `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';
import Page from './+page.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';

let urls: string[] = [];

beforeEach(() => {
  document.title = '';
  document.head.innerHTML =
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function serve(response: () => Promise<Response>) {
  urls = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      urls.push(url);
      return response();
    }),
  );
}

describe('the iOS app’s last page', () => {
  it('says the sign-in was received, in the sheet, and posts nothing', async () => {
    serve(
      async () =>
        new Response(JSON.stringify({ state: 'ok', bot_name: 'Ada', mark: null, sheet: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    );
    render(Page);
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 1 }).textContent?.trim()).toBe(
        'Return to the Istota app',
      ),
    );
    expect(screen.getByText('Your sign-in has been received.')).toBeTruthy();
    expect(urls).toEqual(['/public/api/context?page=mobile-complete']);
    expect(document.querySelector('meta[name="viewport"]')?.getAttribute('content')).toBe(
      VIEWPORT_LOCKED,
    );
    expect(document.title).toBe('Return to the Istota app · Ada');
  });

  it('says the same with no answer from the server', async () => {
    serve(async () => {
      throw new TypeError('offline');
    });
    render(Page);
    await screen.findByText('Your sign-in has been received.');
  });
});
