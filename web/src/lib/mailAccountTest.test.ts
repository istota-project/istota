import { afterEach, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { answerFetch, STALLED } from '$lib/test/fetchAnswers';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import { POLL_MS, WAIT_MS, waitForMailAccountTest } from './mailAccountTest';

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const answer = { ok: true, message: 'Signed in.', lines: [] };

it('polls every two seconds until the daemon answers', async () => {
  vi.useFakeTimers();
  api.requestMailAccountTest.mockResolvedValue({ request_id: 'abc' });
  api.getMailAccountTest
    .mockResolvedValueOnce({ status: 'pending' })
    .mockResolvedValue({ status: 'answered', result: answer });
  const pending = waitForMailAccountTest(12);
  await vi.advanceTimersByTimeAsync(POLL_MS);
  expect(api.getMailAccountTest).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(POLL_MS);
  await expect(pending).resolves.toEqual(answer);
  expect(api.requestMailAccountTest).toHaveBeenCalledWith(12);
  expect(api.getMailAccountTest).toHaveBeenCalledWith('abc', { timeoutMs: expect.any(Number) });
  expect(POLL_MS).toBe(2000);
});

it('gives up with null after two minutes without an answer', async () => {
  vi.useFakeTimers();
  api.requestMailAccountTest.mockResolvedValue({ request_id: 'abc' });
  api.getMailAccountTest.mockResolvedValue({ status: 'pending' });
  const pending = waitForMailAccountTest(12);
  await vi.advanceTimersByTimeAsync(WAIT_MS + POLL_MS);
  await expect(pending).resolves.toBeNull();
  expect(WAIT_MS).toBe(120_000);
});

it('fails on a request the server no longer knows', async () => {
  vi.useFakeTimers();
  api.requestMailAccountTest.mockResolvedValue({ request_id: 'abc' });
  api.getMailAccountTest.mockResolvedValue({ status: 'unknown' });
  const pending = waitForMailAccountTest(12);
  const settled = expect(pending).rejects.toThrow('The test request was lost');
  await vi.advanceTimersByTimeAsync(POLL_MS);
  await settled;
});

it('goes on past a read nobody answers and one that is dropped', async () => {
  vi.useFakeTimers();
  const real = await vi.importActual<typeof import('$lib/api')>('$lib/api');
  api.requestMailAccountTest.mockResolvedValue({ request_id: 'abc' });
  api.getMailAccountTest.mockImplementation(real.getMailAccountTest);
  answerFetch(STALLED, new TypeError('Failed to fetch'), { status: 'answered', result: answer });
  const pending = waitForMailAccountTest(12);
  await vi.advanceTimersByTimeAsync(20_000);
  await expect(pending).resolves.toEqual(answer);
});

it('stops when its caller goes', async () => {
  vi.useFakeTimers();
  api.requestMailAccountTest.mockResolvedValue({ request_id: 'abc' });
  api.getMailAccountTest.mockReset().mockResolvedValue({ status: 'pending' });
  const caller = new AbortController();
  const pending = waitForMailAccountTest(12, caller.signal);
  await vi.advanceTimersByTimeAsync(POLL_MS);
  caller.abort();
  await expect(pending).resolves.toBeNull();
  await vi.advanceTimersByTimeAsync(POLL_MS * 5);
  expect(api.getMailAccountTest).toHaveBeenCalledTimes(1);
});
