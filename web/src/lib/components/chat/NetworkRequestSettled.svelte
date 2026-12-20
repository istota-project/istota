<script lang="ts">
  /**
   * The line a reply keeps once its network request card has gone: what this tab
   * decided for the job (#1336). Client state only; Settings holds the record.
   */
  import { base } from '$app/paths';
  import type { SettledNetworkRequest } from '$lib/api';
  import { entryLabel } from '$lib/settings/jobState';

  let { settled }: { settled: SettledNetworkRequest } = $props();

  const summary = $derived.by(() => {
    const approved = settled.approved.map(entryLabel);
    const denied = settled.denied.map(entryLabel);
    if (denied.length === 0) return `approved ${approved.join(', ')}`;
    if (approved.length === 0) return `denied ${denied.join(', ')}`;
    return `approved ${approved.join(', ')}; denied ${denied.join(', ')}`;
  });
</script>

<p class="caption network-request-settled" role="status">
  Network access for <span class="settled-job">{settled.name}</span>: {summary}.
  <a href="{base}/settings/jobs?job={settled.job_id}">Open in Settings</a>
</p>

<style>
  .network-request-settled {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .settled-job {
    font-weight: var(--weight-semibold);
  }
</style>
