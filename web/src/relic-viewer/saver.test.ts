import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createSaver, type Change, type SaveResult } from './saver';

const set = (key: string, value: string) => ({ type: 'set', key, value }) as const;
const remove = (key: string) => ({ type: 'remove', key }) as const;
const clear = { type: 'clear' } as const;

/** A server that merges as `store.merged` does, and answers when it is told to. */
function server(saved: Record<string, string> = {}) {
  const data = new Map(Object.entries(saved));
  const sent: Change[] = [];
  const waiting: ((result: SaveResult) => void)[] = [];
  let held = false;
  let next: SaveResult = 'saved';
  function merge(change: Change) {
    if (change.clear) data.clear();
    for (const key of change.remove ?? []) data.delete(key);
    for (const [key, value] of Object.entries(change.set ?? {})) data.set(key, value);
  }
  return {
    sent,
    data: () => Object.fromEntries(data),
    answers: (result: SaveResult) => void (next = result),
    hold: () => void (held = true),
    /** Answer the one request that is waiting. */
    async settle(result: SaveResult) {
      waiting.shift()!(result);
      await vi.advanceTimersByTimeAsync(0);
    },
    send(change: Change): Promise<SaveResult> {
      sent.push(change);
      if (!held) {
        if (next === 'saved') merge(change);
        return Promise.resolve(next);
      }
      return new Promise((resolve) =>
        waiting.push((result) => {
          if (result === 'saved') merge(change);
          resolve(result);
        }),
      );
    },
  };
}

beforeEach(() => void vi.useFakeTimers());
afterEach(() => void vi.useRealTimers());

describe('the saver', () => {
  it('collects writes for half a second from the first one', async () => {
    const remote = server();
    const saver = createSaver(remote.send);
    saver.add(set('a', '1'));
    await vi.advanceTimersByTimeAsync(400);
    saver.add(set('b', '2'));
    expect(remote.sent).toEqual([]);
    await vi.advanceTimersByTimeAsync(100);
    expect(remote.sent).toEqual([{ set: { a: '1', b: '2' } }]);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(remote.sent).toHaveLength(1);
  });

  it('sends the last change to each key and nothing older than a clear', async () => {
    const remote = server({ old: 'x', b: 'x' });
    const saver = createSaver(remote.send);
    for (const change of [
      set('a', '1'),
      remove('a'),
      set('c', '1'),
      clear,
      set('b', '1'),
      remove('b'),
      set('b', '2'),
      set('d', '1'),
      remove('d'),
    ]) {
      saver.add(change);
    }
    await saver.flush();
    expect(remote.sent).toEqual([{ clear: true, remove: ['d'], set: { b: '2' } }]);
    expect(remote.data()).toEqual({ b: '2' });
  });

  it('never names a key as both set and removed', async () => {
    const remote = server();
    const saver = createSaver(remote.send);
    saver.add(set('a', '1'));
    saver.add(remove('a'));
    await saver.flush();
    saver.add(remove('a'));
    saver.add(set('a', '2'));
    await saver.flush();
    expect(remote.sent).toEqual([{ remove: ['a'] }, { set: { a: '2' } }]);
  });

  it('keeps a key that an object would treat as its own', async () => {
    const remote = server();
    const saver = createSaver(remote.send);
    saver.add(set('__proto__', '1'));
    saver.add(set('constructor', '2'));
    await saver.flush();
    expect(JSON.stringify(remote.sent[0])).toBe('{"set":{"__proto__":"1","constructor":"2"}}');
  });

  it('holds what is written during a save until it is answered', async () => {
    const remote = server();
    remote.hold();
    const saver = createSaver(remote.send);
    saver.add(set('a', '1'));
    await vi.advanceTimersByTimeAsync(500);
    saver.add(set('a', '2'));
    saver.add(remove('b'));
    await vi.advanceTimersByTimeAsync(5000);
    expect(remote.sent).toHaveLength(1);
    await remote.settle('saved');
    await vi.advanceTimersByTimeAsync(500);
    expect(remote.sent[1]).toEqual({ remove: ['b'], set: { a: '2' } });
    await remote.settle('saved');
    expect(remote.data()).toEqual({ a: '2' });
  });

  it.each([
    ['a later write to the same key', [set('a', '2')], { a: '2', b: '1' }],
    ['a removal', [remove('a')], { b: '1' }],
    ['a clear', [clear, set('c', '1')], { c: '1' }],
  ])('sends a failed save again with %s on top', async (_name, later, expected) => {
    const remote = server({ stale: 'x' });
    remote.hold();
    const saver = createSaver(remote.send);
    for (const change of [clear, set('a', '1'), set('b', '1')]) saver.add(change);
    await vi.advanceTimersByTimeAsync(500);
    for (const change of later) saver.add(change);
    await remote.settle('failed');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(remote.sent).toHaveLength(2);
    await remote.settle('saved');
    expect(remote.data()).toEqual(expected);
  });

  it('waits longer after each failure, and at most a minute', async () => {
    const remote = server();
    remote.answers('failed');
    const saver = createSaver(remote.send);
    saver.add(set('a', '1'));
    await vi.advanceTimersByTimeAsync(500);
    const at: number[] = [];
    for (let second = 1; second <= 300; second++) {
      const before = remote.sent.length;
      await vi.advanceTimersByTimeAsync(1000);
      if (remote.sent.length > before) at.push(second);
    }
    expect(at.slice(0, 7)).toEqual([2, 6, 14, 30, 62, 122, 182]);
    // A write in between does not shorten the wait.
    const tries = remote.sent.length;
    saver.add(set('b', '1'));
    await vi.advanceTimersByTimeAsync(1000);
    expect(remote.sent).toHaveLength(tries);
  });

  it('says when a save failed and when all of it is saved', async () => {
    const remote = server();
    const seen: SaveResult[] = [];
    const saver = createSaver(remote.send, (result) => seen.push(result));
    saver.add(set('a', '1'));
    remote.answers('failed');
    await saver.flush();
    remote.answers('signed_out');
    await saver.flush();
    remote.answers('saved');
    await saver.flush();
    expect(seen).toEqual(['failed', 'signed_out', 'saved']);
    expect(remote.data()).toEqual({ a: '1' });
  });

  it('treats a request that throws as a failure', async () => {
    let calls = 0;
    const seen: SaveResult[] = [];
    const saver = createSaver(
      async () => {
        if (calls++ === 0) throw new TypeError('no network');
        return 'saved';
      },
      (result) => seen.push(result),
    );
    saver.add(set('a', '1'));
    await saver.flush();
    await saver.flush();
    expect(seen).toEqual(['failed', 'saved']);
  });

  it('flushes what was written during a save too, one request at a time', async () => {
    const remote = server();
    remote.hold();
    const saver = createSaver(remote.send);
    saver.add(set('a', '1'));
    await vi.advanceTimersByTimeAsync(500);
    saver.add(set('b', '1'));
    let flushed = false;
    void saver.flush().then(() => (flushed = true));
    void saver.flush();
    await vi.advanceTimersByTimeAsync(0);
    expect(remote.sent).toHaveLength(1);
    await remote.settle('saved');
    expect(remote.sent).toHaveLength(2);
    expect(flushed).toBe(false);
    await remote.settle('saved');
    expect(flushed).toBe(true);
    expect(remote.data()).toEqual({ a: '1', b: '1' });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(remote.sent).toHaveLength(2);
  });

  it('knows whether anything is still unsaved', async () => {
    const remote = server();
    remote.hold();
    const saver = createSaver(remote.send);
    expect(saver.unsaved()).toBe(false);
    saver.add(set('a', '1'));
    expect(saver.unsaved()).toBe(true);
    void saver.flush();
    expect(saver.unsaved()).toBe(true);
    await remote.settle('failed');
    expect(saver.unsaved()).toBe(true);
    void saver.flush();
    await remote.settle('saved');
    expect(saver.unsaved()).toBe(false);
  });

  it('a flush with nothing to save sends nothing', async () => {
    const remote = server();
    await createSaver(remote.send).flush();
    expect(remote.sent).toEqual([]);
  });
});
