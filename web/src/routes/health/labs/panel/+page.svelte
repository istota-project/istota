<script lang="ts">
  import { onMount } from 'svelte';
  import { base } from '$app/paths';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import {
    deleteHealthPanel,
    getHealthPanel,
    healthPanelSourceUrl,
    listEncounters,
    saveHealthBiomarkers,
    updateHealthPanel,
    SPECIMENS,
    specimenLabel,
    type Biomarker,
    type Encounter,
    type HealthPanel,
    type Specimen,
  } from '$lib/api';
  import EncounterSummary from '$lib/components/health/EncounterSummary.svelte';
  import MarkerEditor from '$lib/components/health/MarkerEditor.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import { encounterTitle } from '$lib/health/encounters';
  import { formatRange, markerText } from '$lib/health/labs';
  import LabFlag from '$lib/components/health/LabFlag.svelte';
  import {
    Alert,
    Badge,
    Button,
    Card,
    ConfirmDialog,
    DataTable,
    Field,
    FormGrid,
    Select,
    PageHeader,
    type DataTableColumn,
    type SelectOption,
    LoadState,
    Input,
  } from '@minot/ui';
  import { formatDate } from '@minot/ui/dateFormat';
  import { labValueForSave } from '$lib/health/units';

  // Read the panel id from ?id=… so the page is statically prerenderable
  // under adapter-static; the actual lookup happens client-side.
  let id = $derived(Number(page.url.searchParams.get('id') ?? 0));

  let loading = $state(true);
  let error = $state('');
  let info = $state('');
  let panel = $state<HealthPanel | null>(null);
  let biomarkers: Biomarker[] = $state([]);
  let source = $state({ available: false, mime: null as string | null });

  let editing = $state(false);
  let saving = $state(false);
  let confirmDelete = $state(false);

  // Header field edits — populated when entering edit mode so Cancel can
  // discard cleanly without re-fetching.
  let editDrawnAt = $state('');
  let editLabName = $state('');
  let editPanelType = $state('');
  // '' is "not stated", stored as NULL.
  let editSpecimen: Specimen | '' = $state('');
  const specimenOptions = [
    { value: '', label: 'Not stated' },
    ...SPECIMENS.map((s) => ({ value: s, label: specimenLabel(s) })),
  ];
  // `''` means "no link"; numeric string is an encounter id. <select> binds
  // to strings, so we round-trip through string for clean change detection.
  let editEncounterId = $state('');

  let encounters: Encounter[] = $state([]);
  let encountersLoaded = $state(false);

  function startEditing() {
    if (!panel) return;
    // Truncate any time-of-day portion for the <input type="date">.
    editDrawnAt = (panel.drawn_at || '').slice(0, 10);
    editLabName = panel.lab_name || '';
    editPanelType = panel.panel_type || '';
    editSpecimen = panel.specimen ?? '';
    editEncounterId = panel.encounter_id == null ? '' : String(panel.encounter_id);
    editing = true;
    loadEncounters();
  }

  async function loadEncounters() {
    if (encountersLoaded) return;
    try {
      const resp = await listEncounters({ limit: 200 });
      encounters = resp.encounters;
      encountersLoaded = true;
    } catch {
      // Non-fatal; the select will just be empty.
    }
  }

  const encounterLabel = (e: Encounter) =>
    [formatDate(e.encounter_date), encounterTitle(e), e.provider ?? e.facility]
      .filter(Boolean)
      .join(' · ');

  const encounterOptions: SelectOption[] = $derived([
    { value: '', label: 'Not linked' },
    ...encounters.map((e) => ({ value: String(e.id), label: encounterLabel(e) })),
  ]);

  const linkedEncounter: Encounter | null = $derived.by(() => {
    const p = panel;
    if (!p || p.encounter_id == null) return null;
    return encounters.find((e) => e.id === p.encounter_id) ?? null;
  });

  async function load() {
    error = '';
    try {
      const resp = await getHealthPanel(id);
      panel = resp.panel;
      biomarkers = [...resp.biomarkers];
      source = resp.source;
      // Fetch encounters in the background so the read-mode label can
      // resolve. Cheap; the list is small.
      void loadEncounters();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to load panel';
    } finally {
      loading = false;
    }
  }

  async function save() {
    if (!panel) return;
    const wasDraft = panel.draft;
    saving = true;
    error = '';
    info = '';
    try {
      // Only send header fields that actually changed; the API treats
      // an explicit empty string as "set to null", which we want for
      // the user clearing lab/panel_type but not as an accidental wipe.
      const headerPatch: Record<string, unknown> = {};
      if (editDrawnAt && editDrawnAt !== (panel.drawn_at || '').slice(0, 10)) {
        headerPatch.drawn_at = editDrawnAt;
      }
      if (editLabName !== (panel.lab_name || '')) {
        headerPatch.lab_name = editLabName;
      }
      if (editPanelType !== (panel.panel_type || '')) {
        headerPatch.panel_type = editPanelType;
      }
      if (editSpecimen !== (panel.specimen ?? '')) {
        headerPatch.specimen = editSpecimen || null;
      }
      const newEncounterId = editEncounterId === '' ? null : Number(editEncounterId);
      if (newEncounterId !== (panel.encounter_id ?? null)) {
        headerPatch.encounter_id = newEncounterId;
      }
      if (Object.keys(headerPatch).length > 0) {
        await updateHealthPanel(id, headerPatch);
      }

      const payload = biomarkers.map((b) => ({
        name: b.name,
        display_name: b.display_name ?? undefined,
        value: labValueForSave(b.value),
        unit: b.unit,
        ref_range_low: b.ref_range_low ?? undefined,
        ref_range_high: b.ref_range_high ?? undefined,
        flag: b.flag ?? undefined,
      }));
      await saveHealthBiomarkers(id, payload, true);
      info = wasDraft ? 'Saved and confirmed.' : 'Saved.';
      editing = false;
      await load();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to save';
    } finally {
      saving = false;
    }
  }

  async function confirmDraftOnly() {
    error = '';
    try {
      await updateHealthPanel(id, { draft: false });
      info = 'Panel confirmed.';
      await load();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to confirm';
    }
  }

  async function deletePanel() {
    await deleteHealthPanel(id);
    await goto(`${base}/health/labs`);
  }

  function cancelEditing() {
    // The rows are edited in place, so what was typed goes with a fresh read.
    editing = false;
    error = '';
    void load();
  }

  const about = $derived(
    panel
      ? [
          formatDate(panel.drawn_at),
          panel.lab_name,
          panel.specimen ? specimenLabel(panel.specimen) : '',
        ]
          .filter(Boolean)
          .join(' · ')
      : '',
  );

  const flaggedText = $derived.by(() => {
    const flagged = biomarkers.filter((b) => b.flag).length;
    return flagged ? `${flagged} outside the lab's range` : '';
  });

  const columns: DataTableColumn<Biomarker>[] = [
    { key: 'name', label: 'Marker', value: (b) => b.name, primary: true, grow: true },
    { key: 'value', label: 'Value', value: (b) => b.value, width: '30%', cardHidden: true },
    {
      key: 'range',
      label: 'Lab range',
      value: (b) => b.ref_range_low,
      width: '25%',
      cardHidden: true,
    },
    { key: 'flag', label: 'Flag', value: (b) => b.flag, width: '4rem', cardHidden: true },
  ];

  onMount(load);
</script>

{#snippet status()}
  <Badge size="sm" variant="warn">Draft</Badge>
{/snippet}

{#snippet headerActions()}
  {#if editing}
    <Button onclick={cancelEditing} disabled={saving}>Cancel</Button>
    <Button variant="primary" onclick={save} loading={saving} loadingLabel="Saving…"
      >{panel?.draft ? 'Save and confirm' : 'Save'}</Button
    >
  {:else}
    {#if panel?.draft}
      <Button variant="primary" onclick={confirmDraftOnly}>Confirm</Button>
    {/if}
    <Button onclick={startEditing}>Edit</Button>
    <Button variant="danger" onclick={() => (confirmDelete = true)}>Delete</Button>
  {/if}
{/snippet}

{#snippet cell(b: Biomarker, col: DataTableColumn<Biomarker>)}
  {#if col.key === 'name'}
    <div class="hstack name">
      <a
        class="link-quiet title-card"
        href="{base}/health/labs/marker?name={encodeURIComponent(b.name)}"
        >{b.display_name || markerText(b.name)}</a
      >
      <span class="card-only">
        {#if b.flag}<LabFlag flag={b.flag} />{/if}
        <span class="num">{b.value ?? '—'}</span> <span class="muted">{b.unit}</span>
      </span>
    </div>
    {#if formatRange(b.ref_range_low, b.ref_range_high)}
      <p class="caption card-only">Range {formatRange(b.ref_range_low, b.ref_range_high)}</p>
    {/if}
  {:else if col.key === 'value'}
    <span class="num">{b.value ?? '—'}</span> <span class="muted">{b.unit}</span>
  {:else if col.key === 'range'}
    {formatRange(b.ref_range_low, b.ref_range_high)}
  {:else if b.flag}
    <LabFlag flag={b.flag} />
  {/if}
{/snippet}

{#snippet beside()}
  {#if linkedEncounter}
    <Card title="Ordered at"><EncounterSummary encounter={linkedEncounter} /></Card>
  {/if}
  {#if source.available}
    <Card title="Source document">
      {#snippet actions()}
        <Button href={healthPanelSourceUrl(id)} target="_blank" rel="noopener"
          >Open in new tab</Button
        >
      {/snippet}
      {#if source.mime?.startsWith('image/')}
        <img class="source" src={healthPanelSourceUrl(id)} alt="Lab report" />
      {:else}
        <embed
          class="source document"
          src={healthPanelSourceUrl(id)}
          type={source.mime || 'application/pdf'}
        />
      {/if}
    </Card>
  {/if}
{/snippet}

<!-- A failed save keeps the panel; its message sits under the header. -->
<LoadState {loading} error={panel ? null : error} empty={!panel} onRetry={load}>
  {#snippet header()}
    <PageHeader
      title={panel?.panel_type || 'Lab panel'}
      back={{ href: `${base}/health/labs`, label: 'Labs' }}
      description={about}
      badge={panel?.draft ? status : undefined}
      actions={panel ? headerActions : undefined}
    />
  {/snippet}
  {#if panel}
    <div class="vstack sections">
      {#if info}<Alert appearance="inline" variant="info" role="status">{info}</Alert>{/if}
      {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
      {#if panel.draft && !editing}
        <Alert appearance="inline">
          Check the values against the report, then confirm. Until then they stay out of your
          history.
        </Alert>
      {/if}

      <RecordColumns
        even={source.available}
        aside={source.available || linkedEncounter ? beside : undefined}
      >
        {#if editing}
          <Card title="Details">
            <FormGrid>
              <Field label="Collected">
                <Input type="date" bind:value={editDrawnAt} />
              </Field>
              <Field label="Lab">
                <Input bind:value={editLabName} placeholder="Quest, Kaiser, …" />
              </Field>
              <Field label="Panel type">
                <Input bind:value={editPanelType} placeholder="CBC, CMP, Lipid, …" />
              </Field>
              <Field label="Specimen">
                <Select
                  value={editSpecimen}
                  options={specimenOptions}
                  onValueChange={(v) => (editSpecimen = v as Specimen | '')}
                  ariaLabel="Specimen"
                  fullWidth
                />
              </Field>
              <Field label="Linked encounter">
                <Select
                  value={editEncounterId}
                  options={encounterOptions}
                  onValueChange={(v) => (editEncounterId = v)}
                  ariaLabel="Linked encounter"
                  fullWidth
                />
              </Field>
            </FormGrid>
          </Card>
        {/if}
        <Card title="Markers ({biomarkers.length})" description={editing ? '' : flaggedText}>
          {#if editing}
            <MarkerEditor bind:rows={biomarkers} panelId={id} />
          {:else}
            <DataTable
              rows={biomarkers}
              {columns}
              {cell}
              label="Markers"
              rowKey={(b) => b.id}
              dense
              cards
              onCard
              bleed
            />
          {/if}
        </Card>
      </RecordColumns>
    </div>
  {/if}
</LoadState>

<ConfirmDialog
  bind:open={confirmDelete}
  title="Delete panel"
  message="Are you sure you want to delete this panel? This removes the panel, all its markers, the measurements taken from it and the source file."
  confirmLabel="Delete"
  busyLabel="Deleting…"
  confirmVariant="danger"
  onConfirm={deletePanel}
/>

<style>
  .sections {
    --vstack-gap: var(--space-4);
  }
  .name {
    justify-content: space-between;
  }
  .source {
    display: block;
    width: 100%;
    border-radius: var(--radius-sm);
  }
  .document {
    height: 600px;
  }
</style>
