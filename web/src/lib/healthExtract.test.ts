import { afterEach, describe, expect, it, vi } from 'vitest';
import { extractEncounters, extractHealthPanel } from './api';
import { answerFetch, STALLED } from './test/fetchAnswers';

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn(async () => body),
  } as unknown as Response;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('health extraction hand-off', () => {
  it('posts, polls until the daemon answers, and returns the result', async () => {
    vi.useFakeTimers();
    const result = { rows: [{ encounter_date: '2026-01-02' }], warnings: [], document_id: 7 };
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(202, { id: 'abc' }))
      .mockResolvedValueOnce(jsonResponse(200, { state: 'pending' }))
      .mockResolvedValueOnce(jsonResponse(200, { state: 'answered', result }));
    vi.stubGlobal('fetch', fetch);

    const pending = extractEncounters(new File(['%PDF'], 'visit.pdf'));
    await vi.runAllTimersAsync();

    await expect(pending).resolves.toEqual(result);
    expect(fetch.mock.calls.map((c) => c[0])).toEqual([
      expect.stringMatching(/\/api\/health\/encounters\/extract$/),
      expect.stringMatching(/\/api\/health\/extract-requests\/abc$/),
      expect.stringMatching(/\/api\/health\/extract-requests\/abc$/),
    ]);
  });

  it('throws the error an answer carries', async () => {
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(jsonResponse(202, { id: 'p1' }))
        .mockResolvedValueOnce(
          jsonResponse(200, { state: 'answered', result: { error: 'panel not found' } }),
        ),
    );
    await expect(extractHealthPanel(3)).rejects.toThrow('panel not found');
  });

  it('goes on past a read nobody answers and one that is dropped', async () => {
    vi.useFakeTimers();
    const result = { biomarkers: [], warnings: [] };
    answerFetch({ id: 'p2' }, STALLED, new TypeError('Failed to fetch'), {
      state: 'answered',
      result,
    });
    const pending = extractHealthPanel(3);
    await vi.advanceTimersByTimeAsync(40_000);
    await expect(pending).resolves.toEqual(result);
  });

  it('stops when the page that asked goes', async () => {
    vi.useFakeTimers();
    const fetch = answerFetch({ id: 'p3' }, { state: 'pending' });
    const caller = new AbortController();
    const settled = expect(extractHealthPanel(3, caller.signal)).rejects.toThrow();
    await vi.advanceTimersByTimeAsync(100);
    const reads = fetch.mock.calls.length;
    caller.abort();
    await settled;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetch).toHaveBeenCalledTimes(reads);
  });

  it('ends with the reason when the server refuses the read', async () => {
    answerFetch({ id: 'p4' }, Response.json({ detail: 'health is off' }, { status: 403 }));
    await expect(extractHealthPanel(3)).rejects.toThrow('health is off');
  });

  it('throws when the request is unknown', async () => {
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(jsonResponse(202, { id: 'gone' }))
        .mockResolvedValueOnce(jsonResponse(200, { state: 'unknown' })),
    );
    await expect(extractHealthPanel(3)).rejects.toThrow('lost');
  });
});
