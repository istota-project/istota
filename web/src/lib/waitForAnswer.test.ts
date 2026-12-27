import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AuthError, getAdminDoctor, type DoctorReport } from './api';
import { answerFetch, STALLED } from './test/fetchAnswers';
import { POLL_TIMEOUT_MS } from './requestLimits';
import { backoffMs, waitForAnswer } from './waitForAnswer';

const POLL_MS = 1_000;
const DROPPED = new TypeError('Failed to fetch');
const PENDING = { answered: null };
const ANSWERED = { answered: { id: 'r1', deep: false } };

const answerIn = (report: DoctorReport) => report.answered ?? undefined;
const advance = (ms: number) => vi.advanceTimersByTimeAsync(ms);

function refusal(status: number) {
  return Response.json({ error: `refused with ${status}` }, { status });
}

/** What a wait has come to so far, without waiting for it. */
function follow<T>(waiting: Promise<T>) {
  const seen: { result?: T; error?: unknown; settled: boolean } = { settled: false };
  waiting.then(
    (result) => Object.assign(seen, { result, settled: true }),
    (error) => Object.assign(seen, { error, settled: true }),
  );
  return seen;
}

beforeEach(() => vi.useFakeTimers());

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('waiting', () => {
  it('reads until a read holds the answer', async () => {
    const fetch = answerFetch(PENDING, PENDING, ANSWERED);
    const seen = follow(waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS }));
    await advance(POLL_MS - 1);
    expect(fetch).not.toHaveBeenCalled();
    await advance(1 + POLL_MS);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(seen.settled).toBe(false);
    await advance(POLL_MS);
    expect(seen.result).toEqual({ id: 'r1', deep: false });
    await advance(POLL_MS * 5);
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it('can make the first read at once', async () => {
    answerFetch(ANSWERED);
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS, readAtOnce: true }),
    );
    await advance(0);
    expect(seen.result).toEqual({ id: 'r1', deep: false });
  });
});

describe('a read that fails', () => {
  it('is retried, sooner than the interval at first and then less and less often', async () => {
    const fetch = answerFetch(DROPPED, DROPPED, refusal(503), ANSWERED);
    const failures: number[] = [];
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, {
        pollMs: 5_000,
        onFailure: (count) => failures.push(count),
      }),
    );
    await advance(5_000);
    expect(failures).toEqual([1]);
    await advance(backoffMs(1));
    expect(failures).toEqual([1, 2]);
    await advance(backoffMs(2));
    expect(failures).toEqual([1, 2, 3]);
    await advance(backoffMs(3) - 1);
    expect(fetch).toHaveBeenCalledTimes(3);
    await advance(1);
    expect(seen.result).toEqual({ id: 'r1', deep: false });
  });

  it('counts as failed when nobody answers it', async () => {
    answerFetch(STALLED, ANSWERED);
    const seen = follow(waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS }));
    await advance(POLL_MS + POLL_TIMEOUT_MS - 1);
    expect(fetch).toHaveBeenCalledTimes(1);
    await advance(1 + backoffMs(1));
    expect(seen.result).toEqual({ id: 'r1', deep: false });
  });

  it('ends the wait after as many in a row as the caller allows', async () => {
    answerFetch(DROPPED, PENDING, DROPPED);
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS, maxFailures: 2 }),
    );
    await advance(POLL_MS + backoffMs(1) + POLL_MS);
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(seen.settled).toBe(false);
    await advance(backoffMs(1));
    expect(seen.error).toBe(DROPPED);
  });

  it.each([400, 401, 403, 404, 409])('ends the wait at once when it is a %i', async (status) => {
    const fetch = answerFetch(refusal(status));
    const seen = follow(waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS }));
    await advance(POLL_MS);
    expect(seen.error).toMatchObject({ status });
    if (status === 401) expect(seen.error).toBeInstanceOf(AuthError);
    await advance(60_000);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each([408, 425, 429, 500, 502])('is retried when it is a %i', async (status) => {
    answerFetch(refusal(status), ANSWERED);
    const seen = follow(waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS }));
    await advance(POLL_MS + backoffMs(1));
    expect(seen.result).toEqual({ id: 'r1', deep: false });
  });

  it('is not what an error thrown over the answer is', async () => {
    const fetch = answerFetch(PENDING);
    const seen = follow(
      waitForAnswer(
        getAdminDoctor,
        () => {
          throw new Error('The request was lost.');
        },
        { pollMs: POLL_MS },
      ),
    );
    await advance(POLL_MS * 5);
    expect(seen.error).toEqual(new Error('The request was lost.'));
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});

describe('the deadline', () => {
  it('has one read made at it, which can still hold the answer', async () => {
    const fetch = answerFetch(PENDING, PENDING, ANSWERED);
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, { pollMs: 2_000, deadlineMs: 5_000 }),
    );
    await advance(4_999);
    expect(fetch).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(seen.result).toEqual({ id: 'r1', deep: false });
  });

  it('ends the wait with nothing', async () => {
    const fetch = answerFetch(PENDING);
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, { pollMs: 2_000, deadlineMs: 5_000 }),
    );
    await advance(5_000);
    expect(seen).toEqual({ settled: true, result: null });
    await advance(60_000);
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it('is reached when no read ever settles, the last one under the shortest limit', async () => {
    answerFetch(STALLED);
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, {
        pollMs: POLL_MS,
        deadlineMs: 30_000,
        readTimeoutMs: (failures) => 10_000 * 2 ** failures,
      }),
    );
    // Reads at 1 s for 10 s and at 12 s for 20 s, then the last one at 32 s.
    await advance(41_999);
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(seen.settled).toBe(false);
    await advance(1);
    expect(seen).toEqual({ settled: true, result: null });
  });
});

describe('an abort', () => {
  it('during a pause ends the wait with nothing, and reads no more', async () => {
    const fetch = answerFetch(PENDING);
    const caller = new AbortController();
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, { pollMs: POLL_MS, signal: caller.signal }),
    );
    await advance(POLL_MS * 1.5);
    caller.abort();
    await advance(0);
    expect(seen).toEqual({ settled: true, result: null });
    await advance(POLL_MS * 5);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('during a read cancels the read and hands nothing on', async () => {
    const fetch = answerFetch(STALLED);
    const caller = new AbortController();
    const onFailure = vi.fn();
    const seen = follow(
      waitForAnswer(getAdminDoctor, answerIn, {
        pollMs: POLL_MS,
        signal: caller.signal,
        onFailure,
      }),
    );
    await advance(POLL_MS * 2);
    caller.abort();
    await advance(0);
    expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
    expect(seen).toEqual({ settled: true, result: null });
    expect(onFailure).not.toHaveBeenCalled();
  });

  it('drops an answer that arrives after it', async () => {
    let answer!: (value: string) => void;
    const caller = new AbortController();
    const looked = vi.fn();
    const seen = follow(
      waitForAnswer(() => new Promise<string>((resolve) => (answer = resolve)), looked, {
        pollMs: POLL_MS,
        signal: caller.signal,
      }),
    );
    await advance(POLL_MS);
    caller.abort();
    answer('late');
    await advance(0);
    expect(seen).toEqual({ settled: true, result: null });
    expect(looked).not.toHaveBeenCalled();
  });
});
