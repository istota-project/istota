<script lang="ts">
  import { onDestroy, untrack } from 'svelte';
  import {
    Card,
    ConfirmDialog,
    DataTable,
    EmptyState,
    KebabMenu,
    LoadMore,
    LoadState,
    Select,
    Timestamp,
    type DataTableColumn,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { deleteHealthStat, listHealthStats, type DisplayUnits, type HealthStat } from '$lib/api';
  import { formatStat, metricLabel } from '$lib/health/units';

  interface Props {
    /** The metrics the user has measurements of, for the filter. */
    metrics: string[];
    /** The start of the range the page shows. */
    since?: string;
    displayUnits: DisplayUnits;
    /** After a measurement is deleted: what the page derives from it is out of date. */
    onDeleted: () => void;
  }

  let { metrics, since, displayUnits, onDeleted }: Props = $props();

  const PAGE = 50;

  let metric = $state('');
  let rows: HealthStat[] = $state([]);
  let hasMore = $state(false);
  let loading = $state(true);
  let loadingMore = $state(false);
  let error = $state('');
  let moreError = $state('');

  const metricOptions = $derived([
    { value: '', label: 'All metrics' },
    ...metrics
      .map((m) => ({ value: m, label: metricLabel(m) }))
      .sort((a, b) => a.label.localeCompare(b.label)),
  ]);

  const loads = latest();
  onDestroy(() => loads.dispose());

  function fetchPage(offset: number) {
    return listHealthStats({ metric, since, limit: PAGE, offset }).then((r) => r.stats);
  }

  async function load() {
    const current = loads.next();
    loading = true;
    error = '';
    moreError = '';
    try {
      const stats = await fetchPage(0);
      if (!current()) return;
      rows = stats;
      hasMore = stats.length === PAGE;
    } catch (e) {
      if (!current()) return;
      // Rows of the last filter under the new one would be the wrong answer.
      rows = [];
      error = e instanceof Error ? e.message : 'Failed to load measurements';
    } finally {
      if (current()) {
        loading = false;
        loadingMore = false;
      }
    }
  }

  async function loadMore() {
    const current = loads.next();
    loadingMore = true;
    moreError = '';
    try {
      const stats = await fetchPage(rows.length);
      if (!current()) return;
      // A measurement logged since the first page moves every later one down.
      const held = new Set(rows.map((r) => r.id));
      const fresh = stats.filter((s) => !held.has(s.id));
      // A page of nothing new means a sync put that many above these rows; the
      // offset would stay where it is, so read from the top again.
      if (stats.length === PAGE && fresh.length === 0) return void load();
      rows = [...rows, ...fresh];
      hasMore = stats.length === PAGE;
    } catch (e) {
      if (current()) moreError = e instanceof Error ? e.message : 'Failed to load measurements';
    } finally {
      if (current()) loadingMore = false;
    }
  }

  $effect(() => {
    void metric;
    void since;
    untrack(load);
  });

  // The filter's metric can go with its last measurement.
  $effect(() => {
    if (metric && !metrics.includes(metric)) metric = '';
  });

  function valueText(stat: HealthStat): string {
    if (stat.value == null) return '—';
    const shown = formatStat(stat.metric, stat.value, stat.unit, displayUnits);
    return `${shown.value} ${shown.unit}`;
  }

  // A lab report and `log --date 2026-05-08` store a day with no time.
  function dateFormatOf(stat: HealthStat): 'date' | 'datetime' {
    return /^\d{4}-\d{2}-\d{2}$/.test(stat.measured_at) ? 'date' : 'datetime';
  }

  function sourceText(stat: HealthStat): string {
    if (stat.source === 'garmin') return 'Garmin';
    if (stat.source === 'lab_panel') return 'Lab report';
    return stat.source === 'manual' ? '' : stat.source;
  }

  const columns: DataTableColumn<HealthStat>[] = [
    { key: 'metric', label: 'Metric', value: (s) => s.metric, primary: true, grow: true },
    { key: 'value', label: 'Value', value: (s) => s.value, width: '20%', cardHidden: true },
    {
      key: 'measured',
      label: 'Measured',
      value: (s) => s.measured_at,
      width: '25%',
      cardHidden: true,
    },
    { key: 'source', label: 'Source', value: sourceText, width: '15%', cardHidden: true },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];

  const deleteTarget = createConfirm<HealthStat>();

  async function performDelete() {
    const target = deleteTarget.target;
    if (!target) return;
    // A failure is thrown to the dialog, which stays open and shows it.
    await deleteHealthStat(target.id);
    rows = rows.filter((r) => r.id !== target.id);
    onDeleted();
  }
</script>

{#snippet cell(stat: HealthStat, col: DataTableColumn<HealthStat>)}
  {#if col.key === 'metric'}
    <div class="hstack metric">
      <span class="title-card">{metricLabel(stat.metric)}</span>
      <span class="card-only num">{valueText(stat)}</span>
    </div>
    <p class="caption card-only">
      <Timestamp value={stat.measured_at} format={dateFormatOf(stat)} />{sourceText(stat)
        ? ` · ${sourceText(stat)}`
        : ''}
    </p>
    {#if stat.notes}<p class="caption">{stat.notes}</p>{/if}
  {:else if col.key === 'value'}
    <span class="num">{valueText(stat)}</span>
  {:else if col.key === 'measured'}
    <Timestamp value={stat.measured_at} format={dateFormatOf(stat)} />
  {:else if col.key === 'source'}
    {sourceText(stat)}
  {:else}
    <KebabMenu
      ariaLabel="Actions for {metricLabel(stat.metric)} {valueText(stat)}"
      items={[{ label: 'Delete', danger: true, onSelect: () => deleteTarget.ask(stat) }]}
    />
  {/if}
{/snippet}

<div class="measurements">
  <Card title="Measurements">
    {#snippet actions()}
      <Select
        value={metric}
        options={metricOptions}
        onValueChange={(v) => (metric = v)}
        ariaLabel="Show measurements of"
      />
    {/snippet}
    <LoadState
      scope="card"
      {loading}
      {error}
      hasData={rows.length > 0}
      empty={rows.length === 0}
      onRetry={load}
    >
      {#snippet emptyState()}
        <EmptyState size="sm">No measurements in this range.</EmptyState>
      {/snippet}
      <DataTable
        {rows}
        {columns}
        {cell}
        label="Measurements"
        rowKey={(stat) => stat.id}
        dense
        cards
        onCard
        bleed
      />
      <LoadMore onload={loadMore} {hasMore} loading={loadingMore} error={moreError} />
    </LoadState>
  </Card>
</div>

{#if deleteTarget.target}
  {@const stat = deleteTarget.target}
  <ConfirmDialog
    bind:open={deleteTarget.open}
    title="Delete measurement"
    confirmLabel="Delete"
    confirmVariant="danger"
    onConfirm={performDelete}
  >
    {#snippet body()}
      <p>
        Are you sure you want to delete <strong>{metricLabel(stat.metric)} {valueText(stat)}</strong
        >
        from <Timestamp value={stat.measured_at} format={dateFormatOf(stat)} />? It goes from the
        charts and from what the assistant reads. This cannot be undone.
      </p>
      {#if stat.source === 'garmin'}
        <p>It came from Garmin. A Garmin sync that covers its day adds it again.</p>
      {:else if stat.source === 'lab_panel'}
        <p>
          It came from a lab report. Saving that report again adds it back. To correct the value,
          change it in the report under Labs.
        </p>
      {/if}
    {/snippet}
  </ConfirmDialog>
{/if}

<style>
  .measurements {
    margin-top: var(--space-4);
  }
  /* The value stands at the row's end on a phone, where the columns are gone. */
  .metric {
    align-items: baseline;
    justify-content: space-between;
  }
</style>
