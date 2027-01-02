import type { ChatRoom } from '$lib/api';

// The words behind a room's glyph, shared by the lists and the chat header so
// they never disagree about what it means.

export const INCOGNITO_ROOM_TITLE = 'Incognito room: nothing here reaches your memory';

export function isTalkRoom(room: Pick<ChatRoom, 'origin' | 'talk_token'>): boolean {
  return room.origin === 'talk' || !!room.talk_token;
}

export function sharedRoomTitle(room: Pick<ChatRoom, 'origin' | 'talk_token'>): string {
  return isTalkRoom(room) ? 'Shared room, also on Nextcloud Talk' : 'Shared room';
}

/** A group room is read-only too (ISSUE-585), so the server says which it is. */
export function isWhatsAppGroup(room: Pick<ChatRoom, 'phone_surface' | 'phone_group'>): boolean {
  return room.phone_surface === 'whatsapp' && !!room.phone_group;
}

export function phoneRoomTitle(
  room: Pick<ChatRoom, 'phone_surface' | 'phone_group' | 'shared'>,
): string {
  if (room.phone_surface === 'sms') return 'SMS conversation';
  if (room.phone_surface === 'email') return 'Email conversation';
  if (!isWhatsAppGroup(room)) return 'WhatsApp conversation';
  return room.shared ? 'WhatsApp group, shared room' : 'WhatsApp group';
}
