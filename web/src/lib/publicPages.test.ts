/**
 * The bare-page list: what the root layout and the service worker leave alone.
 *
 * `PUBLIC_PAGES` is held equal to `routes/(public)/`, so a signed-out route
 * added there without being listed fails here rather than booting into the
 * identity gate, which would send a signed-out reader to the login page.
 */
import { describe, it, expect } from 'vitest';
import { readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PUBLIC_PAGES, isPublicPage, rendersBare } from './publicPages';

const ROUTES = resolve(dirname(fileURLToPath(import.meta.url)), '../routes/(public)');

/**
 * Every directory under `dir` holding a `+page.svelte`, as a route path. A
 * parameter directory (`[request]`) is its parent's path: the page is listed by
 * the part of its address that is fixed, and matches anything under it.
 */
function pageRoutes(dir: string, path = ''): string[] {
  const entries = readdirSync(dir, { withFileTypes: true });
  const own = entries.some((entry) => entry.isFile() && entry.name === '+page.svelte');
  const below = entries
    .filter((entry) => entry.isDirectory())
    .flatMap((entry) =>
      pageRoutes(
        join(dir, entry.name),
        entry.name.startsWith('[') ? path : `${path}/${entry.name}`,
      ),
    );
  return own ? [path, ...below] : below;
}

describe('the signed-out pages', () => {
  it('are exactly the routes in routes/(public)/', () => {
    expect([...PUBLIC_PAGES].sort()).toEqual(pageRoutes(ROUTES).sort());
  });

  it('match a page and what is under it, not a name that starts the same', () => {
    expect(isPublicPage('/istota/secret', '/istota')).toBe(true);
    expect(isPublicPage('/istota/secret/', '/istota')).toBe(true);
    expect(isPublicPage('/istota/secrets', '/istota')).toBe(false);
    expect(isPublicPage('/secret', '/istota')).toBe(false);
  });

  it('name a nested page alone, not the server routes beside it', () => {
    expect(isPublicPage('/istota/google/connected', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/error', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/reset', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/sign-in-code', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/set-password', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/local', '/istota')).toBe(true);
    expect(isPublicPage('/istota/google/connect', '/istota')).toBe(false);
    expect(isPublicPage('/istota/google/callback', '/istota')).toBe(false);
  });

  it('take the iOS app’s two pages, any request id, and not its handoff calls', () => {
    expect(isPublicPage('/istota/auth/mobile/authorize/abc_DEF-123', '/istota')).toBe(true);
    expect(isPublicPage('/istota/auth/mobile/complete', '/istota')).toBe(true);
    for (const call of ['requests', 'pair', 'exchange']) {
      expect(isPublicPage(`/istota/auth/mobile/${call}`, '/istota')).toBe(false);
    }
  });

  it('take the sign-in page, not the server routes that start the same', () => {
    expect(isPublicPage('/istota/login', '/istota')).toBe(true);
    expect(isPublicPage('/istota/logout', '/istota')).toBe(false);
  });
});

describe('what renders bare', () => {
  it('is setup and the signed-out pages', () => {
    expect(rendersBare('/istota/setup/', '/istota')).toBe(true);
    expect(rendersBare('/istota/secret', '/istota')).toBe(true);
    expect(rendersBare('/istota/chat', '/istota')).toBe(false);
    expect(rendersBare('/istota/setupx/', '/istota')).toBe(false);
  });
});
