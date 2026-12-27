<script lang="ts">
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import {
    deleteMedication,
    discontinueMedication,
    getMedication,
    type Encounter,
    type HealthDocument,
    type Medication,
  } from '$lib/api';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    Field,
    FormModal,
    Input,
    LoadState,
    PageHeader,
  } from '@minot/ui';
  import { formatDate, localDateISO } from '@minot/ui/dateFormat';
  import DocumentList from '$lib/components/health/DocumentList.svelte';
  import EncounterSummary from '$lib/components/health/EncounterSummary.svelte';
  import MedicationFormModal from '$lib/components/health/MedicationFormModal.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import RecordFacts from '$lib/components/health/RecordFacts.svelte';
  import {
    categoryLabel,
    doseText,
    frequencyText,
    routeText,
    takenFor,
  } from '$lib/health/medications';

  let id = $derived(Number(page.url.searchParams.get('id')) || 0);
  let loading = $state(true);
  let error = $state('');
  let medication = $state<Medication | null>(null);
  let encounter: Encounter | null = $state(null);
  let documents: HealthDocument[] = $state([]);

  let formOpen = $state(false);
  let stopOpen = $state(false);
  let stopDate = $state(localDateISO());
  let confirmDelete = $state(false);

  async function load() {
    error = '';
    try {
      const out = await getMedication(id);
      medication = out.medication;
      encounter = out.encounter;
      documents = out.documents ?? [];
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load medication';
    } finally {
      loading = false;
    }
  }

  function dateWithLength(date: string | null, length: string): string {
    if (!date) return '';
    return length ? `${formatDate(date)} (${length})` : formatDate(date);
  }

  const facts = $derived.by(() => {
    if (!medication) return [];
    const m = medication;
    const length = takenFor(m);
    return [
      { label: 'Taken for', value: m.reason },
      { label: 'Generic name', value: m.generic_name },
      { label: 'Dose', value: doseText(m) },
      { label: 'Frequency', value: frequencyText(m) },
      { label: 'Route', value: routeText(m) },
      { label: 'Type', value: categoryLabel(m.category) },
      { label: 'Prescriber', value: m.prescriber },
      { label: 'Pharmacy', value: m.pharmacy },
      {
        label: 'Started',
        value: dateWithLength(m.start_date, m.active && length ? `${length} so far` : ''),
      },
      {
        label: m.active ? 'Planned end' : 'Stopped',
        value: dateWithLength(m.end_date, m.active || !length ? '' : `after ${length}`),
      },
    ];
  });

  function askStop() {
    stopDate = localDateISO();
    stopOpen = true;
  }

  async function stop() {
    if (!medication) return;
    await discontinueMedication(medication.id, stopDate);
    await load();
  }

  async function remove() {
    if (!medication) return;
    await deleteMedication(medication.id);
    await goto(`${base}/health/medications`);
  }

  $effect(() => {
    if (id) load();
    else loading = false;
  });
</script>

{#snippet status()}
  <Badge size="sm" variant={medication?.active ? 'success' : 'neutral'}
    >{medication?.active ? 'Taking' : 'Stopped'}</Badge
  >
{/snippet}

{#snippet headerActions()}
  <Button onclick={() => (formOpen = true)}>Edit</Button>
  {#if medication?.active}<Button onclick={askStop}>Stop</Button>{/if}
  <Button variant="danger" onclick={() => (confirmDelete = true)}>Delete</Button>
{/snippet}

<LoadState {loading} {error} empty={!medication} onRetry={load}>
  {#snippet header()}
    <PageHeader
      title={medication?.name ?? 'Medication'}
      back={{ href: `${base}/health/medications`, label: 'Medications' }}
      badge={medication ? status : undefined}
      actions={medication ? headerActions : undefined}
    />
  {/snippet}
  {#snippet emptyState()}
    <EmptyState>Medication not found.</EmptyState>
  {/snippet}
  {#if medication}
    <RecordColumns>
      <RecordFacts
        {facts}
        notes={medication.notes}
        source={medication.source === 'agent' ? 'Added in chat' : 'Added on the web'}
      />
      {#snippet aside()}
        {#if encounter}
          <Card title="Prescribed at"><EncounterSummary {encounter} /></Card>
        {/if}
        <Card title="Documents">
          <DocumentList entityType="medication" entityId={medication!.id} {documents} />
        </Card>
      {/snippet}
    </RecordColumns>
  {/if}
</LoadState>

<MedicationFormModal bind:open={formOpen} {medication} onSaved={load} />

<FormModal
  bind:open={stopOpen}
  title="Stop {medication?.name ?? 'medication'}"
  canSubmit={!!stopDate}
  submitLabel="Stop"
  onSubmit={stop}
  onCancel={() => (stopOpen = false)}
>
  <Field label="Last day taken">
    <Input type="date" bind:value={stopDate} required />
  </Field>
</FormModal>

<ConfirmDialog
  bind:open={confirmDelete}
  title="Delete medication"
  message="Are you sure you want to delete this medication? This cannot be undone. To record that you stopped taking it, use Stop instead."
  confirmLabel="Delete"
  busyLabel="Deleting…"
  confirmVariant="danger"
  onConfirm={remove}
/>
