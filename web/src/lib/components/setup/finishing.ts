/**
 * The Finishing screen's wait for the finished stack.
 *
 * Once `/finish` answers, the setup server exits and `istota-stack` installs
 * what it wrote and starts the stack, with nothing left to report progress.
 * The page polls the address the stack will answer at instead.
 */
import { limitRequest, POLL_TIMEOUT_MS } from '$lib/requestLimits';

export const POLL_INTERVAL_MS = 3000;
/** After this long the screen says so and names what to run on the server. */
export const LONG_WAIT_MS = 15 * 60 * 1000;

/** The login page, with the email filled in for the person who just set up. */
export function loginTarget(loginUrl: string, email: string): string {
  if (!email) return loginUrl;
  const join = loginUrl.includes('?') ? '&' : '?';
  return `${loginUrl}${join}email=${encodeURIComponent(email)}`;
}

/**
 * The setup state route beside the final address's login page. Resolved
 * against `loginUrl` itself, so it follows that address's base path.
 */
export function setupStateUrl(loginUrl: string): string | null {
  try {
    return new URL('api/setup/state', loginUrl).href;
  } catch {
    return null;
  }
}

/**
 * Whether the stack answers at the final address whose login page is `loginUrl`.
 *
 * It asks the setup state route, which the stack's web app answers with
 * `{phase: "configured"}` and the setup server with its own phases. Another
 * origin answers opaquely, so any answer there counts. The same origin is the
 * case where the setup page was opened at the final address, where the setup
 * server, until it exits, serves the same bundle, the prerendered sign-in page
 * included, so only `configured` counts as the stack being up.
 */
export async function stackAnswers(loginUrl: string): Promise<boolean> {
  const url = setupStateUrl(loginUrl);
  if (!url) return false;
  // The stack is starting, so a request can be left on a connection nobody answers.
  const { signal, release } = limitRequest({ timeoutMs: POLL_TIMEOUT_MS });
  const init: RequestInit = { cache: 'no-store', credentials: 'omit', signal };
  try {
    if (new URL(url).origin !== window.location.origin) {
      const resp = await fetch(url, { ...init, mode: 'no-cors' });
      return resp.type === 'opaque' || resp.ok;
    }
    const resp = await fetch(url, init);
    if (!resp.ok) return false;
    const body: unknown = await resp.json();
    return (
      typeof body === 'object' &&
      body !== null &&
      (body as { phase?: unknown }).phase === 'configured'
    );
  } catch {
    return false;
  } finally {
    release();
  }
}

/** Where the browser goes when the stack is up; a seam for the tests. */
export const browserNavigation = {
  assign(url: string): void {
    window.location.assign(url);
  },
};
