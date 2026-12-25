import { afterEach, describe, expect, it, vi } from 'vitest';
import { saveRoomMemory } from './api';

afterEach(() => vi.unstubAllGlobals());

describe('saving a room file that is too large', () => {
  const answer = (body: object) =>
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify(body), { status: 413 })),
    );

  it("names the room file's own limit", async () => {
    answer({ max_bytes: 256 * 1024 });
    await expect(saveRoomMemory(1, 'text', 'r')).rejects.toThrow('the limit is 256 KB');
  });

  it('names no limit when the answer has none', async () => {
    answer({ error: 'The request is too large.', code: 'too_large' });
    await expect(saveRoomMemory(1, 'text', 'r')).rejects.toThrow('Too long to save.');
  });
});
