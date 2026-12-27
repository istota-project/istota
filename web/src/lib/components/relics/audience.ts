/** The words for who a relic is shared with, as its row and its Share dialog say them. */
import type { RelicReader, RelicShare } from '$lib/api';

/** Why an entry lets nobody in. One that does has no mark. */
export const READER_MARKS: Record<RelicReader['state'], string> = {
  ok: '',
  archived: 'Archived group',
  left: 'You left this group',
  disabled: 'Account disabled',
};

/** How many are named before the rest are counted. */
const NAMED = 3;

export function readerName(kind: RelicReader['kind'], label: string): string {
  return kind === 'group' ? `${label} (group)` : label;
}

/**
 * Who a share opens for now, as the start of a sentence: "Bob and Family
 * (group) get". Empty when none of its entries lets anybody in and it has no link.
 */
export function whoGets({ readers, by_link }: RelicShare): string {
  const reached = readers.filter((reader) => reader.state === 'ok');
  const names = reached.slice(0, NAMED).map((reader) => readerName(reader.kind, reader.label));
  if (reached.length > NAMED) names.push(`${reached.length - NAMED} more`);
  if (by_link) names.push(names.length ? 'anyone with the link' : 'Anyone with the link');
  if (names.length < 2) return names.length ? `${names[0]} gets` : '';
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)} get`;
}
