/**
 * What a kept transcript is made of: which rows are the same turn, which are
 * readable, and how many of them are kept. Shared by the two places a room's
 * tail is held, `db.ts` on the device and `transcripts.ts` in memory, so the
 * two cannot come to disagree about a room.
 */
import type { ChatHistoryMessage } from '$lib/api';

/**
 * How much of one room is kept.
 *
 * As many rows as the first page of `getRoomMessages` brings (25 turns, two rows
 * each), so a cached room paints what opening it online would have painted, and
 * the server's page over it changes only what is new. A page with alerts or
 * failed turns between its rows can be longer. The cache is a
 * tail sized to pick up the thread, not offline history: paging older is a
 * fetch, and offline it is refused rather than half-served.
 */
export const CACHE_MESSAGES_PER_ROOM = 50;

/**
 * How much one room may cost, measured over its serialized rows.
 *
 * Tool segments on a long agent turn are not small, and one pathological room
 * must not eat a budget the whole origin shares — `localStorage`, IndexedDB and
 * the Cache API are evicted together.
 *
 * Measured in UTF-16 code units, as `sendQueue.ts` measures its own map, so the
 * number is approximate rather than a byte count: `JSON.stringify` leaves
 * non-ASCII unescaped, so a CJK or emoji-heavy transcript costs more bytes than
 * this counts and is let a little past the line. Approximate is enough for what
 * this is for — stopping one room spending the whole budget — and the exact
 * measure would mean encoding every row to count it, on every write.
 */
export const MAX_ROOM_CACHE_BYTES = 512 * 1024;

/**
 * One stored row, or null when it is not message-shaped.
 *
 * Lighter than `sendQueue.ts`'s per-entry validation, and deliberately so:
 * nothing here is POSTed. A cached row is only ever rendered, through the same
 * builder a fetched row goes through, so the fields that have to be right are
 * the ones that builder branches on. What this guards is a row written by a
 * build whose shape has since changed, not a hand edit — IndexedDB is not the
 * text file `localStorage` effectively is.
 */
function readRow(value: unknown): ChatHistoryMessage | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const row = value as Partial<ChatHistoryMessage>;
  if (row.role !== 'user' && row.role !== 'assistant' && row.role !== 'system') return null;
  if (typeof row.text !== 'string' || typeof row.created_at !== 'string') return null;
  return row as ChatHistoryMessage;
}

/**
 * Whether two wire rows are the same turn.
 *
 * The stream re-sends a row as it progresses — a turn arrives running and
 * arrives again finished — so an append that only ever appended would store
 * the same turn several times over and spend the room's whole budget on one
 * exchange. Identity is the durable id where there is one, the task where
 * there is not (an aux turn), and the notification id for a bot-delivered row:
 * the same three keys the transcript's own dedup uses.
 */
function sameRow(a: ChatHistoryMessage, b: ChatHistoryMessage): boolean {
  if (typeof a.msg_id === 'number' && typeof b.msg_id === 'number') return a.msg_id === b.msg_id;
  if (typeof a.notif_id === 'number' && typeof b.notif_id === 'number') {
    return a.notif_id === b.notif_id;
  }
  if (typeof a.task_id === 'number' && typeof b.task_id === 'number') {
    return a.task_id === b.task_id && a.role === b.role;
  }
  return false;
}

/**
 * The tail of `rows` that fits both bounds, oldest dropped first.
 *
 * Order is the server's and is preserved: the newest is what the user opens the
 * room to see, so the count bound keeps the end of the array and the byte bound
 * eats into it from the front. A single row over the whole budget leaves
 * nothing, which is the honest answer — an empty cache is a state the reader
 * already handles, and half a turn is not. `writeTranscript` turns that into a
 * delete rather than an empty record.
 *
 * Measured once per row, accumulating from the newest backwards, rather than
 * re-serializing the whole array on each trim. The naive loop is quadratic in
 * rows that can each carry a full execution trace, and it runs on the main
 * thread inside an open transaction on every debounced flush of every room —
 * including rooms nobody is looking at.
 */
export function boundRows(rows: ChatHistoryMessage[]): ChatHistoryMessage[] {
  const tail = rows.slice(-CACHE_MESSAGES_PER_ROOM);
  const kept: ChatHistoryMessage[] = [];
  let total = 0;
  for (let i = tail.length - 1; i >= 0; i--) {
    // Plus the separator the row costs inside the serialized array, so the
    // accumulated figure stays comparable with the whole-array measure the
    // bound is written against.
    const cost = JSON.stringify(tail[i]).length + 1;
    if (total + cost > MAX_ROOM_CACHE_BYTES) break;
    total += cost;
    kept.push(tail[i]);
  }
  return kept.reverse();
}

/** The rows of `rows` that `readRow` accepts, each the object it was. */
export function readableRows(rows: unknown[]): ChatHistoryMessage[] {
  const readable: ChatHistoryMessage[] = [];
  for (const raw of rows) {
    const row = readRow(raw);
    if (row) readable.push(row);
  }
  return readable;
}

/** `saved` with streamed rows folded in: a turn it holds is replaced in place. */
export function mergeRows(
  saved: ChatHistoryMessage[],
  incoming: ChatHistoryMessage[],
): ChatHistoryMessage[] {
  const merged = saved.slice();
  for (const row of incoming) {
    const at = merged.findIndex((m) => sameRow(m, row));
    if (at === -1) merged.push(row);
    else merged[at] = row;
  }
  return boundRows(merged);
}

/** One half of a turn as the server draws it from the task: no message id. */
export const isUnstoredRow = (
  m: ChatHistoryMessage,
  taskId: number,
  role: ChatHistoryMessage['role'],
) => m.role === role && m.task_id === taskId && typeof m.msg_id !== 'number';
