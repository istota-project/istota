<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    Alert,
    Button,
    Card,
    ConfirmDialog,
    Field,
    FileDropZone,
    KebabMenu,
    Select,
    Spinner,
    Timestamp,
  } from '@minot/ui';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    ApiError,
    commitTransactionImport,
    getAccounts,
    getImportAccounts,
    getLedgerSettings,
    getRecentTransactionImports,
    getTransactionImport,
    retryTransactionImport,
    stageTransactionImport,
    undoTransactionImport,
    type BookingResult,
    type ImportBatch,
    type ImportAccount,
    type ImportCommitResult,
    type ImportPreview as ImportPreviewData,
    type LedgerSettingsRow,
  } from '$lib/money/api';
  import { IMPORT_SOURCES } from '$lib/money/importSources';
  import {
    balanceSheetAccounts,
    householdLedger,
    otherLedgerNames,
  } from '$lib/money/importAccounts';
  import {
    batchKindLabel,
    batchSummary,
    canUndo,
    classifierLine,
    classifierOpen,
    commitSummary,
  } from '$lib/money/importProgress';
  import ImportPreview from '$lib/components/money/ImportPreview.svelte';
  import UnmappedAccountCard from '$lib/components/money/UnmappedAccountCard.svelte';

  /**
   * Import a transaction export: drop the file, read the preview, map any
   * account the export names for the first time, then commit.
   *
   * The commit's answer is final for the import: every row is booked, or held
   * for a stated reason, by the time it returns. When the classifier was
   * queued a muted line follows it, read every two seconds until it is done;
   * nothing about the import waits on it and the user can leave at any time.
   */

  const NOTICE = { key: 'money:transaction-import' };
  const POLL_MS = 2000;

  let file = $state<File | null>(null);
  let staging = $state(false);
  let stageError = $state('');
  let source = $state(IMPORT_SOURCES[0].value);

  let batch = $state<ImportBatch | null>(null);
  let preview = $state<ImportPreviewData | null>(null);
  let result = $state<ImportCommitResult | null>(null);
  let committing = $state(false);
  let commitRefusal = $state('');
  let retrying = $state(false);
  let now = $state(Date.now());

  let ledgers: LedgerSettingsRow[] = $state([]);
  let accountOptions: string[] = $state([]);
  let importAccounts: ImportAccount[] = $state([]);

  const household = $derived(householdLedger(ledgers));
  const otherLedgers = $derived(otherLedgerNames(ledgers, household));

  onMount(async () => {
    void loadRecent();
    void loadImportAccounts();
    try {
      ledgers = (await getLedgerSettings()).ledgers;
    } catch {
      ledgers = [];
    }
    if (!household) return;
    try {
      accountOptions = balanceSheetAccounts((await getAccounts({ ledger: household })).accounts);
    } catch {
      accountOptions = [];
    }
  });

  async function loadImportAccounts() {
    try {
      importAccounts = (await getImportAccounts()).import_accounts;
    } catch {
      // The mapping card offers no Replaces without them.
      importAccounts = [];
    }
  }

  // ----- recent imports -----

  const RECENT_LIMIT = 10;
  let recent: ImportBatch[] = $state([]);
  let recentError = $state('');
  let undoing: ImportBatch | null = $state(null);

  async function loadRecent() {
    try {
      recent = (await getRecentTransactionImports({ limit: RECENT_LIMIT })).batches;
      recentError = '';
    } catch (e) {
      recentError = e instanceof Error ? e.message : 'Could not read the recent imports';
    }
  }

  // ----- staging -----

  async function stage(picked: File, opts?: { source?: string }) {
    staging = true;
    stageError = '';
    try {
      const resp = await stageTransactionImport(picked, opts);
      batch = resp.batch;
      preview = resp.preview;
      result = null;
      commitRefusal = '';
    } catch (e) {
      if (e instanceof ApiError && e.status === 400) {
        stageError = e.message;
        return;
      }
      file = null;
      notifyError(e instanceof Error ? e.message : 'Could not read the file', NOTICE);
    } finally {
      staging = false;
    }
  }

  $effect(() => {
    if (file && !staging && !batch && !stageError) void stage(file);
  });

  function retryWithSource() {
    if (file) void stage(file, { source });
  }

  async function reloadPreview() {
    if (!batch) return;
    try {
      const resp = await getTransactionImport(batch.id);
      batch = resp.batch;
      preview = resp.preview;
      commitRefusal = '';
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not read the preview again', NOTICE);
    }
  }

  async function mapped() {
    await Promise.all([reloadPreview(), loadImportAccounts()]);
  }

  function reset() {
    stopPolling();
    if (result) void loadRecent();
    file = null;
    batch = null;
    preview = null;
    result = null;
    stageError = '';
    commitRefusal = '';
  }

  async function cancelStaged() {
    const staged = batch;
    reset();
    if (!staged) return;
    try {
      await undoTransactionImport(staged.id);
    } catch {
      // A staged batch nobody commits is swept after a day anyway.
    }
  }

  // ----- commit -----

  const newRows = $derived(preview ? preview.counts.new + preview.counts.possible_duplicate : 0);
  const unmapped = $derived(preview?.unmapped_accounts ?? []);

  async function commit() {
    if (!batch) return;
    committing = true;
    commitRefusal = '';
    try {
      const resp = await commitTransactionImport(batch.id);
      batch = resp.batch;
      result = resp.result;
      preview = null;
      now = Date.now();
      if (resp.classifier_queued || classifierOpen(resp.batch.model_state)) {
        schedulePoll(resp.batch.id);
      }
    } catch (e) {
      if (
        e instanceof ApiError &&
        e.status === 409 &&
        Array.isArray(e.payload?.unmapped_accounts)
      ) {
        const names = e.payload.unmapped_accounts.join(', ');
        await reloadPreview();
        commitRefusal = `Map these accounts first: ${names}.`;
        return;
      }
      notifyError(e instanceof Error ? e.message : 'The import failed', NOTICE);
    } finally {
      committing = false;
    }
  }

  const booking: BookingResult | null = $derived(result?.booking ?? null);
  const failedLedgers = $derived(Object.entries(booking?.failed ?? {}));

  async function retryBooking() {
    if (!batch) return;
    retrying = true;
    try {
      const resp = await retryTransactionImport(batch.id);
      batch = resp.batch;
      if (result) result = { ...result, booking: resp.booking };
      if (Object.keys(resp.booking.failed).length === 0) {
        notifySuccess('Every ledger took its entries', NOTICE);
      }
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Retry failed', NOTICE);
    } finally {
      retrying = false;
    }
  }

  // ----- the classifier line -----

  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;

  function stopPolling() {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = null;
  }

  function schedulePoll(batchId: number) {
    stopPolling();
    pollTimer = setTimeout(() => void pollOnce(batchId), POLL_MS);
  }

  async function pollOnce(batchId: number) {
    pollTimer = null;
    try {
      const resp = await getTransactionImport(batchId);
      if (destroyed || batch?.id !== batchId) return;
      batch = resp.batch;
    } catch {
      // A missed read keeps the last line; the next one tries again.
    }
    if (destroyed || batch?.id !== batchId) return;
    now = Date.now();
    if (classifierOpen(batch.model_state)) schedulePoll(batchId);
  }

  onDestroy(() => {
    destroyed = true;
    stopPolling();
  });

  const modelLine = $derived(batch && result ? classifierLine(batch, now) : null);

  // ----- undo -----

  let confirmUndo = $state(false);

  function askUndo(target: ImportBatch) {
    undoing = target;
    confirmUndo = true;
  }

  async function undo() {
    if (!undoing) return;
    const target = undoing;
    const resp = await undoTransactionImport(target.id);
    const kept = resp.result.kept.length;
    notifySuccess(
      `Removed ${resp.result.deleted} imported ${resp.result.deleted === 1 ? 'transaction' : 'transactions'}`,
      NOTICE,
    );
    if (kept > 0) {
      notifyWarning(
        `Kept ${kept} you reclassified or edited in a ledger; change those in Review or the ledger.`,
        { key: 'money:transaction-import-kept' },
      );
    }
    undoing = null;
    // From the Imported card, reset reads the list again; from the list, read it here.
    if (batch?.id === target.id) reset();
    else await loadRecent();
  }
</script>

<div class="import-frame">
  {#if !result}
    <Card variant="flat" padding="sm">
      <FileDropZone bind:file accept=".csv,text/csv" disabled={staging || !!batch} onClear={reset}>
        {#if staging}
          Reading the file…
        {:else}
          Drop a Fidelity Full View transactions export here, or pick a file.
          <span class="hint"
            >Nothing is booked until you import. A file imported before stores nothing twice.</span
          >
        {/if}
      </FileDropZone>
      {#if stageError}
        <Alert appearance="inline" variant="danger">{stageError}</Alert>
        <div class="hstack wrap control-row source-row">
          <Field label="Source" layout="compact">
            <Select bind:value={source} options={IMPORT_SOURCES.slice(0, 1)} size="md" />
          </Field>
          <Button variant="secondary" onclick={retryWithSource}>Read it as this source</Button>
          <Button variant="secondary" onclick={reset}>Choose another file</Button>
        </div>
      {/if}
    </Card>
  {/if}

  {#if preview && batch}
    <div class="vstack">
      <p class="title-section summary">
        {batch.source_label}{preview.title ? `, ${preview.title}` : ''} · {preview.counts.rows}
        {preview.counts.rows === 1 ? 'row' : 'rows'}
      </p>
      <ImportPreview {preview} />

      {#if unmapped.length > 0}
        <div class="vstack">
          <h2 class="title-section">New accounts</h2>
          <p class="caption note">
            Each account this export names for the first time needs to know what its rows book
            against. The preview reads again once you save one.
          </p>
          {#each unmapped as account (account.source_account)}
            <UnmappedAccountCard
              {account}
              source={batch.source}
              {household}
              {otherLedgers}
              {accountOptions}
              {importAccounts}
              onMapped={mapped}
            />
          {/each}
        </div>
      {/if}

      {#if commitRefusal}
        <Alert appearance="inline" variant="warn">{commitRefusal}</Alert>
      {/if}
      <div class="form-actions">
        <Button variant="secondary" onclick={cancelStaged} disabled={committing}>Cancel</Button>
        <Button
          variant="primary"
          onclick={commit}
          loading={committing}
          loadingLabel="Importing…"
          disabled={unmapped.length > 0 || newRows === 0}
        >
          Import {newRows}
          {newRows === 1 ? 'transaction' : 'transactions'}
        </Button>
      </div>
    </div>
  {/if}

  {#if !batch && !staging}
    <Card title="Recent imports" variant="flat" padding="sm">
      {#if recentError}
        <Alert appearance="inline" variant="danger">{recentError}</Alert>
      {:else if recent.length === 0}
        <p class="caption note">Nothing imported yet.</p>
      {:else}
        <ul class="divided-list">
          {#each recent as item (item.id)}
            <li class="recent-row">
              <div class="recent-main">
                <span class="title-card truncate">{item.filename || item.source_label}</span>
                <span class="caption">
                  {batchKindLabel(item)} ·
                  <Timestamp value={item.committed_at ?? item.created_at} format="datetime" /> ·
                  {batchSummary(item)}
                </span>
              </div>
              {#if canUndo(item)}
                <KebabMenu
                  ariaLabel="More for {item.filename || item.source_label}"
                  items={[{ label: 'Undo import', danger: true, onSelect: () => askUndo(item) }]}
                />
              {/if}
            </li>
          {/each}
        </ul>
        {#if recent.some((item) => item.kind !== 'file')}
          <p class="caption note">
            A Monarch sync or backfill cannot be undone: the next sync would store the same
            transactions again. Remove a transaction in Review instead.
          </p>
        {/if}
      {/if}
    </Card>
  {/if}

  {#if result && batch}
    <Card title="Imported" variant="flat" padding="sm">
      <p class="title-section summary">{commitSummary(result)}</p>
      {#if modelLine}
        <p class="caption model-line" role="status">
          {#if classifierOpen(batch.model_state)}<Spinner size="sm" />{/if}
          {modelLine}
        </p>
      {/if}
      {#if failedLedgers.length > 0}
        <Alert variant="danger" title="A ledger refused its entries">
          <p class="note">
            These ledgers were left as they were. The transactions are stored, and Retry booking
            writes them again once the ledger is fixed.
          </p>
          {#each failedLedgers as [ledger, errors] (ledger)}
            <p class="note"><strong>{ledger}</strong></p>
            <ul class="list-reset">
              {#each errors as line, i (i)}<li class="mono">{line}</li>{/each}
            </ul>
          {/each}
          {#snippet actions()}
            <Button variant="secondary" size="sm" onclick={retryBooking} loading={retrying}
              >Retry booking</Button
            >
          {/snippet}
        </Alert>
      {/if}
      {#if booking && booking.warnings.length > 0}
        <Alert appearance="inline" variant="warn">
          <ul class="list-reset">
            {#each booking.warnings as warning, i (i)}<li>{warning}</li>{/each}
          </ul>
        </Alert>
      {/if}
      {#snippet footer()}
        <Button variant="danger" size="sm" onclick={() => batch && askUndo(batch)}
          >Undo import</Button
        >
        <Button variant="secondary" size="sm" onclick={reset}>Import another file</Button>
        <Button variant="primary" size="sm" href="{base}/money/transactions"
          >Go to transactions</Button
        >
      {/snippet}
    </Card>
  {/if}
</div>

<ConfirmDialog
  bind:open={confirmUndo}
  title="Undo import"
  message="Are you sure you want to undo this import? Its entries are removed from every ledger and its transactions from the store. Transactions you reclassified, or whose entries you edited in a ledger, are kept."
  confirmLabel="Undo import"
  confirmVariant="danger"
  onConfirm={undo}
/>

<style>
  .import-frame {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    width: min(1100px, 100%);
    margin-inline: auto;
    padding: var(--space-4) var(--space-3);
  }

  .summary,
  .note {
    margin: 0;
  }

  .recent-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .recent-main {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }

  .source-row {
    margin-top: var(--space-2);
  }

  .model-line {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-1) 0 0;
  }
</style>
