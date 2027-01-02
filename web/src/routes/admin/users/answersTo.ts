/** `answers_to` as the admin editor's three choices; the server parses and checks it. */
export type AnswersToKind = 'self' | 'user' | 'group';

export function answersToKind(value: string | undefined): AnswersToKind {
  if (value?.startsWith('user:')) return 'user';
  if (value?.startsWith('group:')) return 'group';
  return 'self';
}

/** A person or a group was chosen as the kind, and none picked yet. */
export function answersToIncomplete(value: string | undefined): boolean {
  return value === 'user:' || value === 'group:';
}

/** The room that goes with a pick: the stored one where the stored group is picked again. */
export function answersToRoom(value: string, stored: { value: string; room: string }): string {
  return value === stored.value ? stored.room : '';
}

/** Whether sending from the account's own address is on the form. Stored for an
 *  account with a user of its own, it stays there so that it can be turned off. */
export function showsOwnAddress(
  value: string | undefined,
  stored: { value: string | undefined; on: boolean | undefined },
  admin: boolean,
): boolean {
  const self = (v: string | undefined) => admin || answersToKind(v) === 'self';
  return !self(value) || (!!stored.on && self(stored.value));
}

export function timeoutText(minutes: number): string {
  const [count, unit] =
    minutes >= 60 && minutes % 60 === 0 ? [minutes / 60, 'hour'] : [minutes, 'minute'];
  return `${count} ${unit}${count === 1 ? '' : 's'}`;
}
