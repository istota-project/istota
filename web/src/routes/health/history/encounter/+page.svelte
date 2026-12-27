<script lang="ts">
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { base } from '$app/paths';
  import {
    deleteEncounter,
    getEncounter,
    linkDiagnosisEncounter,
    listDiagnoses,
    unlinkDiagnosisEncounter,
    type Diagnosis,
    type Encounter,
    type HealthDocument,
    type HealthPanel,
    type Medication,
  } from '$lib/api';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    Select,
    type KebabItem,
    type SelectOption,
    LoadState,
    PageHeader,
  } from '@minot/ui';
  import { linkableConditionOptions } from '$lib/health/conditions';
  import { encounterTitle, humanize } from '$lib/health/encounters';
  import { regimenText, takenFor } from '$lib/health/medications';
  import ConditionRow from '$lib/components/health/ConditionRow.svelte';
  import DocumentList from '$lib/components/health/DocumentList.svelte';
  import EncounterFormModal from '$lib/components/health/EncounterFormModal.svelte';
  import EncounterTypeBadge from '$lib/components/health/EncounterTypeBadge.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import RecordFacts from '$lib/components/health/RecordFacts.svelte';
  import { formatDate } from '@minot/ui/dateFormat';

  let loading = $state(true);
  let error = $state('');
  let encounter = $state<Encounter | null>(null);
  let diagnoses: Diagnosis[] = $state([]);
  let panels: HealthPanel[] = $state([]);
  let medications: Medication[] = $state([]);
  let documents: HealthDocument[] = $state([]);

  let formOpen = $state(false);
  let confirmDelete = $state(false);

  // Condition linking. The pool is every condition, not just the ones on this
  // encounter, so it is loaded separately from `getEncounter`.
  let allDiagnoses: Diagnosis[] = $state([]);
  let linkPick = $state('');
  let linking = $state(false);
  let linkError = $state('');
  const unlinkTarget = createConfirm<Diagnosis>();

  const encounterId = $derived.by(() => {
    const raw = page.url.searchParams.get('id');
    const n = raw ? Number(raw) : NaN;
    return Number.isFinite(n) ? n : null;
  });

  async function load() {
    if (encounterId === null) {
      error = 'Missing encounter id';
      loading = false;
      return;
    }
    error = '';
    try {
      const resp = await getEncounter(encounterId);
      encounter = resp.encounter;
      diagnoses = resp.diagnoses;
      panels = resp.panels;
      medications = resp.medications ?? [];
      documents = resp.documents ?? [];
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load encounter';
    } finally {
      loading = false;
    }
  }

  /**
   * The pool for the link picker.
   *
   * Deliberately non-fatal and separate from `load()`: an encounter that
   * renders without its picker is still usable, so a failure here must not
   * replace the page with an error.
   */
  async function loadConditions() {
    try {
      const resp = await listDiagnoses({ status: 'all', limit: 500 });
      allDiagnoses = resp.diagnoses;
    } catch {
      allDiagnoses = [];
    }
  }

  // A condition already linked to some *other* encounter is still offered:
  // that is the point of the many-to-many. Only what is on THIS encounter is
  // excluded, so the picker never offers a no-op.
  const linkOptions: SelectOption[] = $derived(
    linkableConditionOptions(
      allDiagnoses,
      diagnoses.map((d) => d.id),
    ),
  );

  async function linkCondition() {
    if (!linkPick || encounterId === null) return;
    linking = true;
    linkError = '';
    try {
      await linkDiagnosisEncounter(Number(linkPick), encounterId);
      linkPick = '';
      await Promise.all([load(), loadConditions()]);
    } catch (e) {
      linkError = e instanceof Error ? e.message : 'Failed to link condition';
    } finally {
      linking = false;
    }
  }

  async function unlinkCondition() {
    if (encounterId === null || !unlinkTarget.target) return;
    await unlinkDiagnosisEncounter(unlinkTarget.target.id, encounterId);
    await Promise.all([load(), loadConditions()]);
  }

  function conditionMenu(d: Diagnosis): KebabItem[] {
    return [
      { label: 'Open conditions', href: `${base}/health/history/diagnoses` },
      {
        label: 'Unlink from this encounter',
        onSelect: () => {
          unlinkTarget.ask(d);
        },
      },
    ];
  }

  async function destroy() {
    if (encounterId === null) return;
    await deleteEncounter(encounterId);
    await goto(`${base}/health/history`);
  }

  const facts = $derived(
    encounter
      ? [
          { label: 'Date', value: formatDate(encounter.encounter_date) },
          { label: 'Provider', value: encounter.provider },
          { label: 'Facility', value: encounter.facility },
          { label: 'Specialty', value: humanize(encounter.specialty) },
        ]
      : [],
  );

  onMount(loadConditions);
  $effect(() => {
    encounterId;
    load();
  });
</script>

{#snippet status()}
  {#if encounter}<EncounterTypeBadge type={encounter.encounter_type} />{/if}
{/snippet}

{#snippet encounterActions()}
  <Button onclick={() => (formOpen = true)}>Edit</Button>
  <Button variant="danger" onclick={() => (confirmDelete = true)}>Delete</Button>
{/snippet}

<LoadState {loading} {error} empty={!encounter} onRetry={load}>
  {#snippet header()}
    <PageHeader
      title={encounter ? encounterTitle(encounter) : 'Encounter'}
      back={{ href: `${base}/health/history`, label: 'Medical history' }}
      badge={encounter ? status : undefined}
      actions={encounter ? encounterActions : undefined}
    />
  {/snippet}
  {#snippet emptyState()}
    <EmptyState>Encounter not found.</EmptyState>
  {/snippet}
  {#if encounter}
    <RecordColumns>
      <RecordFacts {facts} notes={encounter.notes} />

      <Card title="Conditions{diagnoses.length ? ` (${diagnoses.length})` : ''}">
        {#if diagnoses.length > 0}
          <ul class="divided-list">
            {#each diagnoses as d (d.id)}
              <ConditionRow
                condition={d}
                menu={conditionMenu(d)}
                href="{base}/health/history/diagnoses"
                showStatus
              />
            {/each}
          </ul>
        {/if}
        <div class="hstack wrap">
          <Select
            value={linkPick}
            options={linkOptions}
            onValueChange={(v) => (linkPick = v)}
            placeholder={linkOptions.length
              ? 'Link an existing condition…'
              : 'No conditions to link'}
            disabled={linking || linkOptions.length === 0}
            ariaLabel="Link an existing condition"
            size="md"
          />
          <Button
            onclick={linkCondition}
            disabled={!linkPick || linking}
            loading={linking}
            loadingLabel="Linking…">Link</Button
          >
        </div>
        {#if linkError}
          <Alert appearance="inline" variant="danger" role="alert">{linkError}</Alert>
        {/if}
      </Card>

      {#snippet aside()}
        {#if panels.length > 0}
          <Card title="Lab panels">
            <ul class="divided-list">
              {#each panels as p (p.id)}
                <li>
                  <a class="link-quiet title-card" href="{base}/health/labs/panel?id={p.id}"
                    >{p.panel_type || 'Lab panel'}</a
                  >
                  <p class="caption">
                    {[
                      formatDate(p.drawn_at),
                      p.lab_name,
                      `${p.biomarker_count} marker${p.biomarker_count === 1 ? '' : 's'}`,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </p>
                </li>
              {/each}
            </ul>
          </Card>
        {/if}
        {#if medications.length > 0}
          <Card title="Medications">
            <ul class="divided-list">
              {#each medications as m (m.id)}
                <li>
                  <div class="hstack wrap">
                    <a
                      class="link-quiet title-card"
                      href="{base}/health/medications/detail?id={m.id}">{m.name}</a
                    >
                    {#if !m.active}<Badge size="sm">Stopped</Badge>{/if}
                  </div>
                  <p class="caption">
                    {[regimenText(m), takenFor(m) && `for ${takenFor(m)}`]
                      .filter(Boolean)
                      .join(' · ')}
                  </p>
                </li>
              {/each}
            </ul>
          </Card>
        {/if}
        <Card title="Documents">
          <DocumentList entityType="encounter" entityId={encounter!.id} {documents} />
        </Card>
      {/snippet}
    </RecordColumns>
  {/if}
</LoadState>

<EncounterFormModal bind:open={formOpen} {encounter} onSaved={load} />

<ConfirmDialog
  bind:open={confirmDelete}
  title="Delete encounter"
  message="Are you sure you want to delete this encounter? Linked panels, diagnoses and documents keep their data but lose the link."
  confirmLabel="Delete"
  busyLabel="Deleting…"
  onConfirm={destroy}
/>

<!-- Unlinking keeps the condition, so this takes the primary confirm rather
     than the red one: it is the "did you mean that" gate a document detach
     gets, not a destructive action. -->
<ConfirmDialog
  bind:open={unlinkTarget.open}
  title="Unlink condition"
  message={`Are you sure you want to unlink ${unlinkTarget.target?.name ?? 'this condition'} from this encounter? The condition is kept, along with its links to any other encounters.`}
  confirmLabel="Unlink"
  confirmVariant="primary"
  busyLabel="Unlinking…"
  onConfirm={unlinkCondition}
/>
