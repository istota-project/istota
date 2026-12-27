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
    PageHeader,
    Select,
    Spinner,
    Steps,
    Timestamp,
    type StepItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { notifyError, notifySuccess, notifyWarning } from '@minot/ui/stores/notices';
  import {
    ApiError,
    cancelConversion,
    commitTransactionImport,
    discardTransactionImport,
    getConversion,
    getAccounts,
    getImportAccounts,
    getLedgerSettings,
    getRecentTransactionImports,
    getTransactionImport,
    isConversionAnswer,
    retryTransactionImport,
    stageConversion,
    stageTransactionImport,
    undoTransactionImport,
    type BookingResult,
    type Conversion,
    type ImportBatch,
    type ImportAccount,
    type ImportCommitResult,
    type ImportPreview as ImportPreviewData,
    type LedgerSettingsRow,
    type StageConversionInput,
    type StagedImport,
  } from '$lib/money/api';
  import { conversionOpen } from '$lib/money/statementConversion';
  import { waitForAnswer } from '$lib/waitForAnswer';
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
    convertedFrom,
    classifierOpen,
    commitSummary,
    waitingSummary,
  } from '$lib/money/importProgress';
  import ImportPreview from '$lib/components/money/ImportPreview.svelte';
  import UnmappedAccountCard from '$lib/components/money/UnmappedAccountCard.svelte';
  import ConversionCard from '$lib/components/money/ConversionCard.svelte';

  /**
   * Import a transaction export: drop the file, read the preview, map any
   * account the export names for the first time, then commit.
   *
   * A statement no store source reads comes back as a conversion: done at
   * once (OFX, a CSV or XLSX file with a saved layout), or read by the
   * daemon's model, which this page follows every two seconds. A done one
   * shows what was found and asks for the account and the sign before
   * Continue stages it into the same preview.
   *
   * The commit's answer is final for the import: every row is booked, or held
   * for a stated reason, by the time it returns. When the classifier was
   * queued a muted line follows it, read every two seconds until it is done;
   * nothing about the import waits on it and the user can leave at any time.
   */

  const NOTICE = { key: 'money:transaction-import' };
  const POLL_MS = 2000;
  const ACCEPT = [
    '.csv',
    '.tsv',
    '.txt',
    '.ofx',
    '.qfx',
    '.pdf',
    '.xlsx',
    'text/csv',
    'text/tab-separated-values',
    'text/plain',
    'application/x-ofx',
    'application/vnd.intu.qfx',
    'application/pdf',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  ].join(',');

  let file = $state<File | null>(null);
  let staging = $state(false);
  let stageError = $state('');
  // A file no source recognised (400) may still be one when named; a refusal to convert is not.
  let offerSource = $state(false);
  let source = $state(IMPORT_SOURCES[0].value);

  let conversion = $state<Conversion | null>(null);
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
  let waiting: ImportBatch[] = $state([]);
  let recentError = $state('');
  let undoing: ImportBatch | null = $state(null);

  async function loadRecent() {
    try {
      const resp = await getRecentTransactionImports({ limit: RECENT_LIMIT });
      recent = resp.batches;
      waiting = resp.waiting ?? [];
      now = Date.now();
      recentError = '';
    } catch (e) {
      recentError = e instanceof Error ? e.message : 'Could not read the recent imports';
    }
  }

  // ----- previewed and not imported yet -----

  let opening: number | null = $state(null);
  // The preview on screen came from the waiting list, not from a file picked here.
  let continued = $state(false);
  const discarding = createConfirm<ImportBatch>();

  async function continueWaiting(item: ImportBatch) {
    // A refused file still picked gives way; one dropped after this keeps the page.
    if (file) reset();
    opening = item.id;
    try {
      const resp = await getTransactionImport(item.id);
      // A file dropped meanwhile has the page.
      if (destroyed || file || batch) return;
      if (!resp.preview) {
        notifyWarning('That import was already committed.', NOTICE);
        await loadRecent();
        return;
      }
      showStaged({ ...resp, batch_id: item.id, preview: resp.preview });
      continued = true;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        notifyWarning('That import is no longer waiting. Upload the file again.', NOTICE);
        await loadRecent();
        return;
      }
      notifyError(e instanceof Error ? e.message : 'Could not open the preview', NOTICE);
    } finally {
      opening = null;
    }
  }

  async function discardWaiting() {
    if (!discarding.target) return;
    await discard(discarding.target.id);
    await loadRecent();
  }

  /** Discard a staged import. One already committed or gone elsewhere is only reported. */
  async function discard(batchId: number) {
    try {
      await discardTransactionImport(batchId);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return;
      if (e instanceof ApiError && e.status === 409) {
        notifyWarning('That import was already committed, so it was kept.', NOTICE);
        return;
      }
      throw e;
    }
  }

  // ----- staging -----

  function showStaged(resp: StagedImport) {
    conversion = null;
    batch = resp.batch;
    preview = resp.preview;
    result = null;
    commitRefusal = '';
  }

  async function stage(picked: File, opts?: { source?: string }) {
    staging = true;
    stageError = '';
    try {
      const resp = await stageTransactionImport(picked, opts);
      if (isConversionAnswer(resp)) {
        conversion = resp.conversion;
        if (conversionOpen(resp.conversion)) void followConversion(resp.conversion.id);
      } else {
        showStaged(resp);
      }
    } catch (e) {
      // A file nothing reads (400), one that needs the model while it is off
      // (422) and a full queue (429) are about this file: say so beside it.
      // Only a file that needs the model may be a native export detection missed.
      if (e instanceof ApiError && [400, 422, 429].includes(e.status)) {
        stageError = e.message;
        offerSource = e.payload?.needs_model === true;
        return;
      }
      file = null;
      notifyError(e instanceof Error ? e.message : 'Could not read the file', NOTICE);
    } finally {
      staging = false;
    }
  }

  $effect(() => {
    if (file && !staging && !batch && !conversion && !stageError) void stage(file);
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
    stopWaiting();
    if (result) void loadRecent();
    file = null;
    conversion = null;
    batch = null;
    continued = false;
    preview = null;
    result = null;
    stageError = '';
    commitRefusal = '';
  }

  async function cancelStaged() {
    const staged = batch;
    const keep = continued;
    reset();
    if (!staged) return;
    if (!keep) {
      try {
        await discard(staged.id);
      } catch {
        // It stays in the waiting list, where Discard tries again.
      }
    }
    await loadRecent();
  }

  // ----- a converted statement -----

  async function followConversion(id: number) {
    const signal = nextWait();
    try {
      await waitForAnswer(
        (limits) => getConversion(id, limits),
        (resp) => {
          conversion = resp.conversion;
          return !conversionOpen(resp.conversion) || undefined;
        },
        { pollMs: POLL_MS, signal },
      );
    } catch (e) {
      if (signal.aborted) return;
      reset();
      if (e instanceof ApiError && e.status === 404) {
        notifyWarning('That statement was cancelled elsewhere.', NOTICE);
      } else {
        notifyError(e instanceof Error ? e.message : 'Could not read the statement', NOTICE);
      }
    }
  }

  async function continueConversion(input: StageConversionInput) {
    if (!conversion) return;
    const id = conversion.id;
    try {
      showStaged(await stageConversion(id, input));
    } catch (e) {
      // 422 is about the choices (the account); the card shows it beside them.
      if (e instanceof ApiError && e.status === 422) throw e;
      notifyError(e instanceof Error ? e.message : 'Could not stage the statement', NOTICE);
      try {
        const resp = await getConversion(id);
        if (conversion?.id === id) conversion = resp.conversion;
      } catch {
        // The card keeps what it showed.
      }
    }
  }

  async function cancelConversionStep() {
    const target = conversion;
    reset();
    if (!target) return;
    try {
      await cancelConversion(target.id);
    } catch {
      // A conversion nobody stages is swept after a day anyway.
    }
  }

  // Clearing the conversion while the file is still picked uploads it again
  // (the effect above); the failed one is removed beside it.
  async function retryConversion() {
    const target = conversion;
    stopWaiting();
    conversion = null;
    if (!target) return;
    try {
      await cancelConversion(target.id);
    } catch {
      // A failed conversion is swept after a day anyway.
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
        void followClassifier(resp.batch.id);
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

  // ----- waiting: a conversion the daemon is reading, then the classifier line -----

  // One at a time. Neither has a deadline here: the daemon ends both.
  let wait = new AbortController();
  let destroyed = false;

  function stopWaiting() {
    wait.abort();
  }

  function nextWait(): AbortSignal {
    stopWaiting();
    // An upload can finish after the page has gone.
    if (!destroyed) wait = new AbortController();
    return wait.signal;
  }

  async function followClassifier(batchId: number) {
    const signal = nextWait();
    // The line says so when the classifier has not started for a while.
    const tick = () => (now = Date.now());
    try {
      await waitForAnswer(
        (limits) => getTransactionImport(batchId, limits),
        (resp) => {
          tick();
          batch = resp.batch;
          return !classifierOpen(resp.batch.model_state) || undefined;
        },
        { pollMs: POLL_MS, signal, onFailure: tick },
      );
    } catch {
      // A read the server refuses keeps the last line, which only reports.
    }
  }

  onDestroy(() => {
    destroyed = true;
    stopWaiting();
  });

  const modelLine = $derived(batch && result ? classifierLine(batch, now) : null);

  const IMPORT_STEPS: StepItem[] = [
    { id: 'file', label: 'Choose a file' },
    { id: 'statement', label: 'Check the statement' },
    { id: 'review', label: 'Map accounts and preview' },
    { id: 'done', label: 'Imported' },
  ];
  const step = $derived(
    result ? 'done' : batch ? 'review' : conversion?.state === 'done' ? 'statement' : 'file',
  );
  // The statement step is only there for a file that needed converting.
  const steps = $derived(
    conversion || batch?.conversion
      ? IMPORT_STEPS
      : IMPORT_STEPS.filter((s) => s.id !== 'statement'),
  );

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
  <div class="vstack intro">
    <PageHeader
      title="Import transactions"
      description="Bring in a bank or card statement. Nothing is booked until you import, and a file imported before stores nothing twice."
    />
    <Steps {steps} current={step} complete={step === 'done'} ariaLabel="Import steps" />
  </div>

  {#if step === 'file'}
    <Card title="Statement file">
      <FileDropZone
        bind:file
        accept={ACCEPT}
        types="CSV, TSV, XLSX, OFX, QFX or PDF"
        busy={staging ? 'Reading the file…' : undefined}
        disabled={!!batch || !!conversion}
        onClear={conversion ? cancelConversionStep : reset}
      />
      {#if conversion && conversionOpen(conversion)}
        <div class="hstack wrap reading">
          <p class="caption note reading-line" role="status">
            <Spinner size="sm" />
            {conversion.kind === 'pdf'
              ? 'Reading the statement… a PDF can take a minute or two.'
              : 'Reading the statement…'}
          </p>
          <Button variant="secondary" size="sm" onclick={cancelConversionStep}>Cancel</Button>
        </div>
      {:else if conversion && conversion.state === 'failed'}
        <Alert variant="danger" title="This statement could not be read" role="alert">
          <p class="note">{conversion.error || 'Conversion failed'}</p>
          <p class="note caption">
            You can also write the transactions as a standard CSV (date, amount, description,
            account) and import that.
          </p>
          {#snippet actions()}
            <Button variant="secondary" size="sm" onclick={retryConversion}>Try again</Button>
          {/snippet}
        </Alert>
        <div class="form-actions">
          <Button variant="secondary" size="sm" onclick={cancelConversionStep}
            >Choose another file</Button
          >
        </div>
      {/if}
      {#if stageError}
        <Alert appearance="inline" variant="danger">{stageError}</Alert>
        <div class="hstack wrap control-row source-row">
          {#if offerSource}
            <Field label="Source" layout="compact">
              <Select bind:value={source} options={IMPORT_SOURCES.slice(0, 1)} size="md" />
            </Field>
            <Button variant="secondary" onclick={retryWithSource}>Read it as this source</Button>
          {/if}
          <Button variant="secondary" onclick={reset}>Choose another file</Button>
        </div>
      {/if}
    </Card>
  {/if}

  {#if conversion && conversion.state === 'done'}
    {#key conversion.id}
      <ConversionCard
        {conversion}
        {importAccounts}
        onContinue={continueConversion}
        onCancel={cancelConversionStep}
      />
    {/key}
  {/if}

  {#if preview && batch}
    {#if unmapped.length > 0}
      <Card
        title={unmapped.length === 1
          ? 'Map the new account'
          : `Map ${unmapped.length} new accounts`}
        description="Say which ledger account each one books to. Its rows join the preview once you save, and later statements for it are mapped already."
      >
        <div class="vstack mappings">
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
      </Card>
    {/if}

    <Card
      title="Preview"
      description="{batch.conversion
        ? `${batch.filename} · ${convertedFrom(batch.conversion.method)}`
        : `${batch.source_label}${preview.title ? `, ${preview.title}` : ''}`} · {preview.counts
        .rows} {preview.counts.rows === 1 ? 'row' : 'rows'}"
    >
      <div class="vstack">
        <ImportPreview {preview} />
        {#if commitRefusal}
          <Alert appearance="inline" variant="warn">{commitRefusal}</Alert>
        {/if}
      </div>
      {#snippet footer()}
        <Button variant="secondary" size="sm" onclick={cancelStaged} disabled={committing}
          >{continued ? 'Back' : 'Cancel'}</Button
        >
        <Button
          variant="primary"
          size="sm"
          onclick={commit}
          loading={committing}
          loadingLabel="Importing…"
          disabled={unmapped.length > 0 || newRows === 0}
        >
          {unmapped.length > 0
            ? 'Map the new account first'
            : `Import ${newRows} ${newRows === 1 ? 'transaction' : 'transactions'}`}
        </Button>
      {/snippet}
    </Card>
  {/if}

  {#if !batch && !staging && !conversion && waiting.length > 0}
    <Card
      title="Waiting to be imported"
      description="You previewed these files and left before importing them. Discarding one removes only its preview."
    >
      <ul class="divided-list">
        {#each waiting as item (item.id)}
          {@const name = item.filename || item.source_label}
          <li class="recent-row waiting-row">
            <div class="recent-main">
              <span class="title-card truncate">{name}</span>
              <span class="caption">
                {waitingSummary(item)} · previewed
                <Timestamp value={item.created_at} format="datetime" />
                {#if item.expires_at}
                  ·
                  {#if Date.parse(item.expires_at) > now}
                    kept until <Timestamp value={item.expires_at} format="datetime" />
                  {:else}
                    expired, removed at the next daily cleanup
                  {/if}
                {/if}
              </span>
            </div>
            <div class="hstack">
              <Button
                variant="danger"
                size="sm"
                ariaLabel="Discard {name}"
                disabled={opening !== null}
                onclick={() => discarding.ask(item)}>Discard</Button
              >
              <Button
                variant="secondary"
                size="sm"
                ariaLabel="Continue with {name}"
                loading={opening === item.id}
                disabled={opening !== null}
                onclick={() => continueWaiting(item)}>Continue</Button
              >
            </div>
          </li>
        {/each}
      </ul>
    </Card>
  {/if}

  {#if !batch && !staging && !conversion}
    <Card title="Recent imports">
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
                  {#if item.conversion}{convertedFrom(item.conversion.method)} ·{/if}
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
    <Card title="Imported">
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

<ConfirmDialog
  bind:open={discarding.open}
  title="Discard import"
  message="Are you sure you want to discard the preview of {discarding.target?.filename ||
    discarding.target?.source_label ||
    'this file'}? Transactions already imported are kept. To import it later, upload the file again."
  confirmLabel="Discard import"
  confirmVariant="danger"
  onConfirm={discardWaiting}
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

  /* The two buttons take a line of their own where the name would have no room. */
  .waiting-row {
    flex-wrap: wrap;
  }

  .waiting-row .recent-main {
    flex: 1 1 16rem;
  }

  .recent-main {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }

  .intro {
    --vstack-gap: var(--space-3);
    --page-header-gap: 0;
  }

  .mappings {
    --vstack-gap: var(--space-3);
  }

  .source-row {
    margin-top: var(--space-2);
  }

  .reading {
    justify-content: space-between;
    margin-top: var(--space-2);
  }

  .reading-line {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }

  .model-line {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-1) 0 0;
  }
</style>
