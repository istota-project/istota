<script lang="ts">
  import { onMount } from 'svelte';
  import { Paperclip, Plus } from '@lucide/svelte';
  import { base } from '$app/paths';
  import {
    deleteMedication,
    discontinueMedication,
    listMedications,
    type Medication,
  } from '$lib/api';
  import {
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    Disclosure,
    EmptyState,
    Field,
    FormModal,
    Icon,
    Input,
    KebabMenu,
    LoadState,
    PageHeader,
    Timestamp,
    type DataTableColumn,
    type KebabItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { formatDate, localDateISO } from '@minot/ui/dateFormat';
  import MedicationFormModal from '$lib/components/health/MedicationFormModal.svelte';
  import {
    categoryLabel,
    doseText,
    frequencyText,
    genericName,
    regimenText,
    takenFor,
  } from '$lib/health/medications';

  let loading = $state(true);
  let error = $state('');
  let medications: Medication[] = $state([]);

  const active = $derived(medications.filter((m) => m.active));
  const prescriptions = $derived(active.filter((m) => m.category === 'prescription'));
  const otherActive = $derived(active.filter((m) => m.category !== 'prescription'));
  // Newest stop first; a stop with no known date goes last.
  const stopped = $derived(
    medications
      .filter((m) => !m.active)
      .slice()
      .sort((a, b) => {
        if (a.end_date && b.end_date) return b.end_date.localeCompare(a.end_date) || b.id - a.id;
        if (a.end_date) return -1;
        if (b.end_date) return 1;
        return b.id - a.id;
      }),
  );

  // The three tables share their widths, so a column stands at one place down
  // the page whichever card it is in.
  function columnsFor(fourth: 'prescriber' | 'type', date: string): DataTableColumn<Medication>[] {
    return [
      { key: 'name', label: 'Medication', value: (m) => m.name, primary: true, grow: true },
      { key: 'dose', label: 'Dose', value: doseText, width: '11rem', cardHidden: true },
      fourth === 'prescriber'
        ? {
            key: 'prescriber',
            label: 'Prescriber',
            value: (m) => m.prescriber,
            width: '11rem',
            cardHidden: true,
          }
        : {
            key: 'type',
            label: 'Type',
            value: (m) => categoryLabel(m.category),
            width: '11rem',
            cardHidden: true,
          },
      { key: 'date', label: date, value: (m) => m.start_date, width: '9rem', cardHidden: true },
      {
        key: 'actions',
        label: '',
        value: () => null,
        width: 'var(--table-actions-width)',
        class: 'col-actions',
      },
    ];
  }

  async function load() {
    error = '';
    try {
      const resp = await listMedications({ status: 'all', limit: 500 });
      medications = resp.medications;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load medications';
    } finally {
      loading = false;
    }
  }

  let formOpen = $state(false);
  // null while the form adds one.
  let editing: Medication | null = $state(null);

  function openForm(m: Medication | null) {
    editing = m;
    formOpen = true;
  }

  const stopping = createConfirm<Medication>();
  let stopDate = $state(localDateISO());

  function askStop(m: Medication) {
    stopDate = localDateISO();
    stopping.ask(m);
  }

  async function performStop() {
    if (!stopping.target) return;
    await discontinueMedication(stopping.target.id, stopDate);
    await load();
  }

  const deleting = createConfirm<Medication>();

  async function performDelete() {
    if (!deleting.target) return;
    await deleteMedication(deleting.target.id);
    await load();
  }

  const detailHref = (m: Medication) => `${base}/health/medications/detail?id=${m.id}`;

  function rowActions(m: Medication): KebabItem[] {
    const items: KebabItem[] = [{ label: 'Edit', onSelect: () => openForm(m) }];
    if (m.active) items.push({ label: 'Stop', onSelect: () => askStop(m) });
    items.push({ label: 'Delete', danger: true, onSelect: () => deleting.ask(m) });
    return items;
  }

  /** What the phone's row says before its dates. */
  function dateText(m: Medication): string {
    if (m.active) return m.start_date ? `Since ${formatDate(m.start_date)}` : '';
    return m.end_date ? `Stopped ${formatDate(m.end_date)}` : 'Stopped, date unknown';
  }

  function asideText(m: Medication): string {
    const type = m.category === 'prescription' ? '' : categoryLabel(m.category);
    return [type, m.reason, m.prescriber, dateText(m)].filter(Boolean).join(' · ');
  }

  const documentsTitle = (n: number) => `${n} document${n === 1 ? '' : 's'}`;

  onMount(load);
</script>

{#snippet cell(m: Medication, col: DataTableColumn<Medication>)}
  {#if col.key === 'name'}
    <div class="hstack wrap name">
      <a class="link-quiet title-card" href={detailHref(m)}>{m.name}</a>
      {#if genericName(m)}<span class="caption">{genericName(m)}</span>{/if}
      {#if m.document_count}
        <span class="caption hstack attached" title={documentsTitle(m.document_count)}
          ><Icon icon={Paperclip} size="xs" />{m.document_count}<span class="visually-hidden"
            >{m.document_count === 1 ? ' document' : ' documents'}</span
          ></span
        >
      {/if}
    </div>
    {#if m.reason}<p class="caption card-hidden">{m.reason}</p>{/if}
    <div class="card-only">
      {#if regimenText(m)}<p class="regimen">{regimenText(m)}</p>{/if}
      {#if asideText(m)}<p class="caption">{asideText(m)}</p>{/if}
    </div>
  {:else if col.key === 'dose'}
    {#if doseText(m)}<div>{doseText(m)}</div>{/if}
    <div class:caption={!!doseText(m)}>{frequencyText(m)}</div>
  {:else if col.key === 'date'}
    <Timestamp
      value={m.active ? m.start_date : m.end_date}
      empty={m.active ? '' : 'Date unknown'}
    />
    {#if takenFor(m)}
      <div class="caption">{m.active ? '' : 'after '}{takenFor(m)}</div>
    {/if}
  {:else if col.key === 'actions'}
    <KebabMenu ariaLabel="Actions for {m.name}" items={rowActions(m)} />
  {:else}
    {col.value(m) ?? ''}
  {/if}
{/snippet}

{#snippet table(rows: Medication[], label: string, columns: DataTableColumn<Medication>[])}
  <DataTable {columns} {rows} rowKey={(m) => m.id} {label} {cell} cards onCard bleed />
{/snippet}

<LoadState {loading} {error} hasData={medications.length > 0} onRetry={load}>
  {#snippet header()}
    <PageHeader title="Medications">
      {#snippet actions()}
        <Button icon={Plus} onclick={() => openForm(null)}>Add medication</Button>
      {/snippet}
    </PageHeader>
  {/snippet}

  <div class="vstack sections">
    {#if active.length === 0}
      <EmptyState actionLabel="Add medication" onaction={() => openForm(null)}
        >No current medications recorded.</EmptyState
      >
    {:else}
      <Card title="Prescriptions{prescriptions.length ? ` (${prescriptions.length})` : ''}">
        {#if prescriptions.length === 0}
          <EmptyState size="sm">No current prescriptions.</EmptyState>
        {:else}
          {@render table(prescriptions, 'Prescriptions', columnsFor('prescriber', 'Since'))}
        {/if}
      </Card>
      <Card title="OTC and supplements{otherActive.length ? ` (${otherActive.length})` : ''}">
        {#if otherActive.length === 0}
          <EmptyState size="sm">No current OTC medications or supplements.</EmptyState>
        {:else}
          {@render table(otherActive, 'OTC and supplements', columnsFor('type', 'Since'))}
        {/if}
      </Card>
    {/if}

    {#if stopped.length > 0}
      <Disclosure variant="card" summary="Stopped ({stopped.length})">
        {@render table(stopped, 'Stopped', columnsFor('type', 'Stopped'))}
      </Disclosure>
    {/if}
  </div>
</LoadState>

<MedicationFormModal bind:open={formOpen} medication={editing} onSaved={load} />

<FormModal
  bind:open={stopping.open}
  title="Stop medication"
  description={stopping.target ? `Record the day you stopped ${stopping.target.name}.` : undefined}
  submitLabel="Stop"
  busyLabel="Stopping…"
  canSubmit={!!stopDate}
  onSubmit={performStop}
  onCancel={stopping.cancel}
>
  <Field label="End date">
    <Input type="date" bind:value={stopDate} required />
  </Field>
</FormModal>

<ConfirmDialog
  bind:open={deleting.open}
  title="Delete medication"
  message={deleting.target
    ? `Are you sure you want to delete ${deleting.target.name}? This cannot be undone. To record that you stopped taking it, use Stop instead.`
    : ''}
  confirmLabel="Delete"
  busyLabel="Deleting…"
  confirmVariant="danger"
  onConfirm={performDelete}
/>

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
  .name {
    --hstack-gap: 0 var(--space-2);
    align-items: baseline;
  }
  .attached {
    --hstack-gap: var(--space-1);
  }
  .regimen {
    margin: var(--space-1) 0 0;
  }
</style>
