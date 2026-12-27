<script lang="ts">
  import { onMount } from 'svelte';
  import { Plus } from '@lucide/svelte';
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
  import { listDiagnoses, listEncounters, type Diagnosis, type Encounter } from '$lib/api';
  import {
    Badge,
    Button,
    Card,
    DataTable,
    DateRangeFilter,
    EmptyState,
    LoadState,
    PageHeader,
    Select,
    Timestamp,
    type DataTableColumn,
    type SelectOption,
  } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';
  import EncounterFormModal from '$lib/components/health/EncounterFormModal.svelte';
  import EncounterTypeBadge from '$lib/components/health/EncounterTypeBadge.svelte';
  import {
    encounterTitle,
    encounterTypeOptions,
    encounterWho,
    humanize,
  } from '$lib/health/encounters';
  import { diagnosisStatusVariant, severityVariant } from '$lib/health/status';

  let loading = $state(true);
  let error = $state('');
  let encounters: Encounter[] = $state([]);
  // One fetch of every condition: the panel leaves out the resolved ones, and
  // the add form's link picker needs the whole pool. They come sorted active,
  // chronic, resolved.
  let allDiagnoses: Diagnosis[] = $state([]);
  const current = $derived(allDiagnoses.filter((d) => d.status !== 'resolved'));

  let typeFilter = $state('');
  let sinceFilter = $state('');
  let untilFilter = $state('');

  let formOpen = $state(false);

  async function load() {
    error = '';
    try {
      const [encResp, diagResp] = await Promise.all([
        listEncounters({
          type: typeFilter || undefined,
          since: sinceFilter || undefined,
          until: untilFilter || undefined,
          limit: 200,
        }),
        listDiagnoses({ status: 'all', limit: 500 }),
      ]);
      encounters = encResp.encounters;
      allDiagnoses = diagResp.diagnoses;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load history';
    } finally {
      loading = false;
    }
  }

  const encounterHref = (e: Encounter) => `${base}/health/history/encounter?id=${e.id}`;

  const columns: DataTableColumn<Encounter>[] = [
    { key: 'title', label: 'Encounter', value: encounterTitle, primary: true, grow: true },
    { key: 'type', label: 'Type', value: (e) => e.encounter_type, width: '9rem', cardHidden: true },
    { key: 'who', label: 'Provider', value: encounterWho, width: '14rem', cardHidden: true },
    { key: 'date', label: 'Date', value: (e) => e.encounter_date, width: '8rem', cardHidden: true },
  ];

  const filtered = $derived(!!(typeFilter || sinceFilter || untilFilter));

  // The type in use stays among the choices when a filter leaves no encounter of it.
  const typeFilterOptions: SelectOption[] = $derived([
    { value: '', label: 'All types' },
    ...encounterTypeOptions([typeFilter, ...encounters.map((e) => e.encounter_type)]),
  ]);

  onMount(load);
</script>

{#snippet headerActions()}
  <Button icon={Plus} onclick={() => (formOpen = true)}>Add encounter</Button>
  <Button href="{base}/health/history/import">Import</Button>
  <Button href="{base}/health/history/diagnoses">Conditions</Button>
{/snippet}

{#snippet cell(e: Encounter, col: DataTableColumn<Encounter>)}
  {#if col.key === 'title'}
    <div class="hstack title">
      <a class="link-quiet title-card" href={encounterHref(e)}>{encounterTitle(e)}</a>
      <span class="card-only"><EncounterTypeBadge type={e.encounter_type} /></span>
    </div>
    {#if e.reason && e.specialty}<p class="caption card-hidden">{humanize(e.specialty)}</p>{/if}
    <p class="caption card-only">
      {[formatDate(e.encounter_date), encounterWho(e)].filter(Boolean).join(' · ')}
    </p>
  {:else if col.key === 'type'}
    <EncounterTypeBadge type={e.encounter_type} />
  {:else if col.key === 'who'}
    {e.provider ?? e.facility ?? ''}
    {#if e.provider && e.facility}<p class="caption">{e.facility}</p>{/if}
  {:else}
    <Timestamp value={e.encounter_date} />
  {/if}
{/snippet}

<LoadState {loading} {error} hasData={encounters.length > 0} onRetry={load}>
  {#snippet header()}
    <PageHeader title="Medical history" actions={headerActions} />
    <div class="filter-bar toolbar control-row">
      <Select
        value={typeFilter}
        options={typeFilterOptions}
        onValueChange={(v) => {
          typeFilter = v;
          load();
        }}
        ariaLabel="Type filter"
        widthChars={9}
      />
      <DateRangeFilter bind:from={sinceFilter} bind:to={untilFilter} onChange={load} />
    </div>
  {/snippet}
  <div class="layout">
    <div class="timeline">
      {#if encounters.length === 0 && filtered}
        <EmptyState>No encounters match this filter.</EmptyState>
      {:else if encounters.length === 0}
        <EmptyState actionLabel="Add encounter" onaction={() => (formOpen = true)}
          >No encounters yet.</EmptyState
        >
      {:else}
        <Card title="Encounters ({encounters.length})">
          <DataTable
            rows={encounters}
            {columns}
            {cell}
            label="Encounters"
            rowKey={(e) => e.id}
            cards
            onCard
            bleed
            onrowclick={(e) => goto(encounterHref(e))}
          />
        </Card>
      {/if}
    </div>

    <aside>
      <Card title="Conditions">
        {#snippet actions()}
          <Button variant="pill" size="sm" href="{base}/health/history/diagnoses">View all</Button>
        {/snippet}
        {#if current.length === 0}
          <EmptyState size="sm">No active conditions on file.</EmptyState>
        {:else}
          <ul class="divided-list">
            {#each current as d (d.id)}
              <li class="condition">
                <span class="name">{d.name}</span>
                <span class="hstack">
                  {#if d.status === 'chronic'}
                    <Badge size="sm" variant={diagnosisStatusVariant(d.status)}>Chronic</Badge>
                  {/if}
                  {#if d.severity}
                    <Badge size="sm" variant={severityVariant(d.severity)}>{d.severity}</Badge>
                  {/if}
                </span>
              </li>
            {/each}
          </ul>
        {/if}
      </Card>
    </aside>
  </div>
</LoadState>

<EncounterFormModal
  bind:open={formOpen}
  encounter={null}
  conditions={allDiagnoses}
  onSaved={load}
/>

<style>
  /* The money section-tools pattern: `nowrap` so the type filter and the range
     stay one line, and the range the only member giving ground. Without it the
     range broke into a three-line column on a phone. */
  .filter-bar {
    flex-wrap: nowrap;
    margin-bottom: var(--space-4);
  }

  /* :global because the subject is DateRangeFilter's root. Placement, not
     paint: the range is what absorbs a narrow phone, and the Select holds the
     width its own `widthChars` reserves. */
  .filter-bar :global(.date-range) {
    flex: 1 1 auto;
    min-width: 0;
  }

  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 20rem;
    align-items: start;
    gap: var(--space-4);
  }
  @media (max-width: 768px) {
    .layout {
      grid-template-columns: minmax(0, 1fr);
    }
  }
  /* The type stands at the row's end on a phone, where the columns are gone. */
  .title {
    align-items: baseline;
    justify-content: space-between;
  }
  .title a {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .condition {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-3);
    font-size: var(--text-sm);
  }
  .condition .name {
    min-width: 0;
    line-height: var(--leading-snug);
    overflow-wrap: anywhere;
  }
</style>
