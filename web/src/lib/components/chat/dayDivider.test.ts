import { describe, it, expect } from 'vitest';
import { placeSteerNotes, type ChatMessage } from '$lib/stores/segments';
import { startsNewDay } from './dayDivider';

let cid = 1;
const at = (day: number, hour: number, minute: number) =>
  new Date(2026, 7, day, hour, minute).toISOString();
const row = (createdAt: string, over: Partial<ChatMessage> = {}): ChatMessage => ({
  cid: cid++,
  role: 'user',
  text: 'x',
  segments: [],
  streaming: false,
  msgId: cid,
  createdAt,
  ...over,
});

describe('startsNewDay', () => {
  it('opens a day once when a waiting note and its notice sit past midnight (ISSUE-1541)', () => {
    const asked = row(at(1, 23, 58), { taskId: 42 });
    const note = row(at(1, 23, 59), { msgId: 900, steeredTaskId: 42 });
    const notice = row(at(1, 23, 59), { role: 'system', steerNoteId: 900 });
    const answer = row(at(2, 0, 5), { role: 'assistant', taskId: 42 });
    const next = row(at(2, 0, 10), { taskId: 43 });
    const { rows, moved } = placeSteerNotes([asked, note, notice, answer, next]);
    expect(rows).toEqual([asked, answer, note, notice, next]);
    expect(rows.map((_, i) => startsNewDay(rows, i, moved))).toEqual([
      true,
      true,
      false,
      false,
      false,
    ]);
  });

  it('dates a note that stands at its own time like any row', () => {
    const { rows, moved } = placeSteerNotes([
      row(at(1, 9, 0)),
      row(at(2, 9, 0), { steeredTaskId: 7 }),
      row(at(2, 10, 0)),
    ]);
    expect(rows.map((_, i) => startsNewDay(rows, i, moved))).toEqual([true, true, false]);
  });
});
