// What a visitor enters in a shared relic: kept in their own browser, and sent
// nowhere. All of one share's pairs are one entry in the viewer's
// `localStorage`, which the app uses too, so no key a page chooses is ever a
// key there, and the size is held here. The page has a cap of its own
// (`istota/relics/storage.js`), but the page is untrusted.

import type { Change, SaveResult } from './saver';

const PREFIX = 'istota:relic-share:';
/** As the server caps an owner's saved data (`istota/relics/store.py`). */
export const MAX_BYTES = 1024 * 1024;
export const MAX_KEYS = 500;
/** For every share this browser has opened, of the five million an origin gets. */
export const MAX_ALL_CHARS = 1_500_000;

type Pair = [string, string];

const isPair = (value: unknown): value is Pair =>
  Array.isArray(value) &&
  value.length === 2 &&
  value.every((part: unknown) => typeof part === 'string');

/** What was entered before, or nothing: also where the browser gives the page no storage. */
export function visitorData(share: string): Pair[] {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(PREFIX + share) ?? '[]');
    return Array.isArray(stored) && stored.every(isPair) ? stored : [];
  } catch {
    return [];
  }
}

function charsOfOthers(own: string): number {
  let chars = 0;
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    if (key?.startsWith(PREFIX) && key !== own) chars += localStorage.getItem(key)?.length ?? 0;
  }
  return chars;
}

function bytesOf(pairs: Map<string, string>): number {
  const encoder = new TextEncoder();
  let bytes = 0;
  for (const pair of pairs) for (const part of pair) bytes += encoder.encode(part).length;
  return bytes;
}

/** Applied to what is stored now, which another tab may have changed. */
export function saveVisitorData(share: string, change: Change): SaveResult {
  const pairs = new Map(change.clear ? [] : visitorData(share));
  for (const key of change.remove ?? []) pairs.delete(key);
  for (const [key, value] of Object.entries(change.set ?? {})) pairs.set(key, value);
  if (pairs.size > MAX_KEYS || bytesOf(pairs) > MAX_BYTES) return 'full';
  const own = PREFIX + share;
  try {
    if (pairs.size === 0) {
      localStorage.removeItem(own);
      return 'saved';
    }
    const text = JSON.stringify([...pairs]);
    if (charsOfOthers(own) + text.length > MAX_ALL_CHARS) return 'full';
    localStorage.setItem(own, text);
    return 'saved';
  } catch (e) {
    return e instanceof DOMException && e.name === 'QuotaExceededError' ? 'full' : 'failed';
  }
}
