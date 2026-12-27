<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { X } from '@lucide/svelte';
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';
  import {
    bulkInsertImmunizations,
    extractImmunizations,
    listImmunizationRefs,
    parseImmunizations,
    type ImmunizationRef,
    type ParsedImmunization,
  } from '$lib/api';
  import {
    Badge,
    Button,
    Card,
    IconButton,
    Input,
    Select,
    TextArea,
    ToggleGroup,
    type DataTableColumn,
    type SelectOption,
  } from '@minot/ui';
  import EditTable from '$lib/components/health/EditTable.svelte';
  import ImportPage from '$lib/components/health/ImportPage.svelte';
  import { confidenceLabel, confidenceVariant } from '$lib/health/status';

  type Mode = 'file' | 'paste';
  /** A read row, with an id of this page's own to key it by. */
  type Row = ParsedImmunization & { id: number };
  let mode: Mode = $state('file');

  // File path
  let file: File | null = $state(null);
  // The kept upload from /extract, threaded into /bulk so every imported
  // row carries the card that proves it. Null on the paste-text path.
  let documentId: number | null = $state(null);
  let extracting = $state(false);

  // Paste path
  let raw = $state('');
  let parsing = $state(false);

  // Shared state
  let importing = $state(false);
  let error = $state('');
  let warnings: string[] = $state([]);
  let parsed: Row[] = $state([]);
  let refs: ImmunizationRef[] = $state([]);

  const nameOptions: SelectOption[] = $derived([
    { value: 'Unknown', label: 'Unknown — leave as note' },
    ...refs.map((r) => ({ value: r.name, label: r.display_name })),
  ]);

  onMount(async () => {
    try {
      const r = await listImmunizationRefs();
      refs = r.refs;
    } catch {
      // non-fatal
    }
  });

  function take(rows: ParsedImmunization[], nothing: string) {
    parsed = rows.map((row, id) => ({ ...row, id }));
    if (rows.length === 0) error = nothing;
  }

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
      const out = await extractImmunizations(file, unmounted.signal);
      documentId = out.document_id;
      warnings = out.warnings || [];
      take(out.rows, 'No immunizations were found in this file.');
    } catch (e) {
      error = e instanceof Error ? e.message : 'Extraction failed';
    } finally {
      extracting = false;
    }
  }

  async function doParse() {
    error = '';
    warnings = [];
    parsing = true;
    documentId = null;
    try {
      const out = await parseImmunizations(raw);
      take(out.rows, 'No immunizations were found in this text.');
    } catch (e) {
      error = e instanceof Error ? e.message : 'Failed to parse';
    } finally {
      parsing = false;
    }
  }

  async function doImport() {
    error = '';
    const missing = parsed.filter((r) => !r.date_given);
    if (missing.length > 0) {
      error = `${missing.length === 1 ? 'One row needs' : `${missing.length} rows need`} a date. Fill it in or remove the row.`;
      return;
    }
    importing = true;
    try {
      const out = await bulkInsertImmunizations(
        parsed.map(({ id: _id, ...row }) => row),
        documentId,
      );
      if (out.status === 'ok') {
        await goto(`${base}/health/immunizations`);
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

  function switchMode(m: Mode) {
    mode = m;
    startOver();
  }

  const rowName = (row: Row) => row.product_name || row.name;

  const columns: DataTableColumn<Row>[] = [
    {
      key: 'name',
      label: 'Vaccine',
      value: (r) => r.name,
      primary: true,
      cardLabel: true,
    },
    {
      key: 'date',
      label: 'Date',
      value: (r) => r.date_given,
      width: '10rem',
      cardLabel: true,
      class: 'half',
    },
    {
      key: 'product',
      label: 'Product',
      value: (r) => r.product_name,
      width: '30%',
      cardLabel: true,
      class: 'half',
    },
    { key: 'confidence', label: 'Reading', value: (r) => r.confidence, width: '9rem' },
    {
      key: 'remove',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet cell(row: Row, col: DataTableColumn<Row>)}
  {#if col.key === 'name'}
    <Select
      value={row.name}
      options={nameOptions}
      onValueChange={(v) => (row.name = v)}
      ariaLabel="Vaccine of {rowName(row)}"
      fullWidth
    />
    {#if row.source_line}<p class="caption line">{row.source_line}</p>{/if}
  {:else if col.key === 'date'}
    <Input
      type="date"
      aria-label="Date of {rowName(row)}"
      aria-invalid={!row.date_given}
      bind:value={row.date_given}
    />
  {:else if col.key === 'product'}
    <Input
      aria-label="Product of {rowName(row)}"
      value={row.product_name || ''}
      oninput={(e) => (row.product_name = e.currentTarget.value || null)}
    />
  {:else if col.key === 'confidence'}
    {@const label = confidenceLabel(row.confidence)}
    {#if label}<Badge size="sm" variant={confidenceVariant(row.confidence)}>{label}</Badge>{/if}
  {:else}
    <IconButton
      touchTarget
      size="sm"
      danger
      label="Remove {rowName(row)}"
      onclick={() => (parsed = parsed.filter((r) => r.id !== row.id))}
      icon={X}
    />
  {/if}
{/snippet}

{#snippet pasted()}
  <TextArea
    monospace
    rows={5}
    aria-label="Immunization list to import"
    bind:value={raw}
    disabled={parsing}
    placeholder={'Influenza (Given 11/28/2025)\nTdap (Given 12/1/2016)'}
  />
{/snippet}

<ImportPage
  title="Import immunizations"
  back={{ href: `${base}/health/immunizations`, label: 'Immunizations' }}
  about={mode === 'file'
    ? 'A vaccine card or a list from a clinic. The vaccines and dates are read from it, and you check them before anything is saved.'
    : 'A vaccine list copied from a patient portal, one per line. You check the vaccines and dates before anything is saved.'}
  bind:file
  reviewing={parsed.length > 0}
  reading={extracting ? 'Reading the list…' : parsing ? 'Reading the text…' : undefined}
  ready={mode === 'file' ? !!file : !!raw.trim()}
  readLabel={mode === 'file' ? 'Read file' : 'Read text'}
  onread={mode === 'file' ? doExtract : doParse}
  onclear={startOver}
  instead={mode === 'paste' ? pasted : undefined}
  {error}
  {warnings}
>
  {#snippet choices()}
    <ToggleGroup
      label="Import from"
      value={mode}
      disabled={extracting || parsing}
      onValueChange={(m) => switchMode(m as Mode)}
      options={[
        { value: 'file', label: 'File' },
        { value: 'paste', label: 'Pasted text' },
      ]}
    />
  {/snippet}
  <Card
    title="Immunizations ({parsed.length})"
    description={documentId !== null && file
      ? `${file.name} is kept and attached to each one.`
      : 'Check each one before it is saved.'}
  >
    <EditTable
      rows={parsed}
      {columns}
      {cell}
      label="Immunizations to import"
      rowKey={(r) => r.id}
      rowTone={(r) => (r.name === 'Unknown' || !r.date_given ? 'warn' : null)}
      rowToneLabel={(r) => (r.date_given ? 'Vaccine not recognised' : 'Needs a date')}
    />
  </Card>
  {#snippet actions()}
    <Button disabled={importing} onclick={startOver}>Back</Button>
    <Button variant="primary" loading={importing} loadingLabel="Importing…" onclick={doImport}
      >Import {parsed.length} immunization{parsed.length === 1 ? '' : 's'}</Button
    >
  {/snippet}
</ImportPage>

<style>
  .line {
    margin: var(--space-1) 0 0;
    overflow-wrap: anywhere;
  }
</style>
