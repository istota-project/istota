<script lang="ts">
  import { Paperclip } from '@lucide/svelte';
  import { base } from '$app/paths';
  import type { Immunization } from '$lib/api';
  import {
    DataTable,
    Icon,
    KebabMenu,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';

  interface Props {
    doses: Immunization[];
    label: string;
    /** Off on a vaccine's own page, where every row would name it. */
    showVaccine?: boolean;
    onEdit: (dose: Immunization) => void;
    onDelete: (dose: Immunization) => void;
  }

  let { doses, label, showVaccine = false, onEdit, onDelete }: Props = $props();

  const hrefFor = (i: Immunization) => `${base}/health/immunizations/detail?id=${i.id}`;

  const dateColumn = $derived<DataTableColumn<Immunization>>({
    key: 'date',
    label: 'Date',
    value: (i) => i.date_given,
    width: '8rem',
    primary: !showVaccine,
    cardHidden: showVaccine,
  });
  const nameColumn: DataTableColumn<Immunization> = {
    key: 'name',
    label: 'Vaccine',
    value: (i) => i.name,
    grow: true,
    primary: true,
  };
  const columns = $derived<DataTableColumn<Immunization>[]>([
    ...(showVaccine ? [nameColumn, dateColumn] : [dateColumn]),
    {
      key: 'product',
      label: 'Product',
      value: (i) => i.product_name,
      cardHidden: true,
      ...(showVaccine ? { width: '14rem' } : { grow: true }),
    },
    { key: 'dose', label: 'Dose', value: (i) => i.dose_label, width: '7rem', cardHidden: true },
    {
      key: 'facility',
      label: 'Facility',
      value: (i) => i.facility,
      width: '14rem',
      cardHidden: true,
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ]);

  const rowActions = (i: Immunization): KebabItem[] => [
    { label: 'Edit', onSelect: () => onEdit(i) },
    { label: 'Delete', danger: true, onSelect: () => onDelete(i) },
  ];

  const details = (i: Immunization) =>
    [i.product_name, i.dose_label, i.facility].filter((v) => v?.trim()).join(' · ');
</script>

{#snippet documents(i: Immunization)}
  {#if i.document_count}
    {@const title = `${i.document_count} document${i.document_count === 1 ? '' : 's'}`}
    <span class="caption hstack" {title}
      ><Icon icon={Paperclip} size="xs" />{i.document_count}<span class="visually-hidden"
        >{i.document_count === 1 ? ' document' : ' documents'}</span
      ></span
    >
  {/if}
{/snippet}

{#snippet cell(i: Immunization, col: DataTableColumn<Immunization>)}
  {#if col.key === 'name'}
    <div class="hstack wrap">
      <a class="link-quiet title-card" href={hrefFor(i)}>{i.name}</a>
      {@render documents(i)}
    </div>
    {#if i.notes}<p class="caption card-hidden">{i.notes}</p>{/if}
    <p class="caption card-only">
      <Timestamp value={i.date_given} />{details(i) ? ` · ${details(i)}` : ''}
    </p>
  {:else if col.key === 'date' && !showVaccine}
    <div class="hstack wrap">
      <a class="link-quiet title-card" href={hrefFor(i)}><Timestamp value={i.date_given} /></a>
      {@render documents(i)}
    </div>
    {#if details(i)}<p class="caption card-only">{details(i)}</p>{/if}
    {#if i.notes}<p class="caption card-only">{i.notes}</p>{/if}
  {:else if col.key === 'date'}
    <Timestamp value={i.date_given} />
  {:else if col.key === 'product'}
    {i.product_name ?? ''}
    {#if !showVaccine && i.notes}<p class="caption">{i.notes}</p>{/if}
  {:else if col.key === 'actions'}
    <KebabMenu ariaLabel="Immunization actions" items={rowActions(i)} />
  {:else}
    {col.value(i) ?? ''}
  {/if}
{/snippet}

<DataTable rows={doses} {columns} {label} {cell} rowKey={(i) => i.id} cards onCard bleed />
