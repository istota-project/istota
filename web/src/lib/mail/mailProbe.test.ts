import { afterEach, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import type { MailProbeResult } from '$lib/api';
import { POLL_MS, probeRows, WAIT_MS, waitForMailProbe } from './mailProbe';

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

const result: MailProbeResult = {
  ok: true,
  reason: '',
  message: 'The test is finished.',
  catchall: { state: 'yes', message: 'It reaches the mailbox.' },
  recipient_header: { state: 'unlisted', header: 'X-Rcpt', message: 'Add it.' },
  send_as: { state: 'off', message: 'Only its own.' },
  notes: [],
};

it('tells each stage and answers with the result', async () => {
  vi.useFakeTimers();
  api.requestMailProbe.mockResolvedValue({ request_id: 'abc' });
  api.getMailProbe
    .mockResolvedValueOnce({ status: 'pending', stage: 'sending' })
    .mockResolvedValueOnce({ status: 'pending', stage: 'waiting' })
    .mockResolvedValue({ status: 'answered', result });
  const stages: string[] = [];
  const pending = waitForMailProbe((stage) => stages.push(stage));
  await vi.advanceTimersByTimeAsync(3 * POLL_MS);
  await expect(pending).resolves.toEqual(result);
  expect(stages).toEqual(['sending', 'waiting']);
  expect(api.getMailProbe).toHaveBeenCalledWith('abc', { timeoutMs: expect.any(Number) });
});

it('gives up with null once the wait is over, and fails on a lost request', async () => {
  vi.useFakeTimers();
  api.requestMailProbe.mockResolvedValue({ request_id: 'abc' });
  api.getMailProbe.mockResolvedValue({ status: 'pending', stage: 'queued' });
  const late = waitForMailProbe(() => {});
  await vi.advanceTimersByTimeAsync(WAIT_MS + POLL_MS);
  await expect(late).resolves.toBeNull();
  api.getMailProbe.mockResolvedValue({ status: 'unknown' });
  const lost = expect(waitForMailProbe(() => {})).rejects.toThrow('The test request was lost');
  await vi.advanceTimersByTimeAsync(POLL_MS);
  await lost;
});

it('names the header, and reads a state it has no word for as not known', () => {
  const rows = probeRows({ ...result, send_as: { state: 'later' as 'off', message: 'New.' } });
  expect(rows.map((r) => [r.badge, r.variant])).toEqual([
    ['Works', 'success'],
    ['X-Rcpt', 'warn'],
    ['Could not tell', 'neutral'],
  ]);
  expect(probeRows({ ...result, catchall: null, recipient_header: null, send_as: null })).toEqual(
    [],
  );
});
