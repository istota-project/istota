<script lang="ts">
  import { onDestroy } from 'svelte';
  import { goto } from '$app/navigation';
  import { Plus, X } from '@lucide/svelte';
  import { base } from '$app/paths';
  import {
    bulkInsertEncounters,
    extractEncounters,
    type ParsedDiagnosis,
    type ParsedEncounter,
  } from '$lib/api';
  import {
    Badge,
    Button,
    Card,
    Field,
    FormGrid,
    IconButton,
    Input,
    Select,
    TextArea,
    type DataTableColumn,
    type SelectOption,
  } from '@minot/ui';
  import EditTable from '$lib/components/health/EditTable.svelte';
  import ImportPage from '$lib/components/health/ImportPage.svelte';
  import { encounterTypeOptions, humanize } from '$lib/health/encounters';
  import { confidenceLabel, confidenceVariant } from '$lib/health/status';

  /** Read rows, with ids of this page's own to key them by. */
  type Condition = ParsedDiagnosis & { id: number };
  type Row = Omit<ParsedEncounter, 'diagnoses'> & { id: number; diagnoses: Condition[] };

  const options = (values: string[]): SelectOption[] =>
    values.map((value) => ({ value, label: humanize(value) }));
  const statusOptions = options(['active', 'chronic', 'resolved']);
  const severityOptions = [{ value: '', label: '—' }, ...options(['mild', 'moderate', 'severe'])];

  let file: File | null = $state(null);
  // The kept upload from /extract, threaded into /bulk so it is linked to
  // every encounter and diagnosis the import creates.
  let documentId: number | null = $state(null);
  let extracting = $state(false);
  let importing = $state(false);
  let error = $state('');
  let warnings: string[] = $state([]);
  let nextId = 1;
  let parsed: Row[] = $state([]);

  // Leaving ends the wait; the daemon still finishes the extraction.
  const unmounted = new AbortController();
  onDestroy(() => unmounted.abort());

  async function doExtract() {
    if (!file) return;
    error = '';
    warnings = [];
    parsed = [];
    documentId = null;
    extracting = true;
    try {
      const out = await extractEncounters(file, unmounted.signal);
      documentId = out.document_id;
      parsed = out.rows.map((row) => ({
        ...row,
        id: nextId++,
        diagnoses: row.diagnoses.map((d) => ({ ...d, id: nextId++ })),
      }));
      if (parsed.length === 0) error = 'No encounter was found in this file.';
      warnings = out.warnings || [];
    } catch (e) {
      error = e instanceof Error ? e.message : 'Extraction failed';
    } finally {
      extracting = false;
    }
  }

  async function doImport() {
    error = '';
    const missing = parsed.filter((r) => !r.encounter_date);
    if (missing.length > 0) {
      error = `${missing.length === 1 ? 'One encounter needs' : `${missing.length} encounters need`} a date. Fill it in or remove the encounter.`;
      return;
    }
    importing = true;
    try {
      const out = await bulkInsertEncounters(
        parsed.map(({ id: _id, diagnoses, ...row }) => ({
          ...row,
          diagnoses: diagnoses.map(({ id: _d, ...d }) => d),
        })),
        documentId,
      );
      if (out.status === 'ok') {
        await goto(`${base}/health/history`);
      }
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to import';
    } finally {
      importing = false;
    }
  }

  // The file stays picked, so going back is not starting over.
  function startOver() {
    parsed = [];
    warnings = [];
    error = '';
    documentId = null;
  }

  function addCondition(row: Row) {
    row.diagnoses.push({ id: nextId++, name: '', icd10: null, status: 'active', severity: null });
  }

  function removeCondition(condition: Condition) {
    for (const row of parsed) row.diagnoses = row.diagnoses.filter((d) => d.id !== condition.id);
  }

  const TEXTS = [
    ['provider', 'Provider'],
    ['facility', 'Facility'],
    ['specialty', 'Specialty'],
    ['reason', 'Reason'],
  ] as const;

  const columns: DataTableColumn<Condition>[] = [
    {
      key: 'name',
      label: 'Condition',
      value: (d) => d.name,
      primary: true,
      grow: true,
      cardLabel: true,
    },
    { key: 'icd10', label: 'ICD-10', value: (d) => d.icd10, width: '7rem', cardLabel: true },
    {
      key: 'status',
      label: 'Status',
      value: (d) => d.status,
      width: '9rem',
      cardLabel: true,
      class: 'half',
    },
    {
      key: 'severity',
      label: 'Severity',
      value: (d) => d.severity,
      width: '9rem',
      cardLabel: true,
      class: 'half',
    },
    {
      key: 'remove',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet cell(d: Condition, col: DataTableColumn<Condition>)}
  {@const name = d.name || 'new condition'}
  {#if col.key === 'name'}
    <Input aria-label="Condition name" bind:value={d.name} />
  {:else if col.key === 'icd10'}
    <Input
      aria-label="ICD-10 code of {name}"
      value={d.icd10 || ''}
      oninput={(e) => (d.icd10 = e.currentTarget.value || null)}
    />
  {:else if col.key === 'status'}
    <Select
      value={d.status}
      options={statusOptions}
      onValueChange={(v) => (d.status = v as ParsedDiagnosis['status'])}
      ariaLabel="Status of {name}"
      fullWidth
    />
  {:else if col.key === 'severity'}
    <Select
      value={d.severity || ''}
      options={severityOptions}
      onValueChange={(v) => (d.severity = (v || null) as ParsedDiagnosis['severity'])}
      ariaLabel="Severity of {name}"
      fullWidth
    />
  {:else}
    <IconButton
      touchTarget
      size="sm"
      danger
      label="Remove {name}"
      onclick={() => removeCondition(d)}
      icon={X}
    />
  {/if}
{/snippet}

<ImportPage
  title="Import encounter"
  back={{ href: `${base}/health/history`, label: 'Medical history' }}
  about="An after-visit summary, a discharge note or a referral letter. The visit and its diagnoses are read from it, and you check them before anything is saved."
  bind:file
  reviewing={parsed.length > 0}
  reading={extracting ? 'Reading the paperwork…' : undefined}
  onread={doExtract}
  onclear={startOver}
  {error}
  {warnings}
>
  {#each parsed as row, i (row.id)}
    <Card
      title={parsed.length > 1 ? `Encounter ${i + 1} of ${parsed.length}` : 'Encounter'}
      description={documentId !== null && file
        ? `${file.name} is kept and attached to it.`
        : 'Check it before it is saved.'}
    >
      {#snippet status()}
        {@const label = confidenceLabel(row.confidence)}
        {#if label}<Badge size="sm" variant={confidenceVariant(row.confidence)}>{label}</Badge>{/if}
      {/snippet}
      {#snippet actions()}
        {#if parsed.length > 1}
          <Button onclick={() => (parsed = parsed.filter((r) => r.id !== row.id))}>Remove</Button>
        {/if}
      {/snippet}
      <FormGrid>
        <Field label="Date">
          <Input type="date" bind:value={row.encounter_date} aria-invalid={!row.encounter_date} />
        </Field>
        <Field label="Type">
          <Select
            value={row.encounter_type}
            options={encounterTypeOptions([row.encounter_type])}
            onValueChange={(v) => (row.encounter_type = v)}
            ariaLabel="Type"
            fullWidth
          />
        </Field>
        {#each TEXTS as [key, label] (key)}
          <Field {label}>
            <Input
              value={row[key] || ''}
              oninput={(e) => (row[key] = e.currentTarget.value || null)}
            />
          </Field>
        {/each}
      </FormGrid>
      <Field label="Notes">
        <TextArea
          rows={3}
          value={row.notes || ''}
          oninput={(e) => (row.notes = e.currentTarget.value || null)}
        />
      </Field>
    </Card>
    <Card
      title="Conditions ({row.diagnoses.length})"
      description={parsed.length > 1
        ? `Diagnosed at encounter ${i + 1}.`
        : 'Diagnosed at this encounter.'}
    >
      <EditTable
        rows={row.diagnoses}
        {columns}
        {cell}
        label="Conditions"
        empty="None were read."
        rowKey={(d) => d.id}
      />
      <div><Button icon={Plus} onclick={() => addCondition(row)}>Add condition</Button></div>
    </Card>
  {/each}
  {#snippet actions()}
    <Button disabled={importing} onclick={startOver}>Back</Button>
    <Button variant="primary" loading={importing} loadingLabel="Importing…" onclick={doImport}
      >Import {parsed.length === 1 ? 'encounter' : `${parsed.length} encounters`}</Button
    >
  {/snippet}
</ImportPage>
