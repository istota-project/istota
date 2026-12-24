/**
 * A room's kept transcript, in the two places it is kept: on the device
 * (`db.ts`) and, for the rooms shown last, in memory.
 *
 * The memory copy is what lets a switch back to a room paint in the tick it was
 * asked for, where IndexedDB takes several, and it works when IndexedDB does
 * not. Everything that changes the one has to change the other, so the chat
 * store calls only this module and never `db.ts`'s transcript functions. Memory
 * changes before the call returns; storage follows in its own time, and what
 * becomes of it there says nothing about memory.
 *
 * It holds **wire rows**, as storage does, and shares each with the message
 * drawn from it. Nothing may change one in place.
 *
 * It holds one user's rooms. A call for another user drops them, and the null
 * id every caller passes while it only guesses who this is reads and writes
 * nothing.
 */
import type { ChatHistoryMessage } from '$lib/api';
import {
  appendTranscriptRows,
  deleteTranscript,
  keepTranscripts,
  readTranscript,
  removeCachedMessages,
  removeCachedUnstored,
  writeTranscript,
} from './db';
import { boundRows, isUnstoredRow, mergeRows, readableRows } from './rows';

/** How many rooms are held in memory, the ones shown last. */
export const RECENT_ROOMS = 6;

/**
 * How long a room's streamed rows are collected before they are stored.
 *
 * A trailing debounce rather than a write per row: a turn arrives as a burst
 * (the user row, the assistant row running, the same row finished), and one
 * transaction per burst is the difference between a write and a write storm on
 * a room the user is not even looking at. Trailing rather than leading, because
 * the last row of a burst is the one worth having.
 */
const STORE_DEBOUNCE_MS = 2000;

let owner: string | null = null;
/**
 * Token → rows, the room shown last at the end. Null is a room that was shown
 * and has no copy yet; an empty list is one known to have nothing.
 */
const recent = new Map<string, ChatHistoryMessage[] | null>();
/** Rows on their way to storage. */
const collected = new Map<
  string,
  { rows: ChatHistoryMessage[]; timer: ReturnType<typeof setTimeout> }
>();
/** Moves with every change to what is kept, so a slow read can tell. */
let changes = 0;

function recentOf(userId: string | null): typeof recent | null {
  if (!userId) return null;
  if (userId !== owner) {
    recent.clear();
    owner = userId;
  }
  return recent;
}

/** What is held of a room about to be shown, which makes it the one shown last. */
export function showRecent(
  userId: string | null,
  token: string | null,
): ChatHistoryMessage[] | null {
  const held = recentOf(userId);
  if (!held || !token) return null;
  const rows = held.get(token) ?? null;
  held.delete(token);
  held.set(token, rows);
  if (held.size > RECENT_ROOMS) held.delete(held.keys().next().value!);
  return rows;
}

/**
 * The device's copy of a room, with the rows still waiting to be stored in it.
 *
 * `readAs` may be a guess at who this is; `writeAs` is null then, and what was
 * read is not held.
 */
export async function readSaved(
  readAs: string | null,
  writeAs: string | null,
  token: string,
): Promise<ChatHistoryMessage[] | null> {
  const asked = changes;
  const stored = await readTranscript(readAs, token);
  if (!stored) return null;
  const rows = mergeRows(stored.messages, collected.get(token)?.rows ?? []);
  // Not over a newer copy, and not when the read may predate a removal.
  if (asked === changes && recentOf(writeAs)?.get(token) === null) {
    recent.set(token, rows);
  }
  return rows.length ? rows : null;
}

/** Replace a room's copy with what the server just sent; none for a room it says is empty. */
export function saveTranscript(
  userId: string | null,
  entry: Parameters<typeof writeTranscript>[1],
): void {
  changes++;
  const held = recentOf(userId);
  // Rows still collected are stored over this page, so they go over it here.
  // Not `set` for a room no longer among the recent ones: this answer is late.
  if (held?.has(entry.roomToken)) {
    const rows = boundRows(readableRows(entry.messages));
    held.set(entry.roomToken, mergeRows(rows, collected.get(entry.roomToken)?.rows ?? []));
  }
  if (entry.messages.length) void writeTranscript(userId, entry);
  // Storing an empty one would hold an eviction slot for a room every read
  // refuses anyway.
  else void deleteTranscript(userId, entry.roomToken);
}

/**
 * Fold a streamed row into a room's copy: in memory now, stored with the rest
 * of its burst. A room with no copy is left with none, as `appendTranscriptRows`
 * says.
 *
 * `whose` is asked again when the rows are stored, since a guess at who this is
 * may have been confirmed by then.
 */
export function collectRow(
  whose: () => string | null,
  token: string,
  row: ChatHistoryMessage,
): void {
  changes++;
  const held = recentOf(whose());
  const rows = held?.get(token);
  if (rows) held!.set(token, mergeRows(rows, readableRows([row])));

  const waiting = collected.get(token);
  if (waiting) {
    waiting.rows.push(row);
    return;
  }
  collected.set(token, {
    rows: [row],
    timer: setTimeout(() => storeCollectedOf(whose, token), STORE_DEBOUNCE_MS),
  });
}

function storeCollectedOf(whose: () => string | null, token: string): void {
  const waiting = collected.get(token);
  if (!waiting) return;
  forgetCollected(token);
  void appendTranscriptRows(whose(), token, waiting.rows);
}

/** Store every collected row now, for a page that may not be here in 2 seconds. */
export function storeCollected(whose: () => string | null): void {
  for (const token of [...collected.keys()]) storeCollectedOf(whose, token);
}

function forgetCollected(token: string): void {
  clearTimeout(collected.get(token)?.timer);
  collected.delete(token);
}

/**
 * Take rows out of memory and out of what is waiting to be stored: a row
 * collected a moment ago would otherwise come back with its burst.
 */
function dropRows(userId: string | null, isGone: (m: ChatHistoryMessage) => boolean): void {
  changes++;
  for (const waiting of collected.values()) {
    waiting.rows = waiting.rows.filter((r) => !isGone(r));
  }
  const held = recentOf(userId);
  if (!held) return;
  for (const [token, rows] of held) {
    if (rows?.some(isGone)) {
      held.set(
        token,
        rows.filter((r) => !isGone(r)),
      );
    }
  }
}

/** Drop deleted messages, whichever rooms they were in. */
export function removeMessages(userId: string | null, msgIds: number[]): void {
  if (!msgIds.length) return;
  const gone = new Set(msgIds);
  dropRows(userId, (m) => typeof m.msg_id === 'number' && gone.has(m.msg_id));
  void removeCachedMessages(userId, msgIds);
}

/** The same for a row drawn from its task, which has no message id. */
export function removeUnstored(
  userId: string | null,
  taskId: number,
  role: ChatHistoryMessage['role'],
): void {
  dropRows(userId, (m) => isUnstoredRow(m, taskId, role));
  void removeCachedUnstored(userId, taskId, role);
}

/** Forget one room, and whatever was collected for it. */
export function forgetTranscript(userId: string | null, token: string): void {
  changes++;
  forgetCollected(token);
  recentOf(userId)?.delete(token);
  void deleteTranscript(userId, token);
}

/** Forget every room of this user's that is not in `tokens`. */
export function keepOnly(userId: string | null, tokens: string[]): void {
  changes++;
  const kept = new Set(tokens);
  const held = recentOf(userId);
  for (const token of [...(held?.keys() ?? [])]) if (!kept.has(token)) held!.delete(token);
  void keepTranscripts(userId, tokens);
}

/**
 * Drop everything held here, storage untouched: the session is over, belongs to
 * somebody else, or asked for its offline data to be cleared.
 */
export function dropHeldTranscripts(): void {
  changes++;
  recent.clear();
  owner = null;
  for (const token of [...collected.keys()]) forgetCollected(token);
}
