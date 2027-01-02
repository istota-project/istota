<script lang="ts">
  import type { Traffic, TrafficReview } from '$lib/api';
  import { counted, pathLabel, reviewDays, size } from '$lib/admin/traffic';
  import { formatNumber } from '$lib/usageFormat';
  import {
    Alert,
    Badge,
    Card,
    EmptyState,
    Select,
    StatTile,
    Timestamp,
    type BadgeVariant,
  } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';

  interface Props {
    /** Whether reviews are made. An earlier report stays when they are turned off. */
    on: boolean;
    /** The newest first. */
    reviews: TrafficReview[];
    paths: Traffic['paths'];
  }
  let { on, reviews, paths }: Props = $props();

  const STATE: Record<TrafficReview['state'], { label: string; variant: BadgeVariant } | null> = {
    done: null,
    running: { label: 'Running', variant: 'info' },
    failed: { label: 'Failed', variant: 'warn' },
  };

  let picked = $state<number | null>(null);
  const newest = $derived(reviews.at(0));
  const review = $derived(reviews.find((one) => one.id === picked) ?? newest);

  const day = (iso: string) => formatDate(iso, { dateStyle: 'medium' });
  const options = $derived(
    reviews.map((one) => ({
      value: String(one.id),
      label: day(one.created_at),
      description: STATE[one.state]?.label,
    })),
  );

  function whyFailed(failed: TrafficReview): string {
    const why =
      failed.failure === 'call_failed'
        ? 'The model could not be reached.'
        : failed.failure === 'unreadable'
          ? "The model's answer could not be read."
          : 'The review was cut off.';
    return on && failed === newest ? `${why} Istota tries again after a day.` : why;
  }
</script>

<Card title="Model review">
  {#snippet status()}
    {@const state = review && STATE[review.state]}
    {#if state}<Badge size="sm" variant={state.variant}>{state.label}</Badge>{/if}
    {#if !on}<Badge size="sm" variant="neutral" title="No more reviews are made">Off</Badge>{/if}
  {/snippet}
  {#snippet actions()}
    {#if review && reviews.length > 1}
      <Select
        value={String(review.id)}
        {options}
        ariaLabel="Review of"
        minChars={12}
        onValueChange={(id) => (picked = Number(id))}
      />
    {:else if review}
      <Timestamp class="caption" value={review.created_at} options={{ dateStyle: 'medium' }} />
    {/if}
  {/snippet}

  {#if review}
    {@const { figures, comments, state } = review}
    {#if state === 'failed'}<p class="line">{whyFailed(review)}</p>{/if}
    {#if figures.stopped.length}
      <Alert appearance="inline">
        No longer recorded, though in use before: {figures.stopped
          .map((path) => pathLabel(paths, path))
          .join(', ')}.
      </Alert>
    {/if}
    <p class="line muted">{reviewDays(review)}</p>
    {#if figures.days}
      <div class="card-grid tiles">
        <StatTile label="Tasks" value={formatNumber(figures.tasks)} />
        <StatTile label="Contacts" value={formatNumber(figures.contacts)} />
        <StatTile label="Destinations" value={formatNumber(figures.destinations)} />
        <StatTile label="Sent" value={size(figures.bytes_sent)} />
        <StatTile label="Blocked" value={formatNumber(figures.refusals)} />
        <StatTile label="New findings" value={formatNumber(figures.findings)} />
      </div>
    {/if}
    {#if figures.lines.shown < figures.lines.total}
      <p class="caption">
        The model read {formatNumber(figures.lines.shown)} of {counted(figures.lines.total, 'line')} of
        the record.
      </p>
    {/if}
    {#if state === 'running'}
      <p class="caption">The model is still reading.</p>
    {:else if comments}
      <p class="caption">
        The model commented on {counted(comments, 'finding')}{review === newest
          ? ', in the details above'
          : ''}.
      </p>
    {:else if state === 'done' && figures.days}
      <p class="caption">The model had no comments.</p>
    {/if}
  {:else}
    <EmptyState size="sm">No review yet. The first one starts within an hour.</EmptyState>
  {/if}
</Card>

<style>
  .line {
    font-size: var(--text-sm);
  }
  .tiles {
    --card-min: 5.5rem;
  }
</style>
