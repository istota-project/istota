<script lang="ts">
  import { onDestroy } from 'svelte';
  import { base } from '$app/paths';
  import { goto } from '$app/navigation';
  import {
    extractHealthPanel,
    saveHealthBiomarkers,
    updateHealthPanel,
    uploadHealthPanel,
    healthPanelSourceUrl,
    SPECIMENS,
    specimenLabel,
    type Biomarker,
    type Specimen,
  } from '$lib/api';
  import { Alert, Button, Card, Field, FormGrid, Input, Select } from '@minot/ui';
  import { formatDate, localDateISO } from '@minot/ui/dateFormat';
  import ImportPage from '$lib/components/health/ImportPage.svelte';
  import MarkerEditor from '$lib/components/health/MarkerEditor.svelte';
  import RecordColumns from '$lib/components/health/RecordColumns.svelte';
  import { labValueForSave } from '$lib/health/units';

  let file: File | null = $state(null);

  let uploading = $state(false);
  let extracting = $state(false);
  let saving = $state(false);

  let panelId: number | null = $state(null);
  let mime: string | null = $state(null);
  let collision: { existing_id: number; drawn_at: string; lab_name: string | null } | null =
    $state(null);
  let warnings: string[] = $state([]);
  let extracted: Biomarker[] = $state([]);

  // Panel-level metadata — uploaded with a placeholder date, replaced from
  // the LLM extraction, then editable before confirm.
  const today = localDateISO();
  let drawnAt = $state(today);
  let labName = $state('');
  let panelType = $state('');
  // '' is "not stated", which the server stores as NULL.
  let specimen: Specimen | '' = $state('');
  const specimenOptions = [
    { value: '', label: 'Not stated' },
    ...SPECIMENS.map((s) => ({ value: s, label: specimenLabel(s) })),
  ];

  let error = $state('');
  // The upload is a draft panel from the moment it lands, so a report that could
  // not be read is still reviewed, and typed in by hand.
  let reviewing = $state(false);

  async function doUpload() {
    if (!file) return;
    error = '';
    uploading = true;
    try {
      // Use today as a placeholder date so the panel row creates cleanly;
      // the LLM will fill the real ``drawn_at`` during extraction.
      const resp = await uploadHealthPanel(file, today);
      panelId = resp.id;
      mime = file.type || null;
      collision = resp.collision ?? null;
      await doExtract();
      reviewing = true;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Upload failed';
    } finally {
      uploading = false;
    }
  }

  // Leaving ends the wait; the daemon still finishes the extraction.
  const unmounted = new AbortController();
  onDestroy(() => unmounted.abort());

  async function doExtract() {
    if (panelId == null) return;
    error = '';
    extracting = true;
    try {
      const resp = await extractHealthPanel(panelId, unmounted.signal);
      extracted = resp.biomarkers.map((b, idx) => ({
        id: -(idx + 1),
        panel_id: panelId!,
        name: b.name || '',
        display_name: b.display_name ?? null,
        value: labValueForSave(b.value),
        unit: b.unit || '',
        ref_range_low: b.ref_range_low ?? null,
        ref_range_high: b.ref_range_high ?? null,
        flag: b.flag ?? null,
      }));
      warnings = resp.warnings || [];
      // Prefill the editable header from the LLM's metadata extraction.
      // Falls back to today (the placeholder we uploaded with) when the
      // model couldn't find a date.
      if (resp.drawn_at) drawnAt = resp.drawn_at;
      if (resp.lab_name) labName = resp.lab_name;
      if (resp.panel_type) panelType = resp.panel_type;
      if (resp.specimen) specimen = resp.specimen;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Extraction failed';
    } finally {
      extracting = false;
    }
  }

  async function confirm() {
    if (panelId == null) return;
    saving = true;
    error = '';
    try {
      // Persist whatever the user has in the metadata fields (extracted
      // values or their edits) before flipping the panel out of draft.
      await updateHealthPanel(panelId, {
        drawn_at: drawnAt,
        lab_name: labName,
        panel_type: panelType,
        specimen: specimen || null,
      });
      await saveHealthBiomarkers(
        panelId,
        extracted.map((b) => ({
          name: b.name,
          display_name: b.display_name ?? undefined,
          value: labValueForSave(b.value),
          unit: b.unit,
          ref_range_low: b.ref_range_low ?? undefined,
          ref_range_high: b.ref_range_high ?? undefined,
          flag: b.flag ?? undefined,
        })),
        true,
      );
      goto(`${base}/health/labs/panel?id=${panelId}`);
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to save';
    } finally {
      saving = false;
    }
  }
</script>

{#snippet preview()}
  <Card title="Source document">
    {#if mime?.startsWith('image/')}
      <img class="source" src={healthPanelSourceUrl(panelId!)} alt="Lab report" />
    {:else}
      <embed
        class="source document"
        src={healthPanelSourceUrl(panelId!)}
        type={mime || 'application/pdf'}
      />
    {/if}
  </Card>
{/snippet}

<ImportPage
  title="Upload lab results"
  back={{ href: `${base}/health/labs`, label: 'Labs' }}
  about="A lab report. The date, lab, panel, specimen and every marker are read from it, and you check them before they join your history."
  bind:file
  {reviewing}
  reading={uploading ? 'Reading the report…' : undefined}
  onread={doUpload}
  {error}
  {warnings}
>
  {#if collision}
    <Alert appearance="inline" variant="warn">
      You already have a panel from {collision.lab_name || 'this lab'} on {formatDate(
        collision.drawn_at,
      )}. This one is saved separately.
      <a href="{base}/health/labs/panel?id={collision.existing_id}">Open the existing panel</a>
    </Alert>
  {/if}
  <RecordColumns even aside={preview}>
    <Card title="Details">
      <FormGrid>
        <Field label="Collected">
          <Input type="date" bind:value={drawnAt} required />
        </Field>
        <Field label="Lab">
          <Input type="text" bind:value={labName} placeholder="Quest, Kaiser, …" />
        </Field>
        <Field label="Panel type">
          <Input type="text" bind:value={panelType} placeholder="CBC, CMP, Lipid, …" />
        </Field>
        <Field label="Specimen">
          <Select
            value={specimen}
            options={specimenOptions}
            onValueChange={(v) => (specimen = v as Specimen | '')}
            ariaLabel="Specimen"
            fullWidth
          />
        </Field>
      </FormGrid>
    </Card>
    <Card title="Markers ({extracted.length})" description="Check each one against the report.">
      <MarkerEditor bind:rows={extracted} panelId={panelId!} flags />
    </Card>
  </RecordColumns>
  {#snippet actions()}
    <Button disabled={saving} loading={extracting} loadingLabel="Reading…" onclick={doExtract}
      >Read again</Button
    >
    <Button
      variant="primary"
      disabled={extracting || extracted.length === 0}
      loading={saving}
      loadingLabel="Saving…"
      onclick={confirm}>Confirm and save</Button
    >
  {/snippet}
</ImportPage>

<style>
  .source {
    display: block;
    width: 100%;
    border-radius: var(--radius-sm);
  }
  .document {
    height: 600px;
  }
</style>
