const NOUNS = {
  Chat: ['message', 'messages'],
  Briefings: ['briefing', 'briefings'],
  Feeds: ['entry', 'entries'],
} as const;

export type UnreadSection = keyof typeof NOUNS;

/** "4 unread messages", with the exact count, or '' when there is none to report. */
export function unreadPhrase(section: UnreadSection, count: number | null): string {
  if (!count) return '';
  const [singular, plural] = NOUNS[section];
  return `${count} unread ${count === 1 ? singular : plural}`;
}

/** The accessible name of a link to a section: "Chat, 4 unread messages", or "Chat". */
export function unreadLabel(section: UnreadSection, count: number | null): string {
  const phrase = unreadPhrase(section, count);
  return phrase ? `${section}, ${phrase}` : section;
}
