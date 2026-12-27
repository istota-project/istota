import {
  Bell,
  Blocks,
  CalendarDays,
  FileText,
  Globe,
  Inbox,
  Layers,
  ListChecks,
  Mail,
  NotebookPen,
  Plus,
  Rss,
  TrendingUp,
  type LucideIcon,
} from '@lucide/svelte';

/** The icon of each source kind, the same in the block list, the editors and the presets. */
const SOURCE_ICONS: Record<string, LucideIcon> = {
  rss: Rss,
  browse: Globe,
  email: Mail,
  my_email: Inbox,
  calendar: CalendarDays,
  personal_calendar: CalendarDays,
  markets: TrendingUp,
  todos: ListChecks,
  notes: NotebookPen,
  reminders: Bell,
  shared_block: Layers,
  group_memory: NotebookPen,
  group_file: FileText,
  personal_file: FileText,
};

/** The icon for a block or a preset: its one source kind, or the plain block. */
export function blockIcon(sources: { kind: string }[]): LucideIcon {
  const kinds = new Set(sources.map((source) => source.kind));
  return kinds.size === 1 ? sourceIcon(sources[0].kind) : Blocks;
}

export function sourceIcon(kind: string): LucideIcon {
  return SOURCE_ICONS[kind] ?? Blocks;
}

/** A preset with no source yet is the one a person fills in. */
export function presetIcon(sources: { kind: string }[]): LucideIcon {
  return sources.length ? blockIcon(sources) : Plus;
}
