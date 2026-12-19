<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { base } from '$app/paths';
  import {
    AdminI18nEditError,
    AuthError,
    actOnAdminI18nRow,
    getAdminI18nLanguages,
    getAdminI18nRows,
    saveAdminI18nText,
    type AdminI18nLanguage,
    type AdminI18nRow,
  } from '$lib/api';
  import {
    Badge,
    Card,
    ConfirmDialog,
    Disclosure,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Select,
    TextArea,
    Timestamp,
    type BadgeVariant,
    type KebabItem,
  } from '@minot/ui';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import { notifyError } from '@minot/ui/stores/notices';

  type Show = 'all' | 'attention' | 'unreviewed' | 'safety';

  let enabled = $state(true);
  let languages = $state<AdminI18nLanguage[] | null>(null);
  let loadError = $state('');
  let selected = $state('');
  let rows = $state<AdminI18nRow[] | null>(null);
  let rowsError = $state('');
  let filter = $state('');
  let show = $state<Show>('all');
  let busy = $state(false);

  let editing = $state<AdminI18nRow | null>(null);
  let editOpen = $state(false);
  let draft = $state('');
  let fieldError = $state('');
  const retranslating = createConfirm<AdminI18nRow>();

  const rowLoads = latest();
  onDestroy(() => rowLoads.dispose());

  const SHOW_OPTIONS = [
    { value: 'all', label: 'All strings' },
    { value: 'attention', label: 'Using English' },
    { value: 'unreviewed', label: 'Not reviewed' },
    { value: 'safety', label: 'Safety strings' },
  ];

  /** Whether the user sees this row's translation, or English. */
  function translated(row: AdminI18nRow): boolean {
    return row.status === 'ok' && !row.stale && row.text !== null;
  }

  function statusOf(row: AdminI18nRow): { label: string; variant: BadgeVariant } {
    if (row.stale) return { label: 'Out of date', variant: 'warn' };
    if (row.status === 'ok')
      return row.origin === 'admin'
        ? { label: 'Edited', variant: 'info' }
        : { label: 'Translated', variant: 'success' };
    if (row.status === 'rejected')
      return row.origin === 'admin'
        ? { label: 'Rejected', variant: 'danger' }
        : { label: 'Refused', variant: 'danger' };
    if (row.status === 'failed') return { label: 'Failed', variant: 'warn' };
    return { label: 'Not yet', variant: 'neutral' };
  }

  function languageLabel(entry: AdminI18nLanguage): string {
    return entry.native_name === entry.name ? entry.name : `${entry.native_name} (${entry.name})`;
  }

  const languageOptions = $derived(
    (languages ?? []).map((entry) => ({
      value: entry.code,
      label: languageLabel(entry),
      description: `${entry.users} ${entry.users === 1 ? 'user' : 'users'}`,
    })),
  );
  const current = $derived((languages ?? []).find((entry) => entry.code === selected) ?? null);

  const needle = $derived(filter.trim().toLowerCase());
  const visible = $derived(
    (rows ?? []).filter((row) => {
      if (show === 'attention' && translated(row)) return false;
      if (show === 'unreviewed' && (!translated(row) || row.reviewed_at)) return false;
      if (show === 'safety' && !row.safety) return false;
      if (!needle) return true;
      return (
        row.id.toLowerCase().includes(needle) ||
        row.english.toLowerCase().includes(needle) ||
        (row.text ?? '').toLowerCase().includes(needle)
      );
    }),
  );

  function failed(e: unknown, fallback: string) {
    if (e instanceof AuthError) {
      window.location.assign(`${base}/login`);
      return;
    }
    notifyError(e instanceof Error && e.message ? e.message : fallback);
  }

  async function loadLanguages() {
    try {
      const body = await getAdminI18nLanguages();
      enabled = body.enabled;
      languages = body.languages;
      loadError = '';
      if (!body.languages.some((entry) => entry.code === selected)) {
        selected = body.languages[0]?.code ?? '';
      }
    } catch (e) {
      if (e instanceof AuthError) {
        window.location.assign(`${base}/login`);
        return;
      }
      const message = e instanceof Error ? e.message : 'Languages could not be loaded.';
      if (languages === null) loadError = message;
      else notifyError(message);
    }
  }
  onMount(loadLanguages);

  async function loadRows(language: string) {
    const isCurrent = rowLoads.next();
    rows = null;
    rowsError = '';
    try {
      const body = await getAdminI18nRows(language);
      if (isCurrent()) rows = body.rows;
    } catch (e) {
      if (!isCurrent()) return;
      if (e instanceof AuthError) {
        window.location.assign(`${base}/login`);
        return;
      }
      rowsError = e instanceof Error ? e.message : 'The strings could not be loaded.';
    }
  }

  $effect(() => {
    if (selected) void loadRows(selected);
  });

  function replaceRow(next: AdminI18nRow) {
    if (rows) rows = rows.map((row) => (row.id === next.id ? next : row));
  }

  async function act(row: AdminI18nRow, action: 'review' | 'reject' | 'retranslate') {
    if (busy) return;
    busy = true;
    const language = selected;
    try {
      const { row: next } = await actOnAdminI18nRow(language, row.id, action);
      if (language === selected) replaceRow(next);
      await loadLanguages();
    } catch (e) {
      failed(e, 'The string could not be changed.');
    } finally {
      busy = false;
    }
  }

  function startEdit(row: AdminI18nRow) {
    editing = row;
    draft = row.text ?? row.english;
    fieldError = '';
    editOpen = true;
  }

  async function saveEdit(): Promise<boolean | void> {
    if (!editing) return;
    const language = selected;
    try {
      const { row: next } = await saveAdminI18nText(language, editing.id, draft);
      if (language === selected) replaceRow(next);
      editing = null;
      void loadLanguages();
    } catch (e) {
      if (e instanceof AdminI18nEditError) {
        fieldError = `${e.message} (${e.code})`;
        return false;
      }
      if (e instanceof AuthError) {
        window.location.assign(`${base}/login`);
        return false;
      }
      throw e;
    }
  }

  function rowActions(row: AdminI18nRow): KebabItem[] {
    const items: KebabItem[] = [{ label: 'Edit', disabled: busy, onSelect: () => startEdit(row) }];
    if (translated(row))
      items.push({ label: 'Mark reviewed', disabled: busy, onSelect: () => act(row, 'review') });
    if (row.origin !== null && !(row.status === 'rejected' && row.origin === 'admin'))
      items.push({
        label: 'Reject',
        danger: true,
        disabled: busy,
        onSelect: () => act(row, 'reject'),
      });
    if (row.origin !== null)
      items.push({
        label: 'Translate again',
        disabled: busy,
        onSelect: () => retranslating.ask(row),
      });
    return items;
  }
</script>

<div class="settings admin-page card-pane">
  <LoadState
    loading={languages === null && !loadError}
    error={loadError}
    loadingLabel="Loading languages…"
  >
    {#if !enabled}
      <EmptyState
        title="Translation is off"
        actionLabel="Open the i18n settings"
        actionHref={`${base}/admin/config?section=i18n`}
      >
        Everyone reads English. Turn on <code>[i18n] enabled</code> to let users choose a language.
      </EmptyState>
    {:else if languages && languages.length === 0}
      <EmptyState title="No languages in use">
        Every user reads English. A language appears here once a user chooses it in Settings.
      </EmptyState>
    {:else if languages}
      <Disclosure variant="card" summary="How translation works">
        <p>
          A translator model translates each English string once per language, in the background. A
          translation that drops a placeholder, adds a link or changes a command is refused, and the
          string stays English. Safety strings, which say what happened to an email or what an
          answer will do, are also translated back and compared before they are used.
        </p>
        <p>
          Edit replaces a translation with your own. Reject sets it aside, so the string reads as
          English. Translate again deletes the row, and the translator tries the string again within
          a minute.
        </p>
      </Disclosure>

      <div class="filter-row toolbar control-row">
        <Select
          bind:value={selected}
          options={languageOptions}
          ariaLabel="Language"
          size="sm"
          minChars={14}
        />
        <Select
          value={show}
          options={SHOW_OPTIONS}
          ariaLabel="Show"
          size="sm"
          onValueChange={(value) => (show = value as Show)}
        />
        <Input
          type="search"
          size="toolbar"
          class="filter-input"
          aria-label="Filter strings"
          placeholder="Filter by id or text"
          bind:value={filter}
        />
      </div>
      {#if current}
        <p class="caption summary">
          {current.ok} translated · {current.rejected} rejected · {current.failed} failed ·
          {current.pending} not yet translated
        </p>
      {/if}

      <Card>
        <LoadState
          scope="card"
          loading={rows === null && !rowsError}
          error={rowsError}
          loadingLabel="Loading strings…"
          onRetry={() => loadRows(selected)}
        >
          {#if rows && visible.length === 0}
            <EmptyState size="sm">No strings match the filter.</EmptyState>
          {:else if rows}
            <div class="table-scroll">
              <table class="table table--fixed strings-grid" aria-label="Strings">
                <thead
                  ><tr
                    ><th scope="col" class="col-english">English</th>
                    <th scope="col" class="col-text">Translation</th>
                    <th scope="col" class="col-state">Status</th>
                    <th scope="col" class="col-reviewed">Reviewed</th>
                    <th scope="col" class="col-actions" aria-label="Actions"></th></tr
                  ></thead
                >
                <tbody>
                  {#each visible as row (row.id)}
                    {@const state = statusOf(row)}
                    <tr>
                      <td class="col-english">
                        <div class="cell-text">{row.english}</div>
                        <div class="cell-id caption">
                          <code>{row.id}</code>
                          {#if row.safety}<Badge size="sm" variant="warn">Safety</Badge>{/if}
                        </div>
                      </td>
                      <td class="col-text">
                        {#if translated(row)}
                          <div class="cell-text">{row.text}</div>
                        {:else}
                          <div class="cell-muted">English is used</div>
                          {#if row.stale && row.text}
                            <div class="caption">
                              Made from English that has changed since: {row.text}
                            </div>
                          {:else if row.failure_message}
                            <div class="caption">
                              {row.failure_message} <code>{row.failure}</code>
                            </div>
                          {/if}
                        {/if}
                      </td>
                      <td class="col-state">
                        <Badge size="sm" variant={state.variant}>{state.label}</Badge>
                      </td>
                      <td class="col-reviewed">
                        {#if row.reviewed_by && translated(row)}
                          <div class="truncate">{row.reviewed_by}</div>
                          <div class="caption">
                            <Timestamp value={row.reviewed_at} format="relative" />
                          </div>
                        {:else}
                          <span class="cell-muted">No</span>
                        {/if}
                      </td>
                      <td class="col-actions">
                        <KebabMenu items={rowActions(row)} ariaLabel="Actions for {row.id}" />
                      </td>
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          {/if}
        </LoadState>
      </Card>
    {/if}
  </LoadState>
</div>

{#if editing}
  {@const row = editing}
  <FormModal
    bind:open={editOpen}
    title="Edit translation"
    description={current ? `${languageLabel(current)}: ${row.id}` : row.id}
    submitLabel="Save"
    busyLabel="Saving…"
    canSubmit={draft.trim().length > 0}
    onSubmit={saveEdit}
    onCancel={() => (editing = null)}
  >
    <div class="english">
      <p class="caption">English</p>
      <p class="english-text">{row.english}</p>
      {#if row.note}<p class="caption">{row.note}</p>{/if}
      {#if row.protected.length}
        <p class="caption">
          Keep exactly: {#each row.protected as kept, i (kept)}{#if i},
            {/if}<code>{kept}</code>{/each}
        </p>
      {/if}
    </div>
    <Field
      label="Translation"
      hint="Keep every {'{placeholder}'}, every !command and the number of lines. Do not add links or markup."
      error={fieldError}
    >
      <TextArea
        bind:value={draft}
        rows={5}
        invalid={!!fieldError}
        oninput={() => (fieldError = '')}
      />
    </Field>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={retranslating.open}
  title="Translate again"
  message={retranslating.target
    ? `Delete the translation of ${retranslating.target.id}? The string reads as English until the translator stores a new one, usually within a minute.`
    : ''}
  confirmLabel="Translate again"
  busyLabel="Deleting…"
  confirmVariant="primary"
  onConfirm={() => retranslating.target && act(retranslating.target, 'retranslate')}
/>

<style>
  .filter-row {
    flex-wrap: wrap;
    margin-bottom: var(--space-2);
  }
  .filter-row :global(.filter-input) {
    flex: 1;
    min-width: 12rem;
  }
  .summary {
    margin: 0 0 var(--space-4);
  }
  .cell-text {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .cell-id {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1);
    margin-top: var(--space-1);
    overflow-wrap: anywhere;
  }
  .cell-muted {
    color: var(--text-muted);
  }
  .english {
    margin-bottom: var(--space-4);
  }
  .english p {
    margin: 0 0 var(--space-1);
  }
  .english-text {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  /* Translation is the unsized column: the min-width reserves it 14rem past
     the sized ones, and adminTables.test.ts holds the sum. */
  .strings-grid {
    min-width: 48rem;
  }
  .col-english {
    width: 16rem;
  }
  .col-state {
    width: 7rem;
  }
  .col-reviewed {
    width: 8rem;
  }
</style>
