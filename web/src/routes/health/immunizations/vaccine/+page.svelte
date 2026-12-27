<script lang="ts">
  import { Plus } from '@lucide/svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { base } from '$app/paths';
  import { page } from '$app/state';
  import {
    getImmunizationCoverage,
    getImmunizationExplainer,
    listImmunizations,
    listImmunizationRefs,
    deleteImmunization,
    type CoverageEntry,
    type Immunization,
    type ImmunizationExplainer,
    type ImmunizationRef,
  } from '$lib/api';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    LoadState,
    PageHeader,
    Timestamp,
    Disclosure,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { formatDate } from '@minot/ui/dateFormat';
  import DoseFormModal from '$lib/components/health/DoseFormModal.svelte';
  import DoseTable from '$lib/components/health/DoseTable.svelte';
  import { humanize } from '$lib/health/encounters';
  import { dueText } from '$lib/health/immunizations';
  import { immunizationStatusLabel, immunizationStatusVariant } from '$lib/health/status';

  let name = $derived(page.url.searchParams.get('name') || '');
  let loading = $state(true);
  let error = $state('');
  let ref: ImmunizationRef | null = $state(null);
  let entry: CoverageEntry | null = $state(null);
  let history: Immunization[] = $state([]);
  let explainer: ImmunizationExplainer | null = $state(null);
  let explainerLoading = $state(false);

  const loads = latest();

  async function load() {
    if (!name) return;
    const current = loads.next();
    error = '';
    try {
      const [refResp, cov, hist] = await Promise.all([
        listImmunizationRefs(),
        getImmunizationCoverage(),
        listImmunizations({ name, limit: 200 }),
      ]);
      if (!current()) return;
      ref = refResp.refs.find((r) => r.name === name) ?? null;
      entry = cov.coverage.find((c) => c.name === name) ?? null;
      history = hist.immunizations;
    } catch (e) {
      if (!current()) return;
      error = e instanceof Error ? e.message : 'Failed to load';
    } finally {
      if (current()) loading = false;
    }

    // Kept over a reload of the same vaccine: only the doses changed.
    if (explainer?.name !== name) explainer = null;
    if (entry && !explainer && current()) {
      explainerLoading = true;
      try {
        const next = await getImmunizationExplainer(name);
        if (current()) explainer = next;
      } catch {
        // Leave whatever was last successfully loaded in place.
      } finally {
        if (current()) explainerLoading = false;
      }
    }
  }

  let formOpen = $state(false);
  // null while the form logs a new one.
  let editing: Immunization | null = $state(null);

  function openForm(dose: Immunization | null) {
    editing = dose;
    formOpen = true;
  }

  const deleting = createConfirm<Immunization>();

  async function performDelete() {
    if (!deleting.target) return;
    await deleteImmunization(deleting.target.id);
    await load();
  }

  $effect(() => {
    if (name) load();
  });
</script>

{#snippet headerActions()}
  <Button icon={Plus} onclick={() => openForm(null)}>Log dose</Button>
{/snippet}

{#snippet status()}
  {#if entry}
    <Badge variant={immunizationStatusVariant(entry.status)}
      >{immunizationStatusLabel(entry.status)}</Badge
    >
  {/if}
{/snippet}

<LoadState {loading} {error} empty={!ref}>
  {#snippet header()}
    <PageHeader
      title={ref?.display_name || name}
      back={{ href: `${base}/health/immunizations`, label: 'Immunizations' }}
      description={ref
        ? [humanize(ref.category), ref.schedule].filter(Boolean).join(' · ')
        : undefined}
      badge={entry ? status : undefined}
      actions={ref ? headerActions : undefined}
    />
  {/snippet}
  {#snippet emptyState()}
    <EmptyState>Unknown vaccine "{name}". It may not be in the canonical reference list.</EmptyState
    >
  {/snippet}
  {#if ref}
    <div class="vstack sections">
      <Card>
        {#if entry}
          <dl class="kv-stacked">
            <div>
              <dt>Last dose</dt>
              <dd><Timestamp value={entry.last_given} empty="None on record" /></dd>
            </div>
            <div>
              <dt>Doses recorded</dt>
              <dd>{entry.dose_count}</dd>
            </div>
            {#if entry.next_due}
              <div>
                <dt>Next due</dt>
                <dd>
                  <Timestamp value={entry.next_due} />
                  <span class="caption">{dueText(entry.days_until_due)}</span>
                </dd>
              </div>
            {/if}
            {#if ref.typical_age_range}
              <div>
                <dt>Typical age</dt>
                <dd>{ref.typical_age_range}</dd>
              </div>
            {/if}
          </dl>
        {/if}
        {#if ref.description}
          <p class="reading muted">{ref.description}</p>
        {/if}
      </Card>

      {#if explainerLoading}
        <Card title="About this vaccine">
          <p class="caption">Loading…</p>
        </Card>
      {:else if explainer && explainer.summary}
        <Disclosure variant="card" summary="About this vaccine">
          <div class="vstack reading">
            <p>{explainer.summary}</p>
            {#if explainer.why_it_matters.length > 0}
              <h3 class="micro-label">Why it matters</h3>
              <ul>
                {#each explainer.why_it_matters as item (item)}
                  <li>{item}</li>
                {/each}
              </ul>
            {/if}
            {#if explainer.disclaimer}
              <p class="caption">{explainer.disclaimer}</p>
            {/if}
          </div>
        </Disclosure>
      {/if}

      <Card title="Doses{history.length ? ` (${history.length})` : ''}">
        {#if history.length === 0}
          <EmptyState size="sm">No doses recorded yet.</EmptyState>
        {:else}
          <DoseTable
            doses={history}
            label="Doses"
            onEdit={openForm}
            onDelete={(dose) => deleting.ask(dose)}
          />
        {/if}
      </Card>
    </div>
  {/if}
</LoadState>

<DoseFormModal
  bind:open={formOpen}
  dose={editing}
  refs={ref ? [ref] : []}
  vaccine={name}
  onSaved={load}
/>

<ConfirmDialog
  bind:open={deleting.open}
  title="Delete immunization"
  message={deleting.target
    ? `Delete the dose of ${formatDate(deleting.target.date_given)}? This cannot be undone.`
    : ''}
  confirmLabel="Delete"
  busyLabel="Deleting…"
  onConfirm={performDelete}
/>

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
  .reading {
    max-width: 75ch;
    font-size: var(--text-sm);
    line-height: var(--leading-relaxed);
  }
  .reading p,
  .reading h3 {
    margin: 0;
  }
  .reading ul {
    margin: 0;
    padding-left: var(--space-4);
  }
</style>
