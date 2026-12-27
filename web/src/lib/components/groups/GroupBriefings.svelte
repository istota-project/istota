<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { Newspaper } from '@lucide/svelte';
  import { Badge, Button, EmptyState, Card } from '@minot/ui';
  import { channelLabel, derivedTitle } from '$lib/components/briefings/settings/briefingSettings';
  import { cronWords } from '$lib/cronWords';
  import IndexRow from '$lib/components/workspace/IndexRow.svelte';
  import { getGroupBriefings, type GroupBriefingDefinition } from '$lib/api';
  import { formatDateTime } from '@minot/ui/dateFormat';

  // An index into Briefings, which owns reading, editing and delivery choices.
  let { groupId, canAuthor }: { groupId: string; canAuthor: boolean } = $props();
  let items = $state<GroupBriefingDefinition[]>([]);
  let loaded = $state(false);
  let failed = $state(false);

  const q = encodeURIComponent;
  const settingsUrl = (name?: string) =>
    `${base}/briefings/settings/?group=${q(groupId)}&${name ? `briefing=${q(name)}` : 'new=1'}`;

  function readUrl(item: GroupBriefingDefinition): string | null {
    const last = item.last_run;
    if (!last || last.state !== 'published') return null;
    return `${base}/briefings/?group=${q(groupId)}&briefing=${q(item.name)}&run=${last.id}`;
  }

  function status(item: GroupBriefingDefinition): string {
    const parts = [cronWords(item.cron) ?? item.cron, channelLabel(item.channel)];
    const last = item.last_run?.published_at;
    if (last) parts.push(`Last ${formatDateTime(last, { dateStyle: 'medium' })}`);
    else if (item.enabled) parts.push('No editions yet');
    return parts.join(' · ');
  }

  onMount(() => {
    let active = true;
    getGroupBriefings(groupId)
      .then((result) => {
        if (active) items = result.items;
      })
      .catch(() => {
        if (active) failed = true;
      })
      .finally(() => {
        if (active) loaded = true;
      });
    return () => {
      active = false;
    };
  });
</script>

<Card title="Briefings" description="Briefings generated once and shared with this group.">
  {#snippet actions()}
    {#if canAuthor}<Button size="sm" variant="secondary" href={settingsUrl()}>New briefing</Button
      >{/if}
  {/snippet}
  {#if failed}
    <p class="caption">Could not load this group's briefings.</p>
  {:else if loaded && !items.length}
    <EmptyState size="sm">No briefings for this group yet.</EmptyState>
  {:else}
    <ul class="list-reset">
      {#each items as item (item.id)}
        {@const href = readUrl(item)}
        {#snippet draft()}<Badge size="sm">Draft</Badge>{/snippet}
        {#snippet edit()}<Button size="sm" variant="secondary" href={settingsUrl(item.name)}
            >Edit</Button
          >{/snippet}
        <IndexRow
          flush
          icon={Newspaper}
          badges={item.enabled ? undefined : draft}
          trailing={canAuthor ? edit : undefined}
        >
          {#snippet name()}
            {#if href}<a class="index-name" {href}>{item.title || derivedTitle(item.name)}</a
              >{:else}<span class="index-name">{item.title || derivedTitle(item.name)}</span>{/if}
          {/snippet}
          <span class="caption">{status(item)}</span>
        </IndexRow>
      {/each}
    </ul>
  {/if}
</Card>
