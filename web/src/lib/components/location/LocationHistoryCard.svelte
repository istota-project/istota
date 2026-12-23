<script lang="ts">
  /**
   * What location history is stored, and deleting a range of it.
   *
   * The server computes the bounds and counts: the card shows how much a range
   * holds, and Delete asks once more, so the dialog states the bounds the
   * delete then uses. Shown with the module off as well, since turning
   * location off keeps what is stored.
   */
  import { onMount } from 'svelte';
  import {
    deleteLocationHistory,
    getLocationHistorySummary,
    previewLocationHistoryDelete,
    type LocationHistoryPreview,
    type LocationHistoryRange,
    type LocationHistorySummary,
  } from '$lib/api';
  import { formatCount } from '$lib/format';
  import { formatNumber } from '$lib/usageFormat';
  import { bumpDiscoverDirty, onPlaceDeselect, reloadPlaces } from '$lib/stores/location';
  import { Button, Card, ConfirmDialog, EmptyState, Field, Input, Select } from '@minot/ui';
  import { formatDate, formatDateTime, localDateISO } from '@minot/ui/dateFormat';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import { failureMessage } from '@minot/ui/ui/failure';

  const RANGES = [
    { value: 'hour', label: 'Last hour' },
    { value: 'day', label: 'Last 24 hours' },
    { value: 'week', label: 'Last 7 days' },
    { value: 'all', label: 'Everything' },
    { value: 'days', label: 'Custom dates' },
  ];
  // Typing a date changes the field once per digit group.
  const COUNT_DELAY_MS = 250;

  let summary = $state<LocationHistorySummary | null>(null);
  let loadError = $state('');
  let choice = $state('hour');
  let from = $state('');
  let to = $state('');
  let found = $state<{ points: number; visits: number } | null>(null);
  let countFailed = $state(false);
  let recount = $state(0);
  let checking = $state(false);
  let confirmOpen = $state(false);
  let asked = $state<{ range: LocationHistoryRange; preview: LocationHistoryPreview } | null>(null);
  let summaryEl = $state<HTMLDivElement>();

  const stored = $derived(summary !== null && (summary.points > 0 || summary.visits > 0));
  // en-CA is the one locale that writes a date as YYYY-MM-DD. An account zone
  // this browser does not know leaves the browser's own date.
  const today = $derived.by(() => {
    try {
      return formatDate(new Date().toISOString(), {
        locale: 'en-CA',
        timeZone: summary?.timezone,
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
      });
    } catch {
      return localDateISO();
    }
  });
  const fromError = $derived(from && to && from > to ? 'The first day is after the last one.' : '');
  const toError = $derived(to && to > today ? 'The last day is in the future.' : '');

  const range = $derived.by((): LocationHistoryRange | null => {
    if (choice !== 'days') return { range: choice as 'hour' | 'day' | 'week' | 'all' };
    return from && to && !fromError && !toError ? { range: 'days', from, to } : null;
  });
  const nothing = $derived(found !== null && found.points === 0 && found.visits === 0);

  /** What the range holds, or why the button is off. A field's own error says the rest. */
  const status = $derived.by(() => {
    if (!range) return fromError || toError ? '' : 'Choose the first and the last day.';
    if (countFailed) return 'Could not count what is stored in this time.';
    if (!found) return 'Counting…';
    if (nothing) return 'Nothing is stored in this time. A phone may still send points later.';
    return `${held(found)} in this time.`;
  });
  const action = $derived(
    range && found && !nothing
      ? `Delete ${found.points > 0 ? formatCount(found.points, 'point') : formatCount(found.visits, 'visit')}`
      : 'Delete history',
  );

  function held(counts: { points: number; visits: number }): string {
    return `${formatCount(counts.points, 'point')} and ${formatCount(counts.visits, 'visit')}`;
  }

  function at(iso: string, zone: string): string {
    try {
      return formatDateTime(iso, { dateStyle: 'medium', timeStyle: 'short', timeZone: zone });
    } catch {
      return formatDateTime(iso, { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' });
    }
  }

  async function load() {
    loadError = '';
    try {
      summary = await getLocationHistorySummary();
    } catch (e) {
      loadError = failureMessage(e, 'Could not load your location history.');
    }
  }

  $effect(() => {
    void recount;
    const wanted = range;
    found = null;
    countFailed = false;
    if (!wanted || !stored) return;
    let current = true;
    const timer = setTimeout(
      async () => {
        try {
          const { points, visits } = await previewLocationHistoryDelete(wanted);
          if (current) found = { points, visits };
        } catch {
          if (current) countFailed = true;
        }
      },
      wanted.range === 'days' ? COUNT_DELAY_MS : 0,
    );
    return () => {
      current = false;
      clearTimeout(timer);
    };
  });

  async function ask() {
    if (checking || !range) return;
    checking = true;
    const wanted = range;
    try {
      const preview = await previewLocationHistoryDelete(wanted);
      asked = { range: wanted, preview };
      confirmOpen = true;
    } catch (e) {
      notifyError(failureMessage(e, 'Could not check that range.'));
    } finally {
      checking = false;
    }
  }

  const message = $derived.by(() => {
    if (!asked) return '';
    const { range: chosen, preview } = asked;
    let what = 'all of your location history';
    if (chosen.range === 'days') {
      const days =
        chosen.from === chosen.to
          ? `of ${formatDate(chosen.from)}`
          : `from ${formatDate(chosen.from)} to ${formatDate(chosen.to)}, both days included`;
      what = `your location history ${days} (${preview.timezone} time)`;
    } else if (preview.since) {
      what = `your location history from ${at(preview.since, preview.timezone)} until now (${preview.timezone} time)`;
    }
    return (
      `Are you sure you want to delete ${what}? ` +
      `That is ${held(preview)}. Your saved places stay. This cannot be undone.`
    );
  });

  async function remove() {
    if (!asked) return;
    const { range: chosen, preview } = asked;
    try {
      const result = await deleteLocationHistory(chosen, preview);
      notifySuccess(`Deleted ${held(result)}.`);
      // The Location layout outlives this page: the open place's visit counts,
      // the distances in its list and the suggested areas come from the points.
      $onPlaceDeselect?.();
      bumpDiscoverDirty();
      reloadPlaces().catch(() => {});
      focusSummaryOnceClosed();
    } catch (e) {
      notifyError(failureMessage(e, 'Could not delete your location history.'));
    }
    await load();
    recount += 1;
  }

  /** The dialog gives focus back to the Delete button, which is off once its range is empty. */
  function focusSummaryOnceClosed() {
    const wait = () => {
      if (!summaryEl?.isConnected) return;
      if (confirmOpen || document.querySelector('[role="dialog"]')) requestAnimationFrame(wait);
      else summaryEl.focus();
    };
    requestAnimationFrame(wait);
  }

  onMount(load);
</script>

<Card
  title="Location history"
  description="Where you were, from your devices and imported tracks. Deleting a time range also deletes the visits in it."
>
  {#if loadError}
    <p class="description">{loadError}</p>
    <div>
      <Button variant="secondary" size="sm" onclick={load}>Retry</Button>
    </div>
  {:else if !summary}
    <p class="description">Loading location history…</p>
  {:else}
    <div class="summary" tabindex="-1" bind:this={summaryEl}>
      {#if stored}
        <dl class="kv">
          <dt>Points</dt>
          <dd>{formatNumber(summary.points)}</dd>
          <dt>Visits</dt>
          <dd>{formatNumber(summary.visits)}</dd>
          {#if summary.first && summary.last}
            <dt>First point</dt>
            <dd>{at(summary.first, summary.timezone)}</dd>
            <dt>Last point</dt>
            <dd>{at(summary.last, summary.timezone)}</dd>
          {/if}
        </dl>
      {:else}
        <EmptyState size="sm">No location history is stored.</EmptyState>
      {/if}
    </div>
    {#if stored}
      <Field label="Time range to delete">
        <Select bind:value={choice} options={RANGES} fullWidth />
      </Field>
      {#if choice === 'days'}
        <div class="dates">
          <Field label="First day" error={fromError}>
            <Input type="date" bind:value={from} max={to && to < today ? to : today} />
          </Field>
          <Field label="Last day" error={toError}>
            <Input type="date" bind:value={to} max={today} />
          </Field>
        </div>
        <p class="caption">Whole days in your time zone, {summary.timezone}. Both are included.</p>
      {/if}
      <p class="description status" role="status">{status}</p>
    {/if}
  {/if}

  {#snippet footer()}
    {#if stored && !loadError}
      <!-- Not disabled while checking: a disabled button drops the focus the dialog returns to. -->
      <Button
        variant="danger"
        onclick={ask}
        disabled={!range || nothing}
        title={!range || nothing ? status || fromError || toError : undefined}
      >
        {checking ? 'Checking…' : action}
      </Button>
    {/if}
  {/snippet}
</Card>

<ConfirmDialog
  bind:open={confirmOpen}
  title="Delete location history"
  {message}
  confirmLabel="Delete"
  busyLabel="Deleting…"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  /* Focused by script after a delete, never by Tab. */
  .summary:focus {
    outline: none;
  }

  dd {
    color: var(--text-secondary);
  }

  /* Kept in the page for screen readers, without the gap an empty line leaves. */
  .status:empty {
    position: absolute;
  }

  .dates {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(11rem, 100%), 1fr));
    align-items: start;
    gap: var(--space-3);
    max-width: 24rem;
  }
</style>
