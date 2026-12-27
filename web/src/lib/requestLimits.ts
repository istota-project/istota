/** What ends a request before it has answered. */
export interface RequestLimits {
  /** Give up after this long. Not set, or 0, is no limit. */
  timeoutMs?: number;
  /** The caller's own cancel. */
  signal?: AbortSignal;
}

/**
 * The limit on a small read the app repeats by itself. Without one, a read left
 * hanging by a dead connection stops its own poll for good (ISSUE-1502).
 */
export const POLL_TIMEOUT_MS = 10_000;

/**
 * Both limits as the one signal `fetch` takes. Call `release` when the request
 * is over, its body included. `timedOut` tells the limit from the caller's
 * cancel, which says nothing about the server.
 */
export function limitRequest({ timeoutMs = 0, signal }: RequestLimits) {
  if (timeoutMs <= 0) return { signal, timedOut: () => false, release: () => {} };
  const controller = new AbortController();
  let expired = false;
  const release = () => {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
  };
  const cancel = () => {
    release();
    controller.abort(signal?.reason);
  };
  const timer = setTimeout(() => {
    expired = true;
    controller.abort();
  }, timeoutMs);
  if (signal?.aborted) cancel();
  else signal?.addEventListener('abort', cancel, { once: true });
  return { signal: controller.signal, timedOut: () => expired, release };
}
