// The server's half of an open relic: its saved data and its version.

import type { Change, SaveResult } from './saver';

const TIMEOUT_MS = 60_000;
// A request that outlives its page may carry 64 KiB, and the browser refuses a
// larger one outright.
const KEEPALIVE_BYTES = 60_000;

/** Neither call sets a `mode`: with no referrer sent, anything but the default
 *  goes out as `Origin: null`, which the server refuses. */
export async function putData(address: string, change: Change): Promise<SaveResult> {
  const body = JSON.stringify(change);
  const answer = await fetch(address, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body,
    redirect: 'error',
    keepalive: new TextEncoder().encode(body).length <= KEEPALIVE_BYTES,
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  if (answer.ok) return 'saved';
  if (answer.status === 401) return 'signed_out';
  return answer.status === 413 ? 'full' : 'failed';
}

/** The version the server has now, or why there is no answer. */
export async function currentVersion(
  address: string,
): Promise<{ version: string } | 'signed_out' | 'failed'> {
  try {
    const answer = await fetch(address, {
      redirect: 'error',
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (answer.status === 401) return 'signed_out';
    if (!answer.ok) return 'failed';
    const { version } = (await answer.json()) as { version?: unknown };
    return typeof version === 'string' ? { version } : 'failed';
  } catch {
    return 'failed';
  }
}
