/** Views that open an index in the main area rather than a folder. */
export type IndexView =
  'recent' | 'rooms' | 'groups' | 'relics' | 'shares' | 'config' | 'skills' | 'scripts' | 'prompts';

export const INDEX_VIEWS: readonly IndexView[] = [
  'recent',
  'rooms',
  'groups',
  'relics',
  'config',
  'skills',
  'scripts',
  'prompts',
  'shares',
];

export const INDEX_VIEW_LABELS: Record<IndexView, string> = {
  recent: 'Recent',
  rooms: 'Rooms',
  groups: 'Groups',
  relics: 'Relics',
  // Not "Shared with me": My files has a `shared/` folder for Nextcloud shares to the bot.
  shares: 'From other servers',
  config: 'Configuration',
  skills: 'Skill instructions',
  scripts: 'Scripts',
  prompts: 'Prompt files',
};

export function parseIndexView(value: string | null | undefined): IndexView | null {
  return INDEX_VIEWS.find((view) => view === value) ?? null;
}

/** The index a room, group or shared place belongs to, for its breadcrumb and the sidebar's active entry. */
export function indexViewForKind(kind: string | undefined): IndexView | null {
  if (kind === 'room') return 'rooms';
  if (kind === 'group') return 'groups';
  if (kind === 'share') return 'shares';
  return null;
}
