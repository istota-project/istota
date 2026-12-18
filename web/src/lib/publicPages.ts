/**
 * The pages that render bare: no `/api/me`, no shell, no polls and no
 * service worker. The root layout and the worker both ask here, so the list
 * is one decision.
 *
 * Two kinds. The first-run setup page is served by the setup server before any
 * user exists. The signed-out pages are the routes in `routes/(public)/`, each
 * answered by the web server at its own address, a one-use link's or the end
 * of a sign-in (`webui/public_api.py`), with JSON calls through
 * `$lib/publicApi`. A test holds `PUBLIC_PAGES` equal to the routes there.
 *
 * Paths are under the app's base, which the caller passes: the layout has
 * `$app/paths`, the worker `$service-worker`.
 */

/** The signed-out routes, by path under the base. */
export const PUBLIC_PAGES = [
  '/secret',
  '/google/connected',
  '/auth/error',
  '/login',
  '/auth/sign-in-code',
  '/auth/reset',
  '/auth/set-password',
  '/auth/local',
  // The iOS app's pages. The approve page is one document for every request id
  // (`authorize/[request]`), so the entry is its parent and matches what is under it.
  '/auth/mobile/authorize',
  '/auth/mobile/complete',
] as const;

const SETUP_PAGE = '/setup';

function under(pathname: string, root: string): boolean {
  return pathname === root || pathname.startsWith(`${root}/`);
}

/** Whether `pathname` is a signed-out page: one the worker must never answer from a cache. */
export function isPublicPage(pathname: string, base: string): boolean {
  return PUBLIC_PAGES.some((page) => under(pathname, `${base}${page}`));
}

/** Whether the root layout renders `pathname` bare, ahead of the identity gate. */
export function rendersBare(pathname: string, base: string): boolean {
  return under(pathname, `${base}${SETUP_PAGE}`) || isPublicPage(pathname, base);
}
