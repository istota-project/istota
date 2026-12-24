/**
 * The rules of the memory copy that the chat store cannot reach on its own:
 * whose it is, and what a slow read of the device may put in it. What the store
 * does with it is `stores/chat.recentRooms.test.ts`.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatHistoryMessage } from '$lib/api';

const db = vi.hoisted(() => ({
  readTranscript: vi.fn(),
  writeTranscript: vi.fn(),
  appendTranscriptRows: vi.fn(),
  deleteTranscript: vi.fn(),
  removeCachedMessages: vi.fn(),
}));
vi.mock('./db', () => db);

import {
  dropHeldTranscripts,
  readSaved,
  removeMessages,
  saveTranscript,
  showRecent,
} from './transcripts';

const row = (id: number): ChatHistoryMessage => ({
  role: 'user',
  text: `row ${id}`,
  created_at: '2026-08-30T10:00:00Z',
  msg_id: id,
});

function shownAndSaved(userId: string | null, token: string, ids: number[]) {
  showRecent(userId, token);
  saveTranscript(userId, { roomId: 1, roomToken: token, messages: ids.map(row) });
}

beforeEach(() => {
  dropHeldTranscripts();
  Object.values(db).forEach((fn) => fn.mockReset());
});

describe('whose rooms are held', () => {
  it('gives a shared room to nobody but the user it was saved for', () => {
    shownAndSaved('alice', 't1', [1]);
    expect(showRecent('alice', 't1')).toEqual([row(1)]);
    expect(showRecent('bob', 't1')).toBeNull();
    // …and holds one user's at a time.
    expect(showRecent('alice', 't1')).toBeNull();
  });

  it('holds and gives nothing while who this is is a guess', async () => {
    shownAndSaved(null, 't1', [1]);
    db.readTranscript.mockResolvedValue({ messages: [row(1)] });
    expect(showRecent(null, 't1')).toBeNull();
    expect(await readSaved('alice', null, 't1')).toEqual([row(1)]);
    expect(showRecent('alice', 't1')).toBeNull();
  });
});

describe('a copy read from the device', () => {
  const slowRead = () => {
    let answer!: (value: unknown) => void;
    db.readTranscript.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    showRecent('alice', 't1');
    const reading = readSaved('alice', 'alice', 't1');
    return async () => {
      answer({ messages: [row(1), row(2)] });
      await reading;
      return showRecent('alice', 't1');
    };
  };

  it('is held from then on', async () => {
    expect(await slowRead()()).toEqual([row(1), row(2)]);
  });

  it('does not replace what the server sent during the read', async () => {
    const finish = slowRead();
    saveTranscript('alice', { roomId: 1, roomToken: 't1', messages: [row(3)] });
    expect(await finish()).toEqual([row(3)]);
  });

  it('is not held when a message was deleted during the read', async () => {
    const finish = slowRead();
    removeMessages('alice', [2]);
    expect(await finish()).toBeNull();
  });
});
