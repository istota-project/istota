<script lang="ts">
  import type { Traffic, TrafficEntry, TrafficGroup, TrafficRow } from '$lib/api';
  import {
    NAMED_BY,
    NOTES,
    URL_CHECKS,
    counted,
    destinationOf,
    flagged,
    pathLabel,
    readBefore,
    size,
    startedBy,
    taskPage,
  } from '$lib/admin/traffic';
  import { Badge, Card, DataTable, EmptyState, Timestamp, type DataTableColumn } from '@minot/ui';

  interface Props {
    rows: TrafficRow[];
    group: TrafficGroup;
    truncated: boolean;
    paths: Traffic['paths'];
    /** Nothing was ever recorded, whatever the filters say. */
    fresh: boolean;
  }
  let { rows, group, truncated, paths, fresh }: Props = $props();

  const names = (row: TrafficRow) => row.users.map((user) => user.display_name).join(', ');
  const pathNames = (row: TrafficRow) => row.paths.map((path) => pathLabel(paths, path)).join(', ');
  const namedBy = (row: TrafficRow) => row.named_by.map((who) => NAMED_BY[who]).join(', ') || null;
  const nameOf = (row: TrafficRow) =>
    group === 'task' ? `Task ${row.task_id}` : destinationOf(row);
  /** The kinds of outside content read before, in the rows shown. */
  const kindsOf = (row: TrafficRow) => readBefore(row.entries.flatMap((entry) => entry.read_first));
  const failedChecks = (row: TrafficRow) => URL_CHECKS.filter((check) => row.checks[check.key]);

  const FLAGGED = 'Contacts that failed at least one URL check';

  const shared: DataTableColumn<TrafficRow>[] = [
    {
      key: 'count',
      label: 'Contacts',
      value: (row) => row.count,
      width: '6rem',
      numeric: true,
      sortable: true,
      cardHidden: true,
    },
    {
      key: 'flagged',
      label: 'Flagged',
      value: flagged,
      width: '5.5rem',
      numeric: true,
      sortable: true,
      headerTitle: FLAGGED,
      cardHidden: true,
    },
    {
      key: 'sent',
      label: 'Sent',
      value: (row) => row.bytes_sent,
      width: '5rem',
      numeric: true,
      sortable: true,
      cardHidden: true,
    },
    {
      key: 'last',
      label: 'Last',
      value: (row) => row.last_seen,
      width: '6.5rem',
      sortable: true,
      cardHidden: true,
    },
  ];
  const users: DataTableColumn<TrafficRow> = {
    key: 'users',
    label: 'User',
    value: names,
    width: '7.5rem',
    class: 'traffic-mid',
    cardHidden: true,
  };
  const pathColumn: DataTableColumn<TrafficRow> = {
    key: 'paths',
    label: 'Path',
    value: pathNames,
    width: '9rem',
    class: 'traffic-wide',
    cardHidden: true,
  };
  const COLUMNS: Record<TrafficGroup, DataTableColumn<TrafficRow>[]> = {
    destination: [
      { key: 'name', label: 'Destination', value: destinationOf, grow: true, primary: true },
      users,
      pathColumn,
      {
        key: 'named',
        label: 'Named by',
        value: namedBy,
        width: '7.5rem',
        class: 'traffic-named',
        cardHidden: true,
      },
      ...shared,
    ],
    task: [
      { key: 'name', label: 'Task', value: (row) => row.task_id, grow: true, primary: true },
      users,
      pathColumn,
      {
        key: 'destinations',
        label: 'Sites',
        value: (row) => row.destinations,
        width: '4.5rem',
        numeric: true,
        class: 'traffic-wide',
        cardHidden: true,
      },
      ...shared,
    ],
  };

  const ENTRY_COLUMNS: DataTableColumn<TrafficEntry>[] = [
    { key: 'name', label: '', value: () => null, grow: true, primary: true },
    {
      key: 'path',
      label: 'Path',
      value: (entry) => pathLabel(paths, entry.path),
      width: '9rem',
      class: 'traffic-mid',
      cardHidden: true,
    },
    {
      key: 'named',
      label: 'Named by',
      value: (entry) => (entry.note ? null : NAMED_BY[entry.named_by ?? 'unknown']),
      width: '7.5rem',
      class: 'traffic-mid',
      cardHidden: true,
    },
    ...shared.map(({ key, label, width, numeric, cardHidden }) => ({
      key,
      label,
      width,
      numeric,
      cardHidden,
      value: (entry: TrafficEntry) =>
        ({
          count: entry.count,
          flagged: flagged(entry),
          sent: entry.bytes_sent,
          last: entry.last_seen,
        })[key],
    })),
  ];
  const entryColumns = $derived(
    ENTRY_COLUMNS.map((col) =>
      col.key === 'name' ? { ...col, label: group === 'task' ? 'Destination' : 'Task' } : col,
    ),
  );
</script>

{#snippet summary(row: TrafficRow | TrafficEntry)}
  {[
    row.count || !row.refusals
      ? counted(row.count, 'contact')
      : `${row.refusals.toLocaleString()} refused`,
    row.bytes_sent !== null && size(row.bytes_sent),
    row.would_stop && `${row.would_stop.toLocaleString()} flagged`,
  ]
    .filter(Boolean)
    .join(' · ')} · <Timestamp value={row.last_seen} format="relative" />
{/snippet}

{#snippet badges(row: TrafficRow)}
  {#if row.new}<Badge size="sm" variant="info">New</Badge>{/if}
  {#each row.notes as note (note)}<Badge size="sm" variant="warn">{NOTES[note].label}</Badge>{/each}
  {#if row.other_keys}<Badge size="sm" variant="danger">Other key</Badge>{/if}
  {#if !row.count && row.refusals}<Badge size="sm" variant="neutral">Refused</Badge>{/if}
{/snippet}

{#snippet cell(row: TrafficRow, col: DataTableColumn<TrafficRow>)}
  {#if col.key === 'name'}
    <span class="name">
      <span class="title-card" class:muted={row.note}>
        {#if group === 'task'}#{row.task_id}{:else}{destinationOf(row)}{/if}
      </span>
      {@render badges(row)}
    </span>
    {#if group === 'task'}<div class="caption">{startedBy(row)}</div>{/if}
    <div class="caption card-only">{names(row)} · {@render summary(row)}</div>
  {:else if col.key === 'sent'}
    {size(row.bytes_sent)}
  {:else if col.key === 'last'}
    <Timestamp value={row.last_seen} format="relative" />
  {:else}
    {@const value = col.value(row)}
    {typeof value === 'number' ? value.toLocaleString() : (value ?? '—')}
  {/if}
{/snippet}

{#snippet entryCell(entry: TrafficEntry, col: DataTableColumn<TrafficEntry>)}
  {#if col.key === 'name'}
    {#if group === 'task'}
      <span class:muted={entry.note}>{destinationOf(entry)}</span>
    {:else}
      <a class="num" href={taskPage(entry.task_id, 'network')} aria-label="Task {entry.task_id}"
        >#{entry.task_id}</a
      >
      <span class="muted">{startedBy(entry)}, {entry.user.display_name}</span>
    {/if}
    <div class="caption card-only">
      {pathLabel(paths, entry.path)} · {@render summary(entry)}
    </div>
  {:else if col.key === 'sent'}
    {size(entry.bytes_sent)}
  {:else if col.key === 'last'}
    <Timestamp value={entry.last_seen} format="relative" />
  {:else}
    {@const value = col.value(entry)}
    {typeof value === 'number' ? value.toLocaleString() : (value ?? '—')}
  {/if}
{/snippet}

{#snippet pair(label: string, value: string)}
  <div>
    <dt>{label}</dt>
    <dd>{value}</dd>
  </div>
{/snippet}

<!-- What neither the row nor the table under it says. -->
{#snippet detail(row: TrafficRow)}
  {@const failing = flagged(row)}
  <div class="vstack detail">
    <dl class="kv-stacked">
      {#if group === 'destination' && namedBy(row)}{@render pair('Named by', namedBy(row)!)}{/if}
      {@render pair('Received', size(row.bytes_received))}
      {#if failing !== null}
        {@render pair('Flagged', `${failing.toLocaleString()} of ${counted(row.count, 'contact')}`)}
      {/if}
      {#if row.refusals}{@render pair('Refused', row.refusals.toLocaleString())}{/if}
      {#if row.other_keys}
        {@render pair('With another key', row.other_keys.toLocaleString())}
      {/if}
      {#if kindsOf(row)}{@render pair('Had read', kindsOf(row))}{/if}
      {#if group === 'task'}
        <div>
          <dt>Task</dt>
          <dd>
            <a href={taskPage(row.task_id!, 'network')} aria-label="Task {row.task_id}">Open</a>
          </dd>
        </div>
      {/if}
      {#if failedChecks(row).length}
        <div class="wide">
          <dt>Checks failed</dt>
          <dd class="checks">
            {#each failedChecks(row) as check (check.key)}
              <span>{check.label} <span class="num muted">{row.checks[check.key]}</span></span>
            {/each}
          </dd>
        </div>
      {/if}
    </dl>
    <DataTable
      columns={entryColumns}
      rows={row.entries}
      cell={entryCell}
      rowKey={(entry) => entry.id}
      label={group === 'task' ? `Destinations of task ${row.task_id}` : `Tasks for ${nameOf(row)}`}
      dense
      flush
      cards
    />
    {#if row.entries_total > row.entries.length}
      <p class="caption">
        The newest {row.entries.length} of {row.entries_total.toLocaleString()}.
      </p>
    {/if}
  </div>
{/snippet}

<div class="rows">
  <Card title={group === 'task' ? 'Tasks' : 'Destinations'}>
    {#snippet status()}
      {#if rows.length}<span class="caption num">{rows.length.toLocaleString()}</span>{/if}
    {/snippet}
    {#if truncated}
      <p class="caption">There are more than these. Narrow the filters to see the others.</p>
    {/if}
    {#if rows.length}
      <!-- The columns, and which of them can sort, are read once. -->
      {#key group}
        <DataTable
          columns={COLUMNS[group]}
          {rows}
          {cell}
          {detail}
          rowKey={(row) => row.id}
          rowLabel={nameOf}
          label={group === 'task' ? 'Tasks that sent something' : 'Destinations'}
          bleed
          cards
          onCard
        />
      {/key}
    {:else if fresh}
      <EmptyState size="sm">Nothing is recorded yet.</EmptyState>
    {:else}
      <EmptyState size="sm">Nothing matches these filters.</EmptyState>
    {/if}
  </Card>
</div>

<style>
  .rows {
    display: contents;
  }
  .name {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
    overflow-wrap: anywhere;
  }
  /* A flex item breaks a long host only once it may be narrower than it. */
  .name > .title-card {
    min-width: 0;
  }
  .wide {
    grid-column: 1 / -1;
  }
  .detail {
    padding-top: var(--space-2);
  }
  /* A flush table inside a bleeding one takes the outer one's edge padding. */
  .detail :global(.table--flush :is(th, td):first-child) {
    padding-inline-start: 0;
  }
  .detail :global(.table.table--flush tr) {
    padding-inline: 0;
  }
  /* The row under the detail draws the line. */
  .detail :global(.table--flush > tbody > tr:last-child),
  .detail :global(.table--flush > tbody > tr:last-child > td) {
    border-bottom: 0;
  }
  .checks {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-1) var(--space-4);
  }
  /* The detail has these too, and the destination needs the room. */
  @container (max-width: 70rem) {
    .rows :global(.traffic-wide) {
      display: none;
    }
  }
  @container (max-width: 56rem) {
    .rows :global(.traffic-named) {
      display: none;
    }
  }
  @container (max-width: 50rem) {
    .rows :global(.traffic-mid) {
      display: none;
    }
  }
</style>
