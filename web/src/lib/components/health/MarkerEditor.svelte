<script lang="ts">
  import { Plus, X } from '@lucide/svelte';
  import {
    Button,
    IconButton,
    Input,
    Select,
    type DataTableColumn,
    type SelectOption,
  } from '@minot/ui';
  import type { Biomarker } from '$lib/api';
  import EditTable from './EditTable.svelte';
  import { markerText } from '$lib/health/labs';

  interface Props {
    rows: Biomarker[];
    panelId: number;
    /** The report's own flag, for a panel being read off it. */
    flags?: boolean;
  }

  let { rows = $bindable(), panelId, flags = false }: Props = $props();

  const flagOptions: SelectOption[] = [
    { value: '', label: '—' },
    { value: 'H', label: 'H' },
    { value: 'L', label: 'L' },
    { value: 'C', label: 'C' },
  ];

  const columns: DataTableColumn<Biomarker>[] = $derived([
    {
      key: 'name',
      label: 'Marker',
      value: (b) => b.name,
      primary: true,
      grow: true,
      cardLabel: true,
    },
    {
      key: 'value',
      label: 'Value',
      value: (b) => b.value,
      width: '15%',
      cardLabel: true,
      class: 'half',
    },
    {
      key: 'unit',
      label: 'Unit',
      value: (b) => b.unit,
      width: '15%',
      cardLabel: true,
      class: 'half',
    },
    {
      key: 'range',
      label: 'Lab range',
      value: (b) => b.ref_range_low,
      width: '25%',
      cardLabel: true,
      class: flags ? 'half' : undefined,
    },
    ...(flags
      ? [
          {
            key: 'flag',
            label: 'Flag',
            value: (b: Biomarker) => b.flag,
            width: '5rem',
            cardLabel: true,
            class: 'half',
          },
        ]
      : []),
    {
      key: 'remove',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ]);

  const rowName = (b: Biomarker) => b.display_name || markerText(b.name) || 'new marker';

  function add() {
    rows = [
      ...rows,
      {
        id: -Date.now(),
        panel_id: panelId,
        name: '',
        display_name: null,
        value: 0,
        unit: '',
        ref_range_low: null,
        ref_range_high: null,
        flag: null,
      },
    ];
  }

  function remove(row: Biomarker) {
    rows = rows.filter((b) => b.id !== row.id);
  }
</script>

{#snippet cell(b: Biomarker, col: DataTableColumn<Biomarker>)}
  {#if col.key === 'name'}
    <Input aria-label="Marker name" bind:value={b.name} placeholder="Hemoglobin" />
  {:else if col.key === 'value'}
    <Input type="number" step="any" aria-label="Value of {rowName(b)}" bind:value={b.value} />
  {:else if col.key === 'unit'}
    <Input aria-label="Unit of {rowName(b)}" bind:value={b.unit} placeholder="g/dL" />
  {:else if col.key === 'range'}
    <div class="hstack range">
      <Input
        type="number"
        step="any"
        aria-label="Low end of the range for {rowName(b)}"
        bind:value={b.ref_range_low}
        placeholder="Low"
      />
      <Input
        type="number"
        step="any"
        aria-label="High end of the range for {rowName(b)}"
        bind:value={b.ref_range_high}
        placeholder="High"
      />
    </div>
  {:else if col.key === 'flag'}
    <Select
      value={b.flag ?? ''}
      options={flagOptions}
      onValueChange={(v) => (b.flag = v || null)}
      ariaLabel="Flag of {rowName(b)}"
      fullWidth
    />
  {:else}
    <IconButton
      touchTarget
      size="sm"
      danger
      label="Remove {rowName(b)}"
      onclick={() => remove(b)}
      icon={X}
    />
  {/if}
{/snippet}

<!-- The rows of a lab panel being typed or corrected. -->
<EditTable {rows} {columns} {cell} label="Markers" empty="No markers yet." rowKey={(b) => b.id} />
<div><Button icon={Plus} onclick={add}>Add marker</Button></div>

<style>
  .range {
    gap: var(--space-1);
  }
  @container (max-width: 40rem) {
    .range {
      gap: var(--space-3);
    }
  }
</style>
