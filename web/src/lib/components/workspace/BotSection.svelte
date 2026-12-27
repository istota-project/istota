<script lang="ts">
  import { Icon, CategoryGroup, ListRow } from '@minot/ui';
  import {
    AppWindow,
    BookOpen,
    FileCode,
    FileText,
    Globe,
    History,
    House,
    MessageSquare,
    SlidersHorizontal,
    TriangleAlert,
    Users,
  } from '@lucide/svelte';
  import type { WorkspacePlace } from '$lib/api';
  import TaskReachIcon from './TaskReachIcon.svelte';
  import { reachesTasks } from './reach';
  import type { IndexView } from './indexViews';

  let {
    label,
    home,
    views,
    warnings = {},
    current,
    viewOpen,
    relicsHref,
    href,
    viewHref,
    onNavigate,
    onNavigateView,
  }: {
    label: string;
    home: WorkspacePlace | undefined;
    views: IndexView[];
    /** An entry whose index has a problem to look at, with the warning's accessible label. */
    warnings?: Partial<Record<IndexView, string>>;
    /** The entry the main area is showing: a view, or `home` for My files. */
    current: IndexView | 'home' | null;
    /** False while a room or group folder is open: its index entry is then an ancestor, not the page. */
    viewOpen: boolean;
    /** The Relics page, which is not part of this one; absent where relics are off. */
    relicsHref?: string;
    href: (place: string, path?: string) => string;
    viewHref: (view: IndexView) => string;
    onNavigate: (event: MouseEvent, place: string, path?: string) => void;
    onNavigateView: (event: MouseEvent, view: IndexView) => void;
  } = $props();

  type Entry = { view: IndexView; label: string; icon: typeof House };
  // Relics goes between the two.
  const PLACE_ENTRIES: Entry[] = [
    { view: 'recent', label: 'Recent', icon: History },
    { view: 'rooms', label: 'Rooms', icon: MessageSquare },
    { view: 'groups', label: 'Groups', icon: Users },
  ];
  const FILE_ENTRIES: Entry[] = [
    { view: 'config', label: 'Configuration', icon: SlidersHorizontal },
    { view: 'skills', label: 'Skill instructions', icon: BookOpen },
    { view: 'scripts', label: 'Scripts', icon: FileCode },
    { view: 'prompts', label: 'Prompt files', icon: FileText },
    { view: 'shares', label: 'From other servers', icon: Globe },
  ];
</script>

{#snippet rows(entries: Entry[])}
  {#each entries.filter((entry) => views.includes(entry.view)) as entry (entry.view)}
    <ListRow
      href={viewHref(entry.view)}
      active={current === entry.view}
      aria-current={current === entry.view ? (viewOpen ? 'page' : 'location') : undefined}
      onclick={(event) => onNavigateView(event, entry.view)}
    >
      {#snippet icon()}<span class="entry-icon"><Icon icon={entry.icon} size="sm" /></span
        >{/snippet}
      {entry.label}
      {#snippet badge()}
        {#if warnings[entry.view]}
          <span class="view-warning">
            <Icon icon={TriangleAlert} size="sm" label={warnings[entry.view]} />
          </span>
        {/if}
      {/snippet}
    </ListRow>
  {/each}
{/snippet}

<section aria-label={label}>
  <CategoryGroup {label} collapsible defaultOpen storageKey="workspace:section:bot">
    {#if home}
      <ListRow
        href={href(home.id)}
        active={current === 'home'}
        title={home.label}
        aria-describedby={reachesTasks(home.reach.private) ? `task-reach-${home.id}` : undefined}
        onclick={(event) => onNavigate(event, home.id)}
      >
        {#snippet icon()}<span class="entry-icon"><Icon icon={House} size="sm" /></span>{/snippet}
        {home.label}
        {#snippet badge()}
          <TaskReachIcon access={home.reach.private} botName={label} id={`task-reach-${home.id}`} />
        {/snippet}
      </ListRow>
    {/if}
    {@render rows(PLACE_ENTRIES)}
    {#if relicsHref}
      <ListRow href={relicsHref}>
        {#snippet icon()}<span class="entry-icon"><Icon icon={AppWindow} size="sm" /></span
          >{/snippet}
        Relics
      </ListRow>
    {/if}
    {@render rows(FILE_ENTRIES)}
  </CategoryGroup>
</section>

<style>
  .entry-icon {
    display: inline-flex;
    color: var(--accent-amber);
  }
  .view-warning {
    display: flex;
    color: var(--status-warn-fg);
  }
</style>
