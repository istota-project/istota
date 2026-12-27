<script lang="ts">
  import IndexCaption from './IndexCaption.svelte';
  import { MessageSquare, Users } from '@lucide/svelte';
  import { EmptyState } from '@minot/ui';
  import type { WorkspacePlace } from '$lib/api';
  import IndexRow from './IndexRow.svelte';
  import ReachBadge from './ReachBadge.svelte';

  let {
    label,
    caption,
    reachNote = null,
    empty,
    places,
    href,
    onNavigate,
  }: {
    label: string;
    caption: string;
    /** The bot icon's sentence for the whole list, when every entry shares one reach. */
    reachNote?: string | null;
    empty: string;
    places: WorkspacePlace[];
    href: (place: string, path?: string) => string;
    onNavigate: (event: MouseEvent, place: string, path?: string) => void;
  } = $props();
</script>

<section class="index" aria-label={label}>
  {#if places.length}
    <IndexCaption {caption} {reachNote} />
    <ul class="list-reset">
      {#each places as place (place.id)}
        <IndexRow icon={place.kind === 'group' ? Users : MessageSquare}>
          {#snippet name()}
            <a
              class="index-name truncate"
              href={href(place.id)}
              onclick={(event) => onNavigate(event, place.id)}
              title={place.label}>{place.label}</a
            >
          {/snippet}
          {#snippet badges()}<ReachBadge access={place.reach.private} />{/snippet}
        </IndexRow>
      {/each}
    </ul>
  {:else}
    <EmptyState>{empty}</EmptyState>
  {/if}
</section>
