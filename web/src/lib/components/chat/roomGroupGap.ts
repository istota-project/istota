import type { RoomAudienceGap } from '$lib/api';

/** The names, and how many of `count` people they leave out. */
function listed(names: string[], count: number): string {
  const left = count - names.length;
  const parts = left ? [...names, left === 1 ? '1 other' : `${left} others`] : names;
  return new Intl.ListFormat('en-GB', { type: 'conjunction' }).format(parts);
}

/** Why a group's notes and files are not used in a room, for its settings. */
export function gapReason(gap: RoomAudienceGap, group: string): string {
  const { users, guests, bots, list_unknown } = gap;
  const why: string[] = [];
  if (users.names.length)
    why.push(
      `${listed(users.names, users.count)} ${users.count === 1 ? "isn't" : "aren't"} in the group.`,
    );
  else if (users.count) why.push("Someone here isn't in the group.");
  if (guests.names.length)
    why.push(`${listed(guests.names, guests.count)} can't be matched to anyone in the group.`);
  else if (guests.count) why.push("Someone here can't be identified.");
  if (bots) why.push('Another bot reads this room.');
  if (!why.length && list_unknown) why.push("Who is in the room couldn't be checked.");
  return [`${group}'s notes and files aren't used here.`, ...why].join(' ');
}
