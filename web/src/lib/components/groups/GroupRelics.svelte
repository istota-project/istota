<script lang="ts">
  import { base } from '$app/paths';
  import { AppWindow } from '@lucide/svelte';
  import { Card, EmptyState } from '@minot/ui';
  import type { SharedRelic } from '$lib/api';
  import IndexRow from '$lib/components/workspace/IndexRow.svelte';
  import { getCurrentUser } from '$lib/userContext';

  let { relics }: { relics: SharedRelic[] } = $props();
  const current = getCurrentUser();

  function sharedBy({ owner }: SharedRelic): string {
    return owner.user_id === current.user.username ? 'you' : owner.display_name;
  }
</script>

<Card title="Relics" description="Pages, lists and small apps members shared with this group.">
  {#if relics.length}
    <ul class="list-reset">
      {#each relics as relic (relic.id)}
        <IndexRow flush icon={AppWindow}>
          {#snippet name()}
            <!-- The server's page, not the app's. -->
            <a class="index-name" href={relic.address} data-sveltekit-reload>{relic.title}</a>
          {/snippet}
          <span class="caption">Shared by {sharedBy(relic)}</span>
        </IndexRow>
      {/each}
    </ul>
  {:else}
    <EmptyState size="sm">
      No relics are shared with this group. You can share one of yours in
      <a href="{base}/files?view=relics">Files</a>.
    </EmptyState>
  {/if}
</Card>
