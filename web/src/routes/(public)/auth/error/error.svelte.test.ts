/**
 * The signed-out error page an OAuth callback redirects to
 * (`routes/(public)/auth/error`): a fixed code in `reason`, worded here, and
 * nothing else from the address shown. Named without the `+` for the reason
 * `layout.svelte.test.ts` gives.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup, screen, waitFor } from '@testing-library/svelte';
import { page } from '../../../../../vitest-stubs/app-state.svelte';
import Page from './+page.svelte';
import { VIEWPORT_LOCKED } from '$lib/zoomPin';

const VIEWPORT = 'width=device-width, initial-scale=1, viewport-fit=cover';

function open(reason: string, context: Record<string, unknown> = {}) {
  page.url = new URL(`http://localhost/istota/auth/error?reason=${encodeURIComponent(reason)}`);
  vi.stubGlobal(
    'fetch',
    vi.fn(
      async () =>
        new Response(JSON.stringify({ state: 'ok', bot_name: 'Ada', mark: null, ...context }), {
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

function retry() {
  return screen.queryByRole('link', { name: 'Try signing in again' });
}

beforeEach(() => {
  document.head.innerHTML = `<meta name="viewport" content="${VIEWPORT}">`;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the error page', () => {
  it('tries again with the landing key the server recorded', async () => {
    open('sign_in_declined', { next: 'google-connect' });
    await waitFor(() => expect(retry()?.getAttribute('href')).toBe('/login?next=google-connect'));
  });

  it.each([
    ['google_not_connected', 'Google wasn’t connected', 'Ask Ada for a new link to try again.'],
    ['google_unavailable', 'Google isn’t set up here', 'Ask whoever runs Ada to set up Google'],
  ])('words %s with no sign-in link', async (reason, title, words) => {
    open(reason);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(new RegExp(words))).toBeTruthy();
    expect(document.title).toBe(`${title} · Ada`);
    expect(retry()).toBeNull();
  });

  it.each([
    [
      'sign_in_expired',
      'Sign-in could not be completed',
      'This sign-in link has expired, or your browser did not send the cookie that started it. Please sign in again.',
    ],
    [
      'sign_in_declined',
      'Sign-in was declined',
      'The identity provider did not authorise this sign-in.',
    ],
    [
      'sign_in_unavailable',
      'Sign-in is temporarily unavailable',
      'Could not reach the identity provider. Please try again shortly.',
    ],
    [
      'identity_unverified',
      'Identity verification failed',
      'The identity provider did not confirm who signed in. Please try again shortly.',
    ],
    [
      'user_not_configured',
      'Access denied',
      'This user is not configured. Ask whoever runs Ada to add you.',
    ],
    ['sign_in_failed', 'Sign-in failed', 'Sign-in could not be completed.'],
  ])('words %s and offers sign-in again', async (reason, title, words) => {
    open(reason);
    await waitFor(() => expect(heading()).toBe(title));
    expect(screen.getByText(words)).toBeTruthy();
    expect(document.title).toBe(`${title} · Ada`);
    const link = retry();
    expect(link?.getAttribute('href')).toBe('/login');
    expect(link?.hasAttribute('data-sveltekit-reload')).toBe(true);
  });

  it('gives a code it does not know the general sentence and never shows the code', async () => {
    const reason = '<b>provider said access_denied</b>';
    open(reason);
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
    expect(document.body.textContent).not.toContain('access_denied');
    expect(retry()).toBeNull();
  });

  it('gives a missing reason the general sentence', async () => {
    page.url = new URL('http://localhost/istota/auth/error');
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('{}', { status: 502 })),
    );
    render(Page);
    await waitFor(() => expect(heading()).toBe('Something went wrong'));
  });

  it('locks the viewport in the iOS app’s sheet', async () => {
    open('sign_in_expired', { sheet: true });
    await waitFor(() => expect(heading()).toBe('Sign-in could not be completed'));
    expect(document.querySelector('meta[name="viewport"]')?.getAttribute('content')).toBe(
      VIEWPORT_LOCKED,
    );
  });

  it('leaves the viewport alone outside the sheet', async () => {
    open('sign_in_expired');
    await waitFor(() => expect(heading()).toBe('Sign-in could not be completed'));
    expect(document.querySelector('meta[name="viewport"]')?.getAttribute('content')).toBe(VIEWPORT);
  });
});
