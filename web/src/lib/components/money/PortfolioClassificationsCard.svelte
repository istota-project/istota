<script lang="ts">
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { onMount } from 'svelte';
  import {
    Badge,
    Button,
    ConfirmDialog,
    DataTable,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    Select,
    Card,
    LoadState,
    type DataTableColumn,
  } from '@minot/ui';
  import { notifyError, notifyInfo, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    autoClassifyPortfolio,
    deletePortfolioClassification,
    getPortfolioClassifications,
    putPortfolioClassification,
    type PortfolioClassification,
  } from '$lib/money/api';
  import {
    assetClassOptions,
    subClassOptions,
    geographyOptions,
  } from '$lib/money/portfolioOptions';

  // Symbol → asset class / sub-class / geography. Resolved at read time, so an
  // edit here retroactively reclassifies every snapshot. Class, sub-class and
  // geography are picked from the canonical vocabulary (unioned with values
  // already in use, since the columns stay free text in the DB); only the
  // symbol is typed.

  const NOTICE = { key: 'portfolio:classification' };

  let classifications: PortfolioClassification[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  // `undefined` closed, `null` adding, a classification editing it.
  let editing = $state<PortfolioClassification | null | undefined>(undefined);
  let formOpen = $state(false);
  let symbol = $state('');
  let assetClass = $state('');
  let subClass = $state('');
  let geography = $state('');

  const confirmDelete = createConfirm<string>();
  let autoBusy = $state(false);

  const classOptions = $derived(
    toOptions(assetClassOptions(classifications.map((c) => c.asset_class))),
  );
  const geoOptions = $derived(
    withNone(toOptions(geographyOptions(classifications.map((c) => c.geography)))),
  );
  const subOptions = $derived(withNone(toOptions(subClassOptions(assetClass, classifications))));

  function toOptions(values: string[]) {
    return values.map((v) => ({ value: v, label: v }));
  }

  function withNone(options: { value: string; label: string }[]) {
    return [{ value: '', label: '—' }, ...options];
  }

  async function load() {
    try {
      const resp = await getPortfolioClassifications();
      classifications = resp.classifications;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load classifications';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  function openForm(cls: PortfolioClassification | null) {
    editing = cls;
    symbol = cls?.symbol ?? '';
    assetClass = cls?.asset_class ?? '';
    subClass = cls?.sub_class ?? '';
    geography = cls?.geography ?? '';
    formOpen = true;
  }

  // A sub-class belongs to its asset class, so picking a new class drops a
  // sub-class that no longer applies.
  function onClassPicked(next: string) {
    if (subClass && !subClassOptions(next, classifications).includes(subClass)) subClass = '';
  }

  async function save() {
    const name = symbol.trim();
    await putPortfolioClassification(name, {
      asset_class: assetClass,
      sub_class: subClass,
      geography,
    });
    formOpen = false;
    editing = undefined;
    notifySuccess(`Saved ${name.toUpperCase()}`, NOTICE);
    await load();
  }

  async function handleDelete() {
    const symbol = confirmDelete.target;
    confirmDelete.cancel();
    if (!symbol) return;
    try {
      await deletePortfolioClassification(symbol);
      notifySuccess(`Removed ${symbol} — fallback rules apply again`, NOTICE);
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
  }

  // Ticker metadata lookup + description heuristics, server-side; fills in
  // every imported symbol still resolving to Unclassified and never touches
  // an existing row. Rows it writes carry the "auto" badge.
  async function autoClassify() {
    autoBusy = true;
    try {
      const result = await autoClassifyPortfolio();
      if (result.classified.length > 0) {
        notifySuccess(
          `Auto-classified ${result.classified.map((c) => c.symbol).join(', ')}`,
          NOTICE,
        );
      } else if (result.unresolved.length === 0) {
        // Only "nothing to do" when there is genuinely nothing left —
        // otherwise it contradicts the "could not classify" notice below.
        notifyInfo('Nothing to classify — every symbol already resolves', NOTICE);
      }
      if (result.unresolved.length > 0) {
        const why =
          result.lookups_available === false
            ? ' (ticker lookup unavailable — heuristics only)'
            : '';
        notifyInfo(`Could not classify: ${result.unresolved.join(', ')}${why}`, {
          key: 'portfolio:unclassified',
        });
      }
      await load();
    } catch (e) {
      // A run already in flight is an expected outcome of the per-user
      // lock, not a failure — reporting it in red would be wrong.
      if (e instanceof ApiError && e.status === 409) {
        notifyInfo('Auto-classification is already running', NOTICE);
      } else {
        notifyError(e instanceof Error ? e.message : 'Auto-classify failed', NOTICE);
      }
    } finally {
      autoBusy = false;
    }
  }

  function menu(cls: PortfolioClassification) {
    return [
      { label: 'Edit', onSelect: () => openForm(cls) },
      { label: 'Delete', danger: true, onSelect: () => confirmDelete.ask(cls.symbol) },
    ];
  }

  const columns: DataTableColumn<PortfolioClassification>[] = [
    {
      key: 'symbol',
      label: 'Symbol',
      value: (c) => c.symbol,
      width: '10rem',
      sortable: true,
      primary: true,
    },
    { key: 'class', label: 'Asset class', value: (c) => c.asset_class, sortable: true, grow: true },
    { key: 'sub', label: 'Sub-class', value: (c) => c.sub_class, width: '12rem', cardHidden: true },
    {
      key: 'geography',
      label: 'Geography',
      value: (c) => c.geography,
      width: '12rem',
      cardHidden: true,
    },
    {
      key: 'actions',
      label: '',
      value: () => null,
      width: 'var(--table-actions-width)',
      class: 'col-actions',
    },
  ];
</script>

{#snippet cell(cls: PortfolioClassification, col: DataTableColumn<PortfolioClassification>)}
  {#if col.key === 'symbol'}
    <span class="hstack">
      <span class="title-card">{cls.symbol}</span>
      {#if cls.source === 'auto'}<Badge size="sm" variant="info">Auto</Badge>{/if}
    </span>
  {:else if col.key === 'class'}
    {cls.asset_class}<span class="muted card-only"
      >{[cls.sub_class, cls.geography]
        .filter(Boolean)
        .map((part) => ` · ${part}`)
        .join('')}</span
    >
  {:else if col.key === 'actions'}
    <KebabMenu items={menu(cls)} ariaLabel="Actions for {cls.symbol}" />
  {:else}
    <span class="muted">{col.value(cls) || '—'}</span>
  {/if}
{/snippet}

<Card
  title="Symbol classifications ({classifications.length})"
  description="New symbols are classified on import by a ticker lookup and marked Auto. Your edit always wins, and no guess replaces it. Auto-classify fills in anything still unclassified. A change applies to all history."
>
  {#snippet actions()}
    <Button
      variant="secondary"
      size="sm"
      disabled={!loaded || autoBusy}
      loading={autoBusy}
      loadingLabel="Classifying…"
      onclick={autoClassify}
    >
      Auto-classify
    </Button>
    <Button variant="primary" size="sm" disabled={!loaded} onclick={() => openForm(null)}>
      Add symbol
    </Button>
  {/snippet}
  <LoadState
    scope="card"
    loading={!loaded}
    error={loadError}
    onRetry={load}
    empty={classifications.length === 0}
  >
    {#snippet emptyState()}
      <EmptyState size="sm">No classifications yet.</EmptyState>
    {/snippet}
    <DataTable
      {columns}
      rows={classifications}
      {cell}
      rowKey={(c) => c.symbol}
      firstDirection="ascending"
      label="Symbol classifications"
      bleed
      cards
    />
  </LoadState>
</Card>

{#if editing !== undefined}
  <FormModal
    bind:open={formOpen}
    title={editing ? `Edit ${editing.symbol}` : 'Add symbol'}
    width="420px"
    submitLabel={editing ? undefined : 'Add symbol'}
    canSubmit={!!symbol.trim() && !!assetClass}
    onSubmit={save}
    onCancel={() => (editing = undefined)}
  >
    <div class="vstack">
      {#if !editing}
        <Field label="Symbol">
          <Input bind:value={symbol} placeholder="VTI" monospace autocomplete="off" />
        </Field>
      {/if}
      <Field label="Asset class">
        <Select
          bind:value={assetClass}
          options={classOptions}
          placeholder="Choose an asset class"
          fullWidth
          ariaLabel="Asset class"
          onValueChange={onClassPicked}
        />
      </Field>
      <Field label="Sub-class" optional>
        <Select
          bind:value={subClass}
          options={subOptions}
          placeholder="—"
          fullWidth
          ariaLabel="Sub-class"
          disabled={!assetClass}
        />
      </Field>
      <Field label="Geography" optional>
        <Select
          bind:value={geography}
          options={geoOptions}
          placeholder="—"
          fullWidth
          ariaLabel="Geography"
        />
      </Field>
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete classification"
  message="Are you sure you want to remove the classification for {confirmDelete.target}? Its holdings fall back to the built-in rules (usually Unclassified) across all history."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={handleDelete}
/>
