// The server's half of an open relic: its saved data and its version.

import type { Change, SaveResult } from './saver';

const TIMEOUT_MS = 60_000;
// A request that outlives its page may carry 64 KiB, and the browser refuses a
// larger one outright.
const KEEPALIVE_BYTES = 60_000;

/** The server's count of changes to the saved data, on both sides of one save. */
export interface Merged {
  before: number;
  after: number;
}

/** Why the server refused this browser: nobody is signed in, or somebody the page is not open to. */
export type Refusal = 'signed_out' | 'no_access';

async function refusalIn(answer: Response): Promise<Refusal | 'apart' | null> {
  if (answer.status === 401) return 'signed_out';
  if (answer.status !== 403) return null;
  // The origin check, or a server in front of this one, answers 403 too.
  const said = (await answer.json().catch(() => null)) as { error?: unknown } | null;
  return said?.error === 'no_access' || said?.error === 'apart' ? said.error : null;
}

/** Neither call sets a `mode`: with no referrer sent, anything but the default
 *  goes out as `Origin: null`, which the server refuses. */
export async function putData(
  address: string,
  change: Change,
): Promise<Merged | Exclude<SaveResult, 'saved'>> {
  const body = JSON.stringify(change);
  const answer = await fetch(address, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body,
    redirect: 'error',
    keepalive: new TextEncoder().encode(body).length <= KEEPALIVE_BYTES,
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  if (answer.ok) {
    const { before, after } = (await answer.json()) as Partial<Merged>;
    return typeof before === 'number' && typeof after === 'number' ? { before, after } : 'failed';
  }
  if (answer.status === 413) return 'full';
  return (await refusalIn(answer)) ?? 'failed';
}

export interface Versions {
  version: string;
  /** Null for a reader whose entries are kept apart. */
  data_version: number | null;
}

/** What the server has now, or why there is no answer. */
export async function currentVersion(
  address: string,
): Promise<Versions | Refusal | 'apart' | 'failed'> {
  try {
    const answer = await fetch(address, {
      redirect: 'error',
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (!answer.ok) return (await refusalIn(answer)) ?? 'failed';
    const { version, data_version } = (await answer.json()) as Partial<Versions>;
    return typeof version === 'string' &&
      (data_version === null || typeof data_version === 'number')
      ? { version, data_version }
      : 'failed';
  } catch {
    return 'failed';
  }
}
