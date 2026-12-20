<script lang="ts">
  /**
   * The line a reply keeps once its network request card has gone: what this tab
   * decided for the job (#1336). Client state only; Settings holds the record.
   */
  import { base } from '$app/paths';
  import type { SettledNetworkRequest } from '$lib/api';
  import { entryKind, entryWords, orderEntries } from '$lib/settings/jobState';

  let { settled }: { settled: SettledNetworkRequest } = $props();

  const groups = $derived(
    [
      { verb: 'approved', entries: orderEntries(settled.approved, (entry) => entry) },
      { verb: 'denied', entries: orderEntries(settled.denied, (entry) => entry) },
    ].filter((group) => group.entries.length > 0),
  );
</script>

{#snippet entries(list: string[])}
  {#each list as entry, index (entry)}{index > 0 ? ', ' : ''}<span
      class:mono={entryKind(entry) === 'host'}
      class:settled-access={entryKind(entry) === 'access'}
      title={entry}>{entryWords(entry)}</span
    >{/each}
{/snippet}

<p class="caption network-request-settled" role="status">
  Network access for <span class="settled-job">{settled.name}</span>:
  {#each groups as group, index (group.verb)}{index > 0 ? '; ' : ''}{group.verb}
    {@render entries(group.entries)}{/each}.
  <a href="{base}/settings/jobs?job={settled.job_id}">Open in Settings</a>
</p>

<style>
  .network-request-settled {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .settled-job,
  .settled-access {
    font-weight: var(--weight-semibold);
  }
</style>
