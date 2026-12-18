/**
 * The signed-out error page an OAuth callback redirects to
 * (`routes/(public)/auth/error`): a fixed code in `reason`, worded here, and
 * nothing else from the address shown. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';
import { page } from '../../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';

function open(reason: string) {
  page.url = new URL(`http://localhost/istota/auth/error?reason=${encodeURIComponent(reason)}`);
  vi.stubGlobal(
    'fetch',
    vi.fn(
      async () =>
        new Response(JSON.stringify({ state: 'ok', bot_name: 'Ada', mark: null }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
    ),
  );
  render(Page);
}

function heading() {
  return screen.getByRole('heading', { level: 1 }).textContent?.trim();
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the error page', () => {
  it.each([
    ['google_not_connected', 'Google wasn’t connected', 'Ask Ada for a new link to try again.'],
    ['google_unavailable', 'Google isn’t set up here', 'Ask whoever runs Ada to set up Google'],
  ])('words %s', async (reason, title, words) => {
    open(reason);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeTruthy();
    expect(document.title).toBe(`${title} · Ada`);
  });

  it('gives a code it does not know the general sentence and never shows the code', async () => {
    const reason = '<b>provider said access_denied</b>';
    open(reason);
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(document.body.textContent).not.toContain('access_denied');
  });
});
