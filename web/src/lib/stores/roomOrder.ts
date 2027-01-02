import type { ChatRoom } from '$lib/api';

/**
 * Sidebar room order: most recently active first.
 *
 * The server sends the list in this order already (`db.list_member_rooms`), so
 * this exists for what happens after — a message streaming into a background
 * room has to move it without a refetch, and the 30s rooms poll merges in place
 * rather than adopting the fresh order.
 *
 * `last_activity` is an ISO-UTC string in the same format a message row's
 * `created_at` carries, so it sorts lexicographically and a streamed stamp can
 * be written straight onto the room.
 */

type Listing = Pick<ChatRoom, 'email_thread' | 'listed' | 'archived'>;

/** An email thread the viewer has not listed: it sits in the sidebar's
 * collapsed "Email threads" group, its unread count stays out of the Unread
 * total, and its rows stay out of the aggregate panes. The server applies the
 * same rule to those panes (`db.hidden_room_tokens_for_member`). An archived
 * thread is in Archived only. */
export function isHiddenRoom(room: Listing): boolean {
  return !!room.email_thread && !room.listed && !room.archived;
}

/** A room of the main list, whose counts make the sidebar's totals and whose
 * rows the aggregate panes show. */
export function isListedRoom(room: Listing): boolean {
  return !room.archived && !isHiddenRoom(room);
}

/** The room to open when nobody named one: never an archived room, and an
 * unlisted thread only when there is nothing else. */
export function firstListedRoom(rooms: ChatRoom[]): ChatRoom | undefined {
  return rooms.find(isListedRoom) ?? rooms.find((r) => !r.archived);
}

/** The archived rooms, the one archived last first. By that date rather than by
 * activity, so a message arriving in one does not move it. */
export function archivedRooms(rooms: ChatRoom[]): ChatRoom[] {
  return rooms
    .filter((r) => r.archived)
    .sort((a, b) => (b.archived_at ?? '').localeCompare(a.archived_at ?? ''));
}

/** Descending by `last_activity`, in a new array. Stable, so rooms sharing a
 * stamp — and rooms carrying none at all, which an older backend produces —
 * keep the relative order they arrived in rather than being reversed by a
 * missing key. */
export function sortRoomsByActivity(rooms: ChatRoom[]): ChatRoom[] {
  return rooms.slice().sort((a, b) => (b.last_activity ?? '').localeCompare(a.last_activity ?? ''));
}

/** Advance one room's activity stamp and re-sort.
 *
 * Returns the input array unchanged when nothing moved — an unknown token, no
 * stamp, or a stamp that isn't newer. That last case is the load-bearing one:
 * gap recovery and the reconnect replay both redeliver older rows, and a stamp
 * allowed to go backwards would demote the room the user just spoke in.
 */
export function touchRoomActivity(
  rooms: ChatRoom[],
  token: string,
  at: string | undefined,
): ChatRoom[] {
  if (!at) return rooms;
  const idx = rooms.findIndex((r) => r.token === token);
  if (idx === -1) return rooms;
  if ((rooms[idx].last_activity ?? '') >= at) return rooms;
  const next = rooms.slice();
  next[idx] = { ...next[idx], last_activity: at };
  return sortRoomsByActivity(next);
}
