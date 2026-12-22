<script lang="ts">
  /**
   * What a scheduled job declared in CRON.md and waits on, under the reply of the
   * web task that wrote the job (#1336).
   *
   * Every field is server data from `describe_subject`, and every decision goes
   * through the Settings routes by way of `DeclaredRequests`, the component the
   * Settings card renders, so Approve all here shows the same confirmation: every
   * name, the unbounded-skill warning, and the job's text when the set raises the
   * reach. An item the stream's byte budget stubbed has no text, so it offers no
   * approval that needs it and sends the reader to Settings instead.
   */
  import { base } from '$app/paths';
  import type { NetworkRequest } from '$lib/api';
  import { CronSchedule, DeclaredRequests } from '$lib/components/settings';
  import { credentialOf } from '$lib/settings/jobState';
  import { Button, Icon, Timestamp } from '@minot/ui';
  import type { DateFormatOptions } from '@minot/ui/dateFormat';
  import { Globe } from '@lucide/svelte';

  let {
    request,
    onChanged,
    onDecided,
  }: {
    request: NetworkRequest;
    /** A decision landed or was refused: read the set again. */
    onChanged: () => void | Promise<void>;
    /** A decision landed, before the refresh: for the line the reply keeps after. */
    onDecided?: (decision: 'approved' | 'denied', entries: string[]) => void;
  } = $props();

  // The next run as the jobs list shows it, without seconds, in the reader's zone.
  const NEXT_RUN: DateFormatOptions = {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  };

  // What `DeclaredRequests` lists. With nothing left there is nothing to decide,
  // and the next snapshot takes the item away.
  const open = $derived(
    request.network.refused.some(
      (row) =>
        row.origin === 'declared' && row.entry !== 'mail' && credentialOf(row.entry) === null,
    ),
  );
  const settingsHref = $derived(`${base}/settings/jobs?job=${request.job_id}`);
</script>

{#if open}
  <article class="network-request-card" aria-label="Network access for {request.name}">
    <div class="request-head">
      <span class="micro-label"><Icon icon={Globe} size="xs" /> Network access</span>
      <span class="request-job">{request.name}</span>
      <span class="caption">
        <CronSchedule cron={request.cron} />
        {#if request.next_run_at}
          · next run <Timestamp value={request.next_run_at} format="datetime" options={NEXT_RUN} />
        {/if}
      </span>
    </div>
    <DeclaredRequests
      subject={request.network}
      heading="Declared in CRON.md"
      caption="This job runs without these until you decide."
      textWithheld={request.truncated === true}
      {settingsHref}
      {onChanged}
      {onDecided}
    />
    <div class="request-actions">
      <Button size="sm" variant="secondary" href={settingsHref}>Open in Settings</Button>
    </div>
  </article>
{/if}

<style>
  .network-request-card {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    background: var(--surface-base);
    border: 1px solid var(--border-default);
    /* The "waiting on you" edge `DraftCard` carries. */
    border-left: 3px solid var(--status-warn-fg);
    border-radius: var(--radius-card);
    /* Uniform, as `DraftCard`, `.external` and `.cmd-output` are: the filled blocks
       of a turn's content column start their text at one inset. */
    padding: var(--space-2);
    font-size: var(--text-sm);
  }
  .request-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-2);
  }
  .request-head :global(.micro-label) {
    display: inline-flex;
    align-items: center;
    gap: 0.3em;
  }
  .request-job {
    font-weight: var(--weight-semibold);
    overflow-wrap: anywhere;
  }
  /* The section heading inside sits at the card's step, as a `Card`'s bare `h3` does. */
  .network-request-card :global(h3) {
    font-size: var(--text-sm);
  }
  .request-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }
</style>
