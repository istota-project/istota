<script lang="ts">
  import { X } from '@lucide/svelte';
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
  import {
    Alert,
    IconButton,
    Button,
    Card,
    EmptyState,
    Field,
    FileDropZone,
    Select,
    Input,
    PageHeader,
    Spinner,
  } from '@minot/ui';
  import { localDateISO } from '@minot/ui/dateFormat';
  import { labValueForSave } from '$lib/health/units';

  const flagOptions = [
    { value: '', label: '—' },
    { value: 'H', label: 'H' },
    { value: 'L', label: 'L' },
    { value: 'C', label: 'C' },
  ];

  let file: File | null = $state(null);

  let uploading = $state(false);
  let extracting = $state(false);
  let saving = $state(false);

  let panelId: number | null = $state(null);
  let mime: string | null = $state(null);
  let collision: { existing_id: number; drawn_at: string; lab_name: string | null } | null =
    $state(null);
  let warnings: string[] = $state([]);
  let extracted: Partial<Biomarker>[] = $state([]);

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
  let info = $state('');

  function handleFile(e: Event) {
    const input = e.target as HTMLInputElement;
    file = input.files?.[0] ?? null;
  }

  async function doUpload() {
    if (!file) {
      error = 'Please pick a file first.';
      return;
    }
    error = '';
    info = '';
    uploading = true;
    try {
      // Use today as a placeholder date so the panel row creates cleanly;
      // the LLM will fill the real ``drawn_at`` during extraction.
      const resp = await uploadHealthPanel(file, today);
      panelId = resp.id;
      mime = file.type || null;
      collision = resp.collision ?? null;
      info = 'Uploaded. Running extraction…';
      await doExtract();
    } catch (e) {
      error = e instanceof Error ? e.message : 'Upload failed';
    } finally {
      uploading = false;
    }
  }

  async function doExtract() {
    if (panelId == null) return;
    extracting = true;
    try {
      const resp = await extractHealthPanel(panelId);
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
      info = `Extracted ${extracted.length} biomarkers. Review and confirm.`;
    } catch (e) {
      error = e instanceof Error ? e.message : 'Extraction failed';
    } finally {
      extracting = false;
    }
  }

  function addRow() {
    extracted = [
      ...extracted,
      {
        id: -Date.now(),
        panel_id: panelId!,
        name: '',
        display_name: null,
        value: 0,
        unit: '',
        ref_range_low: null,
        ref_range_high: null,
        flag: null,
      },
    ];
  }

  function removeRow(i: number) {
    extracted = extracted.filter((_, idx) => idx !== i);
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
          name: b.name!,
          display_name: b.display_name ?? undefined,
          value: labValueForSave(b.value),
          unit: b.unit!,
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

<div class="page">
  <PageHeader title="Upload lab results" back={{ href: `${base}/health/labs`, label: 'Labs' }} />

  {#if panelId == null}
    <Card as="div">
      <FileDropZone bind:file>
        <p>Drop or paste a PDF or image of the lab report here, or use the file picker.</p>
        <p class="caption">
          Collection date, lab, specimen and panel type are extracted automatically; you'll review
          them next.
        </p>
      </FileDropZone>

      {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}
      {#if info}<Alert appearance="inline" variant="info" role="status">{info}</Alert>{/if}

      <div class="actions">
        <Button
          variant="primary"
          onclick={doUpload}
          disabled={uploading || !file}
          loading={uploading}
          loadingLabel="Uploading…">Upload + extract</Button
        >
      </div>
    </Card>
  {:else}
    {#if collision}
      <Alert appearance="inline" variant="warn">
        A panel from {collision.lab_name || '—'} on {collision.drawn_at} already exists. This upload is
        saved separately;
        <a href="{base}/health/labs/panel?id={collision.existing_id}">view the existing one</a>
        to decide which to keep.
      </Alert>
    {/if}

    <div class="split">
      <div class="review-table">
        {#if !extracting}
          <div class="metadata">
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
          </div>
        {/if}

        <h2 class="title-section">Extracted biomarkers</h2>

        {#if extracting}
          <div class="loading extracting">
            <Spinner />
            Extracting biomarkers and panel metadata from the source file…
          </div>
        {:else}
          {#if warnings.length > 0}
            <Alert appearance="inline" variant="warn">
              <strong>Heads up:</strong>
              <ul>
                {#each warnings as w}<li>{w}</li>{/each}
              </ul>
            </Alert>
          {/if}

          {#if extracted.length === 0}
            <EmptyState
              >No biomarkers extracted yet. Add rows manually, or retry extraction.</EmptyState
            >
          {:else}
            <div class="table-scroll">
              <table class="table table--dense">
                <thead>
                  <tr>
                    <th>Marker</th><th>Value</th><th>Unit</th><th>Range (low / high)</th><th
                      >Flag</th
                    ><th></th>
                  </tr>
                </thead>
                <tbody>
                  {#each extracted as b, i (b.id)}
                    <tr>
                      <td
                        ><Input
                          dense
                          class="cell-input"
                          aria-label="Marker {i + 1} name"
                          bind:value={b.name}
                          placeholder="Hemoglobin"
                        /></td
                      >
                      <td
                        ><Input
                          type="number"
                          step="any"
                          dense
                          class="cell-input"
                          aria-label="Marker {i + 1} value"
                          bind:value={b.value}
                        /></td
                      >
                      <td
                        ><Input
                          dense
                          class="cell-input"
                          aria-label="Marker {i + 1} unit"
                          bind:value={b.unit}
                          placeholder="g/dL"
                        /></td
                      >
                      <td class="range-pair">
                        <Input
                          type="number"
                          step="any"
                          dense
                          class="cell-input"
                          aria-label="Marker {i + 1} range low"
                          bind:value={b.ref_range_low}
                          placeholder="low"
                        />
                        <Input
                          type="number"
                          step="any"
                          dense
                          class="cell-input"
                          aria-label="Marker {i + 1} range high"
                          bind:value={b.ref_range_high}
                          placeholder="high"
                        />
                      </td>
                      <td>
                        <Select
                          value={b.flag ?? ''}
                          options={flagOptions}
                          onValueChange={(v) => (b.flag = v === '' ? null : v)}
                          ariaLabel="Flag"
                        />
                      </td>
                      <td
                        ><IconButton
                          size="sm"
                          danger
                          label="Remove row {i + 1}"
                          title="Remove row"
                          onclick={() => removeRow(i)}
                          icon={X}
                        /></td
                      >
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          {/if}

          {#if error}<Alert appearance="inline" variant="danger" role="alert">{error}</Alert>{/if}

          <div class="actions">
            <Button onclick={addRow}>+ Add row</Button>
            <Button onclick={doExtract}>Retry extraction</Button>
            <div class="spacer"></div>
            <Button
              variant="primary"
              disabled={saving || extracted.length === 0}
              onclick={confirm}
              loading={saving}>Confirm and save</Button
            >
          </div>
        {/if}
      </div>

      <div class="source">
        <div class="source-header muted">Source preview</div>
        {#if mime?.startsWith('image/')}
          <img src={healthPanelSourceUrl(panelId)} alt="Lab report" />
        {:else}
          <embed src={healthPanelSourceUrl(panelId)} type={mime || 'application/pdf'} />
        {/if}
      </div>
    </div>
  {/if}
</div>

<style>
  .page {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
  }
  h2 {
    margin: 0 0 var(--space-2);
  }
  .metadata {
    display: grid;
    grid-template-columns: auto 1fr 1fr auto;
    gap: var(--space-2) var(--space-3);
    margin-bottom: var(--space-3);
    padding-bottom: var(--space-3);
    border-bottom: 1px solid var(--border-subtle);
  }
  .actions {
    display: flex;
    gap: var(--space-2);
    align-items: center;
    margin-top: var(--space-3);
  }
  .actions .spacer {
    flex: 1;
  }
  .extracting {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: var(--space-2);
  }
  .split {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: var(--space-4);
  }
  @media (max-width: 1023px) {
    .split {
      grid-template-columns: 1fr;
    }
  }
  .range-pair {
    display: flex;
    gap: var(--space-1);
  }
  /* Placement only: the cell editors are `Input dense`. */
  .review-table :global(.cell-input) {
    max-width: 9rem;
  }
  .range-pair :global(.cell-input) {
    max-width: 5rem;
  }
  .source {
    background: var(--surface-card);
    border: 1px solid var(--border-default);
    border-radius: var(--radius-card);
    padding: var(--space-3);
  }
  .source-header {
    font-size: var(--text-sm);
    margin-bottom: var(--space-2);
  }
  .source img {
    width: 100%;
    height: auto;
  }
  .source embed {
    width: 100%;
    height: 600px;
  }
</style>
