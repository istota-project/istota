<script lang="ts">
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
  import type { CoverageEntry } from '$lib/api';
  import { Badge, DataTable, Timestamp, type DataTableColumn } from '@minot/ui';
  import { dueText } from '$lib/health/immunizations';
  import { immunizationStatusLabel, immunizationStatusVariant } from '$lib/health/status';

  interface Props {
    rows: CoverageEntry[];
    label: string;
  }

  let { rows, label }: Props = $props();

  // Recorded under a name the schedule does not have, so it has no page.
  const hasPage = (c: CoverageEntry) => c.status !== 'recorded';
  const hrefFor = (c: CoverageEntry) =>
    `${base}/health/immunizations/vaccine?name=${encodeURIComponent(c.name)}`;
  const dosesText = (c: CoverageEntry) =>
    c.dose_count ? `${c.dose_count} dose${c.dose_count === 1 ? '' : 's'}` : '';

  const columns: DataTableColumn<CoverageEntry>[] = [
    { key: 'name', label: 'Vaccine', value: (c) => c.display_name, primary: true, grow: true },
    { key: 'status', label: 'Status', value: (c) => c.status, width: '11rem', cardHidden: true },
    {
      key: 'last',
      label: 'Last dose',
      value: (c) => c.last_given,
      width: '10rem',
      cardHidden: true,
    },
    { key: 'next', label: 'Next due', value: (c) => c.next_due, width: '10rem', cardHidden: true },
  ];
</script>

{#snippet badge(c: CoverageEntry)}
  <Badge size="sm" variant={immunizationStatusVariant(c.status)}
    >{immunizationStatusLabel(c.status)}</Badge
  >
{/snippet}

{#snippet cell(c: CoverageEntry, col: DataTableColumn<CoverageEntry>)}
  {#if col.key === 'name'}
    <div class="hstack name">
      {#if hasPage(c)}
        <a class="link-quiet title-card" href={hrefFor(c)}>{c.display_name}</a>
      {:else}
        <span class="title-card">{c.display_name}</span>
      {/if}
      <span class="card-only">{@render badge(c)}</span>
    </div>
    {#if c.last_given || c.next_due}
      <p class="caption card-only">
        {#if c.last_given}Last <Timestamp value={c.last_given} />{/if}
        {#if c.next_due}{c.last_given ? ' · ' : ''}Next due <Timestamp value={c.next_due} />{/if}
      </p>
    {/if}
  {:else if col.key === 'status'}
    {@render badge(c)}
  {:else if col.key === 'last'}
    <Timestamp value={c.last_given} empty="" />
    <div class="caption">{dosesText(c)}</div>
  {:else if c.next_due}
    <Timestamp value={c.next_due} />
    <div class="caption">{dueText(c.days_until_due)}</div>
  {/if}
{/snippet}

<DataTable
  {rows}
  {columns}
  {label}
  {cell}
  rowKey={(c) => c.name}
  cards
  onCard
  bleed
  onrowclick={(c) => hasPage(c) && goto(hrefFor(c))}
/>

<style>
  /* The status stands at the row's end on a phone, where the columns are gone. */
  .name {
    justify-content: space-between;
    align-items: baseline;
  }
  .name a,
  .name span:first-child {
    min-width: 0;
    overflow-wrap: anywhere;
  }
</style>
