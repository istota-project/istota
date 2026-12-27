<script lang="ts">
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import {
    deleteImmunization,
    getImmunization,
    type Encounter,
    type HealthDocument,
    type Immunization,
  } from '$lib/api';
  import { Button, Card, ConfirmDialog, EmptyState, LoadState, PageHeader } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';
  import DocumentList from '$lib/components/health/DocumentList.svelte';
  import DoseFormModal from '$lib/components/health/DoseFormModal.svelte';
  import EncounterSummary from '$lib/components/health/EncounterSummary.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import RecordFacts from '$lib/components/health/RecordFacts.svelte';
  import { DOSE_ROUTE_OPTIONS } from '$lib/health/immunizations';

  let id = $derived(Number(page.url.searchParams.get('id')) || 0);
  let loading = $state(true);
  let error = $state('');
  let immunization = $state<Immunization | null>(null);
  let encounter: Encounter | null = $state(null);
  let documents: HealthDocument[] = $state([]);

  let formOpen = $state(false);
  let confirmDelete = $state(false);

  async function load() {
    error = '';
    try {
      const out = await getImmunization(id);
      immunization = out.immunization;
      encounter = out.encounter;
      documents = out.documents ?? [];
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load';
    } finally {
      loading = false;
    }
  }

  const facts = $derived.by(() => {
    if (!immunization) return [];
    const i = immunization;
    return [
      { label: 'Date given', value: formatDate(i.date_given) },
      { label: 'Product', value: i.product_name },
      { label: 'Manufacturer', value: i.manufacturer },
      { label: 'Dose', value: i.dose_label },
      { label: 'Lot number', value: i.lot_number },
      {
        label: 'Route',
        value: DOSE_ROUTE_OPTIONS.find((o) => o.value === i.route)?.label ?? i.route,
      },
      { label: 'Site', value: i.site },
      { label: 'Administered by', value: i.administered_by },
      { label: 'Facility', value: i.facility },
      { label: 'CVX code', value: i.cvx_code },
    ];
  });

  async function remove() {
    if (!immunization) return;
    await deleteImmunization(immunization.id);
    await goto(`${base}/health/immunizations`);
  }

  $effect(() => {
    if (id) load();
    else loading = false;
  });
</script>

{#snippet headerActions()}
  {#if immunization}
    <Button onclick={() => (formOpen = true)}>Edit</Button>
    <Button href="{base}/health/immunizations/vaccine?name={encodeURIComponent(immunization.name)}"
      >All doses</Button
    >
    <Button variant="danger" onclick={() => (confirmDelete = true)}>Delete</Button>
  {/if}
{/snippet}

<LoadState {loading} {error} empty={!immunization} onRetry={load}>
  {#snippet header()}
    <PageHeader
      title={immunization?.name ?? 'Immunization'}
      back={{ href: `${base}/health/immunizations`, label: 'Immunizations' }}
      actions={immunization ? headerActions : undefined}
    />
  {/snippet}
  {#snippet emptyState()}
    <EmptyState>Immunization not found.</EmptyState>
  {/snippet}
  {#if immunization}
    <RecordColumns>
      <RecordFacts
        {facts}
        notes={immunization.notes}
        source={immunization.created_at ? `Added ${formatDate(immunization.created_at)}` : ''}
      />
      {#snippet aside()}
        {#if encounter}
          <Card title="Given at"><EncounterSummary {encounter} /></Card>
        {/if}
        <Card title="Proof of immunization">
          <DocumentList entityType="immunization" entityId={immunization!.id} {documents} />
        </Card>
      {/snippet}
    </RecordColumns>
  {/if}
</LoadState>

<DoseFormModal bind:open={formOpen} dose={immunization} onSaved={load} />

<ConfirmDialog
  bind:open={confirmDelete}
  title="Delete immunization"
  message="Are you sure you want to delete this immunization? This cannot be undone."
  confirmLabel="Delete"
  busyLabel="Deleting…"
  onConfirm={remove}
/>
