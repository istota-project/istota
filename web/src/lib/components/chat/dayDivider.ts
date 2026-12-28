import { isClientOnly, type ChatMessage } from '$lib/stores/segments';

function localDayKey(iso: string): string | null {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

/** Whether row `i` is the first drawn row of its calendar day, in the viewer's
 * timezone. `moved` holds the cids `placeSteerNotes` drew away from their own
 * time: they open no day, and the row after one is compared past it. */
export function startsNewDay(
  rows: ChatMessage[],
  i: number,
  moved: ReadonlySet<number> = new Set(),
): boolean {
  const m = rows[i];
  if (!m?.createdAt) return false;
  // A client-only row is a pending action, not a day in the history, and it
  // is deliberately pinned below every server row (ISSUE-351). Its stamp is
  // when it was typed — a restored queued entry keeps that for up to a week
  // — so dating it draws "Yesterday" underneath today's conversation and the
  // transcript reads as running backwards.
  if (isClientOnly(m)) return false;
  if (moved.has(m.cid)) return false;
  const day = localDayKey(m.createdAt);
  if (!day) return false;
  let before = i - 1;
  while (before >= 0 && moved.has(rows[before].cid)) before--;
  if (before < 0) return true;
  const prev = rows[before].createdAt;
  return day !== (prev ? localDayKey(prev) : null);
}
