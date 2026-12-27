<script lang="ts">
  import { onMount } from 'svelte';
  import { Plus } from '@lucide/svelte';
  import { base } from '$app/paths';
  import {
    deleteImmunization,
    getImmunizationCoverage,
    listImmunizationRefs,
    listImmunizations,
    type CoverageEntry,
    type Immunization,
    type ImmunizationRef,
  } from '$lib/api';
  import {
    Button,
    Card,
    ConfirmDialog,
    Disclosure,
    EmptyState,
    Input,
    LoadState,
    PageHeader,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { formatDate } from '@minot/ui/dateFormat';
  import CoverageTable from '$lib/components/health/CoverageTable.svelte';
  import DoseFormModal from '$lib/components/health/DoseFormModal.svelte';
  import DoseTable from '$lib/components/health/DoseTable.svelte';
  import { groupCoverage } from '$lib/health/immunizations';

  let loading = $state(true);
  let error = $state('');
  let coverage: CoverageEntry[] = $state([]);
  let other: CoverageEntry[] = $state([]);
  let history: Immunization[] = $state([]);
  let refs: ImmunizationRef[] = $state([]);
  let nameFilter = $state('');

  const groups = $derived(groupCoverage(coverage, other));

  // Every dose is loaded, so the filter answers as it is typed.
  const shownHistory = $derived.by(() => {
    const wanted = nameFilter.trim().toLowerCase();
    if (!wanted) return history;
    return history.filter((i) =>
      [i.name, i.product_name, i.facility].some((v) => v?.toLowerCase().includes(wanted)),
    );
  });

  let formOpen = $state(false);
  // null while the form logs a new one.
  let editing: Immunization | null = $state(null);

  function openForm(dose: Immunization | null) {
    editing = dose;
    formOpen = true;
  }

  async function load() {
    error = '';
    try {
      const [cov, hist, refResp] = await Promise.all([
        getImmunizationCoverage(),
        listImmunizations({ limit: 500 }),
        listImmunizationRefs(),
      ]);
      coverage = cov.coverage;
      other = cov.other;
      history = hist.immunizations;
      refs = refResp.refs;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load immunizations';
    } finally {
      loading = false;
    }
  }

  const deleting = createConfirm<Immunization>();

  async function performDelete() {
    if (!deleting.target) return;
    await deleteImmunization(deleting.target.id);
    await load();
  }

  onMount(load);
</script>

<LoadState {loading} {error} hasData={refs.length > 0 || history.length > 0} onRetry={load}>
  {#snippet header()}
    <PageHeader title="Immunizations">
      {#snippet actions()}
        <Button icon={Plus} onclick={() => openForm(null)}>Log dose</Button>
        <Button href="{base}/health/immunizations/import">Import</Button>
      {/snippet}
    </PageHeader>
  {/snippet}

  <div class="vstack sections">
    <Card title="Coverage">
      {#if groups.onRecord.length === 0}
        <EmptyState size="sm">Log a dose to see when the next one is due.</EmptyState>
      {:else}
        <CoverageTable rows={groups.onRecord} label="Coverage" />
      {/if}
    </Card>

    {#if groups.missing.length > 0}
      <Disclosure variant="card" summary="Never recorded ({groups.missing.length})">
        <CoverageTable rows={groups.missing} label="Never recorded" />
      </Disclosure>
    {/if}

    {#if groups.riskBased.length > 0}
      <Disclosure variant="card" summary="Risk-based vaccines ({groups.riskBased.length})">
        <CoverageTable rows={groups.riskBased} label="Risk-based vaccines" />
      </Disclosure>
    {/if}

    <Card title="History{history.length ? ` (${history.length})` : ''}">
      {#snippet actions()}
        {#if history.length > 0}
          <Input
            type="search"
            size="toolbar"
            class="filter-input"
            aria-label="Filter history"
            placeholder="Filter history"
            bind:value={nameFilter}
          />
        {/if}
      {/snippet}
      {#if history.length === 0}
        <EmptyState size="sm">No immunizations recorded yet.</EmptyState>
      {:else if shownHistory.length === 0}
        <EmptyState size="sm">No doses match this filter.</EmptyState>
      {:else}
        <DoseTable
          doses={shownHistory}
          label="Immunization history"
          showVaccine
          onEdit={openForm}
          onDelete={(dose) => deleting.ask(dose)}
        />
      {/if}
    </Card>
  </div>
</LoadState>

<DoseFormModal bind:open={formOpen} dose={editing} {refs} onSaved={load} />

<ConfirmDialog
  bind:open={deleting.open}
  title="Delete immunization"
  message={deleting.target
    ? `Delete the ${deleting.target.name} dose of ${formatDate(deleting.target.date_given)}? This cannot be undone.`
    : ''}
  confirmLabel="Delete"
  busyLabel="Deleting…"
  onConfirm={performDelete}
/>

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
  /* Placement only: the paint is Input's toolbar size. */
  .sections :global(.filter-input) {
    width: 12rem;
  }
</style>
