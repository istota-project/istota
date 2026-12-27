<script lang="ts" generics="T">
  import type { Snippet } from 'svelte';
  import { DataTable, type DataTableColumn } from '@minot/ui';

  interface Props {
    rows: T[];
    columns: DataTableColumn<T>[];
    rowKey: (row: T) => string | number;
    cell: Snippet<[T, DataTableColumn<T>]>;
    label: string;
    empty?: string;
    rowTone?: (row: T) => 'danger' | 'warn' | null;
    rowToneLabel?: (row: T) => string | null;
  }

  let { rows, columns, rowKey, cell, label, empty, rowTone, rowToneLabel }: Props = $props();
</script>

<!-- Rows of inputs in a card, and a stack of fields on a phone: the primary
     column with Remove (`col-actions`) beside it, then the rest, a `half`
     column sharing its line with the next. -->
<DataTable
  {rows}
  {columns}
  {rowKey}
  {cell}
  {label}
  {empty}
  {rowTone}
  {rowToneLabel}
  class="edit-table control-row"
  cards
  onCard
  bleed
/>

<style>
  @container (max-width: 40rem) {
    :global(.edit-table .table td.cell-primary) {
      flex-basis: 70%;
    }
    :global(.edit-table .table td.half) {
      flex: 1 1 40%;
    }
    :global(.edit-table .table td.col-actions) {
      align-self: flex-end;
    }
  }
</style>
