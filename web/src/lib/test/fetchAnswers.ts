import { vi } from 'vitest';

/** A request on a dead connection: it settles only when it is aborted. */
export const STALLED = Symbol('stalled');

/**
 * Stub `fetch` with these answers in turn, the last one for good: a JSON body,
 * a `Response`, an `Error` to reject with, or `STALLED`.
 *
 * For a test of a time limit, over the real API function: a mocked read that
 * never settles would hang with or without a limit.
 */
export function answerFetch(...answers: unknown[]) {
  const fetchMock = vi.fn((_url: string, init: RequestInit = {}) => {
    const answer = answers.length > 1 ? answers.shift() : answers[0];
    if (answer instanceof Error) return Promise.reject(answer);
    if (answer instanceof Response) return Promise.resolve(answer.clone());
    if (answer !== STALLED) return Promise.resolve(Response.json(answer));
    return new Promise<Response>((_, reject) => {
      const abort = () => reject(init.signal?.reason);
      if (init.signal?.aborted) abort();
      init.signal?.addEventListener('abort', abort);
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}
