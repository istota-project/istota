/**
 * The bare-page list: what the root layout and the service worker leave alone.
 *
 * `PUBLIC_PAGES` is held equal to `routes/(public)/`, so a signed-out route
 * added there without being listed fails here rather than booting into the
 * identity gate, which would send a signed-out reader to the login page.
 */
import { describe, it, expect } from 'vitest';
import { readdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PUBLIC_PAGES, isPublicPage, rendersBare } from './publicPages';

const ROUTES = resolve(dirname(fileURLToPath(import.meta.url)), '../routes/(public)');

describe('the signed-out pages', () => {
  it('are exactly the routes in routes/(public)/', () => {
    const routes = readdirSync(ROUTES, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => `/${entry.name}`)
      .sort();
    expect([...PUBLIC_PAGES].sort()).toEqual(routes);
  });

  it('match a page and what is under it, not a name that starts the same', () => {
    expect(isPublicPage('/istota/secret', '/istota')).toBe(true);
    expect(isPublicPage('/istota/secret/', '/istota')).toBe(true);
    expect(isPublicPage('/istota/secrets', '/istota')).toBe(false);
    expect(isPublicPage('/secret', '/istota')).toBe(false);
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
