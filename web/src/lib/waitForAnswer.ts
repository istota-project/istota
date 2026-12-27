/**
 * Waiting for the answer to one request, such as a run the daemon picks up on
 * its next tick: read until the answer is there or time runs out.
 *
 * Not `usePolling`, which is a refresh with no end. What the wait is for, how
 * often it reads and what it says at the end are the caller's.
 */
import { POLL_TIMEOUT_MS, type RequestLimits } from '$lib/requestLimits';

export interface WaitOptions {
  /** Between two reads that did not fail. The first read comes after one, too. */
  pollMs: number;
  /** Make the first read at once instead. */
  readAtOnce?: boolean;
  /** How long to wait in all. Not set, the wait goes on until it is aborted. */
  deadlineMs?: number;
  /** The limit on the next read, from the failures in a row before it. */
  readTimeoutMs?: (failures: number) => number;
  /** Failures in a row that end the wait. Not set, only the deadline does. */
  maxFailures?: number;
  /** Told of each failed read that will be retried. */
  onFailure?: (failures: number) => void;
  signal?: AbortSignal;
}

/** Wait `ms`, or less if `signal` aborts first. */
export function pause(ms: number, signal: AbortSignal | undefined): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const done = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal?.addEventListener('abort', done, { once: true });
  });
}

/** The wait before the read after failure `n` (1-based). */
export function backoffMs(n: number): number {
  return Math.min(1_000 * 2 ** Math.max(0, n - 1), 15_000);
}

/**
 * Whether the server answered and said no, which asking again will not change:
 * an expired session, a request it does not know, one it does not allow. The
 * three left out are the 4xx that mean "later".
 */
function isRefusal(e: unknown): boolean {
  const { status } = (e ?? {}) as { status?: unknown };
  if (typeof status !== 'number' || [408, 425, 429].includes(status)) return false;
  return status >= 400 && status < 500;
}

/**
 * Read until `answerIn` finds the answer in what `read` returned; `undefined`
 * from it means not yet. Returns null when the deadline passes or `signal`
 * aborts, which the caller tells apart by its signal.
 *
 * `read` must pass its limits on to the request. A read that fails (no answer,
 * a timeout, a 5xx) is retried with backoff, since the work it asks about goes
 * on without it. A refusal is thrown at once, and so is the last failure of
 * `maxFailures`. An error thrown by `answerIn` ends the wait too, so a caller
 * can throw for an answer that says the request was lost.
 *
 * The last read is made at the deadline, so an answer that came in the final
 * pause is found. It gets the shortest limit, and the wait can end that much
 * later. After an abort nothing more is read, and `answerIn` and `onFailure`
 * are not called.
 */
export async function waitForAnswer<Read, Answer>(
  read: (limits: RequestLimits) => Promise<Read>,
  answerIn: (value: Read) => Answer | undefined,
  {
    pollMs,
    readAtOnce = false,
    deadlineMs = Infinity,
    readTimeoutMs = () => POLL_TIMEOUT_MS,
    maxFailures = Infinity,
    onFailure,
    signal,
  }: WaitOptions,
): Promise<Answer | null> {
  const deadline = Date.now() + deadlineMs;
  let failures = 0;
  let next = readAtOnce ? 0 : pollMs;
  let last = false;
  while (!last) {
    const left = Math.max(0, deadline - Date.now());
    last = left <= next;
    if (left > 0 && next > 0) await pause(Math.min(next, left), signal);
    if (signal?.aborted) return null;
    let value: Read;
    try {
      value = await read({ timeoutMs: readTimeoutMs(last ? 0 : failures), signal });
    } catch (e) {
      if (signal?.aborted) return null;
      failures += 1;
      if (isRefusal(e) || failures >= maxFailures) throw e;
      onFailure?.(failures);
      next = backoffMs(failures);
      continue;
    }
    if (signal?.aborted) return null;
    failures = 0;
    next = pollMs;
    const answer = answerIn(value);
    if (answer !== undefined) return answer;
  }
  return null;
}
