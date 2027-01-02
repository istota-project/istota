<script lang="ts">
  import type { SiteRule, Traffic, TrafficEntry, TrafficGroup, TrafficRow } from '$lib/api';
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
    whyBlocked,
  } from '$lib/admin/traffic';
  import {
    RULE,
    list,
    ruleItems,
    rulesOn,
    siteOf,
    type SiteRuleDraft,
    type Standing,
  } from '$lib/admin/sites';
  import { formatNumber } from '$lib/usageFormat';
  import {
    Badge,
    Card,
    DataTable,
    EmptyState,
    KebabMenu,
    LoadMore,
    Timestamp,
    type DataTableColumn,
  } from '@minot/ui';

  interface Props {
    /** The pages read so far, of `total` rows. */
    rows: TrafficRow[];
    total: number;
    group: TrafficGroup;
    paths: Traffic['paths'];
    sites: SiteRule[];
    onrule: (draft: SiteRuleDraft) => void;
    /** Nothing was ever recorded, whatever the filters say. */
    fresh: boolean;
    hasMore: boolean;
    loadingMore: boolean;
    moreError: string;
    onmore: () => void;
  }
  let {
    rows,
    total,
    group,
    paths,
    sites,
    onrule,
    fresh,
    hasMore,
    loadingMore,
    moreError,
    onmore,
  }: Props = $props();

  const names = (row: TrafficRow) => row.users.map((user) => user.display_name).join(', ');
  const pathNames = (row: TrafficRow) => row.paths.map((path) => pathLabel(paths, path)).join(', ');
  const namedBy = (row: TrafficRow) => row.named_by.map((who) => NAMED_BY[who]).join(', ') || null;
  const nameOf = (row: TrafficRow) =>
    group === 'task' ? `Task ${row.task_id}` : destinationOf(row);
  /** The kinds of outside content read before, in the rows shown. */
  const kindsOf = (row: TrafficRow) => readBefore(row.entries.flatMap((entry) => entry.read_first));
  /** The one site a row is about, if it is about one. */
  const siteIn = (row: TrafficRow) => (row.note ? null : siteOf(row.destination, row.paths));
  const failedChecks = (row: TrafficRow) => URL_CHECKS.filter((check) => row.checks[check.key]);
  /** Whether the detail has anything to say that no column does. */
  const hasFacts = (row: TrafficRow) =>
    !!(row.refusals || row.other_keys || kindsOf(row) || failedChecks(row).length);

  /** Whether a rule's own badge says enough of a row where nothing got through. */
  const explains = ({ rule, users }: Standing, row: TrafficRow) =>
    !users.length || (rule === 'block' && row.blocked === row.refusals);

  const FLAGGED = 'Web addresses that failed at least one URL check';

  /** The columns of both tables, so that a row in a detail stands under the one it belongs to. */
  const COLUMNS = {
    users: { label: 'User', width: '7.5rem', class: 'traffic-mid' },
    paths: { label: 'Path', width: '9rem', class: 'traffic-wide' },
    named: { label: 'Named by', width: '7.5rem', class: 'traffic-named' },
    count: { label: 'Contacts', width: '6rem', numeric: true },
    flagged: { label: 'Flagged', width: '5.5rem', numeric: true, headerTitle: FLAGGED },
    sent: { label: 'Sent', width: '5rem', numeric: true },
    received: { label: 'Received', width: '6.25rem', numeric: true, class: 'traffic-received' },
    last: { label: 'Last', width: '6.5rem', align: 'end' as const },
  };
  type Key = keyof typeof COLUMNS;
  const KEYS = Object.keys(COLUMNS) as Key[];

  const ROW_VALUES: Record<Key, (row: TrafficRow) => string | number | null> = {
    users: names,
    paths: pathNames,
    named: namedBy,
    count: (row) => row.count,
    flagged,
    sent: (row) => row.bytes_sent,
    received: (row) => row.bytes_received,
    last: (row) => row.last_seen,
  };
  const ENTRY_VALUES: Record<Key, (entry: TrafficEntry) => string | number | null> = {
    users: (entry) => entry.user.display_name,
    paths: (entry) => pathLabel(paths, entry.path),
    named: (entry) => (entry.note ? null : NAMED_BY[entry.named_by ?? 'unknown']),
    count: (entry) => entry.count,
    flagged,
    sent: (entry) => entry.bytes_sent,
    received: (entry) => entry.bytes_received,
    last: (entry) => entry.last_seen,
  };

  const columns = $derived<DataTableColumn<TrafficRow>[]>([
    {
      key: 'name',
      label: group === 'task' ? 'Task' : 'Destination',
      value: (row) => (group === 'task' ? (row.task_id ?? null) : destinationOf(row)),
      grow: true,
      primary: true,
    },
    ...KEYS.map((key) => ({
      ...COLUMNS[key],
      key,
      value: ROW_VALUES[key],
      cardHidden: true,
    })),
    ...(group === 'destination'
      ? [
          {
            key: 'actions',
            label: '',
            value: () => null,
            width: 'var(--table-actions-width)',
            class: 'col-actions',
          },
        ]
      : []),
  ]);
  const entryColumns = $derived<DataTableColumn<TrafficEntry>[]>([
    {
      key: 'name',
      label: group === 'task' ? 'Destination' : 'Task',
      value: () => null,
      grow: true,
      primary: true,
    },
    ...KEYS.map((key) => ({
      ...COLUMNS[key],
      // The outer table's last cell holds the card's padding, and the detail holds it here.
      ...(key === 'last' &&
        group === 'task' && { width: `calc(${COLUMNS.last.width} - var(--card-pad))` }),
      key,
      value: ENTRY_VALUES[key],
      cardHidden: true,
    })),
    // Under the menus, which are 2rem wide without that padding.
    ...(group === 'destination'
      ? [{ key: 'actions', label: '', value: () => null, width: '2rem', cardHidden: true }]
      : []),
  ]);
</script>

{#snippet summary(row: TrafficRow | TrafficEntry)}
  {[
    row.count || !row.refusals
      ? counted(row.count, 'contact')
      : `${formatNumber(row.refusals)} blocked`,
    row.bytes_sent !== null && size(row.bytes_sent),
    row.would_stop && `${formatNumber(row.would_stop)} flagged`,
  ]
    .filter(Boolean)
    .join(' · ')} · <Timestamp value={row.last_seen} format="relative" />
{/snippet}

{#snippet badges(row: TrafficRow)}
  {#if row.new}<Badge size="sm" variant="info" title="No contact before this period">New</Badge
    >{/if}
  {#each row.notes as note (note)}<Badge size="sm" variant="warn" title={NOTES[note].title}
      >{NOTES[note].label}</Badge
    >{/each}
  {#if row.other_keys}<Badge size="sm" variant="danger" title="Used a key that is not the user's"
      >Other key</Badge
    >{/if}
  {@const rules = rulesOn(siteIn(row), sites)}
  {#if !row.count && row.refusals && !rules.some((standing) => explains(standing, row))}
    <span class="mark">
      <Badge size="sm" variant="neutral">Blocked</Badge>
      <span class="caption num blocked">{formatNumber(row.refusals)}</span>
    </span>
  {/if}
  {#each rules as { rule, users, title } (rule)}
    <span class="mark">
      <Badge size="sm" variant={RULE[rule].variant} {title}
        >{rule === 'block' ? 'Blocked by admin' : RULE[rule].done}</Badge
      >
      {#if users.length}
        <span class="caption">for {list(users.map((user) => user.display_name))}</span>
      {/if}
    </span>
  {/each}
{/snippet}

<!-- A figure or a word of either table. Nothing counted, and nothing known, step back. -->
{#snippet plain(key: string, value: string | number | null | undefined)}
  {#if key === 'sent' || key === 'received'}
    <span class:muted={!value}>{size(value as number | null)}</span>
  {:else if key === 'last'}
    <Timestamp value={value as string} format="relative" />
  {:else if typeof value === 'number'}
    <span class:muted={!value} class:flagged={key === 'flagged' && value > 0}
      >{formatNumber(value)}</span
    >
  {:else}
    <span class:muted={!value}>{value ?? '—'}</span>
  {/if}
{/snippet}

{#snippet cell(row: TrafficRow, col: DataTableColumn<TrafficRow>)}
  {#if col.key === 'name'}
    <span class="name">
      {#if group === 'task'}
        <a
          class="title-card num"
          href={taskPage(row.task_id!, 'network')}
          aria-label="Task {row.task_id}">#{row.task_id}</a
        >
        <span class="muted">{startedBy(row)}</span>
      {:else}
        <span class="title-card" class:muted={row.note}>{destinationOf(row)}</span>
      {/if}
      {@render badges(row)}
    </span>
    <div class="caption card-only">{names(row)} · {@render summary(row)}</div>
  {:else if col.key === 'actions'}
    {@const items = ruleItems(siteIn(row), sites, onrule)}
    {#if items.length}<KebabMenu {items} ariaLabel="Actions for {nameOf(row)}" />{/if}
  {:else if (col.key === 'paths' && row.paths.length > 1) || (col.key === 'named' && row.named_by.length > 1)}
    <!-- Each has a row of its own in the detail. -->
    <span class="muted" title={String(col.value(row))}>Several</span>
  {:else}
    {@render plain(col.key, col.value(row))}
  {/if}
{/snippet}

<!-- Where a column is dropped for want of room, the name says it. -->
{#snippet entryCell(entry: TrafficEntry, col: DataTableColumn<TrafficEntry>)}
  {#if col.key === 'name'}
    {#if group === 'task'}
      <span class={entry.note ? 'muted' : 'destination'}>{destinationOf(entry)}</span>
    {:else}
      <a class="num" href={taskPage(entry.task_id, 'network')} aria-label="Task {entry.task_id}"
        >#{entry.task_id}</a
      >
      <span class="muted"
        >{startedBy(entry)}<span class="no-mid">, {entry.user.display_name}</span></span
      >
    {/if}
    <span class="muted no-wide">· {pathLabel(paths, entry.path)}</span>
    <div class="caption card-only">{@render summary(entry)}</div>
  {:else if col.key === 'actions' || (col.key === 'users' && group === 'task')}
    <!-- The menu and the task's user are in the row above. -->
  {:else}
    {@render plain(col.key, col.value(entry))}
  {/if}
{/snippet}

{#snippet pair(label: string, value: string, className = '')}
  <div class={className}>
    <dt>{label}</dt>
    <dd>{value}</dd>
  </div>
{/snippet}

{#snippet counts(label: string, parts: { label: string; count: number }[])}
  <div>
    <dt>{label}</dt>
    <dd class="counts">
      {#each parts as part (part.label)}
        <span>{part.label} <span class="num muted">{formatNumber(part.count)}</span></span>
      {/each}
    </dd>
  </div>
{/snippet}

{#snippet detail(row: TrafficRow)}
  <div class="vstack detail">
    <div>
      <DataTable
        columns={entryColumns}
        rows={row.entries}
        cell={entryCell}
        rowKey={(entry) => entry.id}
        label={group === 'task'
          ? `Destinations of task ${row.task_id}`
          : `Tasks for ${nameOf(row)}`}
        hideHeader
        dense
        flush
        cards
      />
      {#if row.entries_total > row.entries.length}
        <p class="caption more">
          The newest {row.entries.length} of {formatNumber(row.entries_total)}.
        </p>
      {/if}
    </div>
    <dl class="kv-stacked facts" class:no-received={!hasFacts(row)}>
      {#if row.refusals}{@render counts('Blocked', whyBlocked(row))}{/if}
      {#if failedChecks(row).length}
        {@render counts(
          'Checks failed',
          failedChecks(row).map(({ key, label }) => ({ label, count: row.checks[key] })),
        )}
      {/if}
      {#if kindsOf(row)}{@render pair('Had read', kindsOf(row))}{/if}
      {#if row.other_keys}
        {@render pair('With another key', formatNumber(row.other_keys))}
      {/if}
      {#if namedBy(row)}{@render pair('Named by', namedBy(row)!, 'no-named')}{/if}
      {@render pair('Received', size(row.bytes_received), 'no-received')}
    </dl>
  </div>
{/snippet}

<div class="rows">
  <Card title={group === 'task' ? 'Tasks' : 'Destinations'}>
    {#snippet status()}
      {#if hasMore}
        <span class="caption num">{formatNumber(rows.length)} of {formatNumber(total)}</span>
      {:else if rows.length}
        <span class="caption num">{formatNumber(rows.length)}</span>
      {/if}
    {/snippet}
    {#if rows.length}
      <DataTable
        {columns}
        {rows}
        {cell}
        {detail}
        rowKey={(row) => row.id}
        rowLabel={nameOf}
        label={group === 'task' ? 'Tasks that sent something' : 'Destinations'}
        maxHeight="min(40rem, 70dvh)"
        toggleOnRow
        bleed
        cards
        onCard
      />
      {#if hasMore}
        <div class="next">
          <LoadMore onload={onmore} {hasMore} loading={loadingMore} error={moreError || null} />
        </div>
      {/if}
    {:else if fresh}
      <EmptyState size="sm">Nothing is recorded yet.</EmptyState>
    {:else}
      <EmptyState size="sm">Nothing matches these filters.</EmptyState>
    {/if}
  </Card>
</div>

<style>
  /* Both tables drop a column by the width of this box. */
  .rows {
    container: traffic / inline-size;
  }
  /* The pane cuts a row anywhere, so a rule on its edge says where it ends. */
  .next {
    margin: calc(-1 * var(--space-3)) calc(-1 * var(--card-pad)) calc(-1 * var(--card-pad));
    border-top: 1px solid var(--border-subtle);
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
  /* A badge and what stands beside it wrap as one. */
  .mark {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
  }
  /* The line under the name has it there. */
  @container (max-width: 40rem) {
    .blocked {
      display: none;
    }
  }
  .flagged {
    color: var(--status-warn-fg);
    font-weight: var(--weight-medium);
  }
  .detail {
    padding-bottom: var(--space-1);
  }
  /* Under the record they add up to, whose own figures lead. */
  .detail :global(.table) {
    color: var(--text-muted);
  }
  .destination {
    color: var(--text-primary);
  }
  .more {
    margin: var(--space-1) 0 0;
  }
  /* Packed from the start: stretched, they read as columns of the table above. */
  .facts {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2) var(--space-8);
  }
  .counts {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-1) var(--space-4);
  }
  .no-wide,
  .no-received,
  .no-named,
  .no-mid {
    display: none;
  }
  /* The detail has what a dropped column said, and the destination needs the room. */
  @container traffic (max-width: 76rem) {
    .rows :global(.traffic-wide) {
      display: none;
    }
    .no-wide {
      display: revert;
    }
  }
  @container traffic (max-width: 66rem) {
    .rows :global(.traffic-received) {
      display: none;
    }
    .no-received {
      display: revert;
    }
    .facts.no-received {
      display: flex;
    }
  }
  @container traffic (max-width: 56rem) {
    .rows :global(.traffic-named) {
      display: none;
    }
    .no-named {
      display: revert;
    }
  }
  @container traffic (max-width: 50rem) {
    .rows :global(.traffic-mid) {
      display: none;
    }
    .no-mid {
      display: revert;
    }
  }
</style>
