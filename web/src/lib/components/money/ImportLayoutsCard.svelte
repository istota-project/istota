<script lang="ts">
  import { onMount } from 'svelte';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import {
    Card,
    ConfirmDialog,
    EmptyState,
    Field,
    FormModal,
    Input,
    KebabMenu,
    LoadState,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    deleteImportLayout,
    getImportLayouts,
    updateImportLayout,
    type ImportLayout,
  } from '$lib/money/api';
  import { fieldError } from '$lib/money/categories';

  // How a bank's delimited export is read, saved when a statement whose
  // layout the model wrote is imported. A layout is chosen by the file's
  // header, so there is nothing to pick here: only its name, the account it
  // pre-fills, and Delete, after which the next such file goes to the model.

  const NOTICE = { key: 'money:import-layouts' };

  let layouts: ImportLayout[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  let editing = $state<ImportLayout | null>(null);
  let formOpen = $state(false);
  let label = $state('');
  let account = $state('');
  let errors: Record<string, string> = $state({});
  const confirmDelete = createConfirm<ImportLayout>();

  async function load() {
    try {
      layouts = (await getImportLayouts()).layouts;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load the saved layouts';
    } finally {
      loaded = true;
    }
  }

  onMount(load);

  function openForm(layout: ImportLayout) {
    editing = layout;
    label = layout.label;
    account = layout.account;
    errors = {};
    formOpen = true;
  }

  function closeForm() {
    formOpen = false;
    editing = null;
  }

  async function save() {
    if (!editing) return;
    errors = {};
    const changes: { label?: string; account?: string } = {};
    if (label.trim() !== editing.label) changes.label = label.trim();
    if (account.trim() !== editing.account) changes.account = account.trim();
    try {
      const resp = await updateImportLayout(editing.id, changes);
      notifySuccess(`Saved ${resp.layout.label}`, NOTICE);
    } catch (e) {
      const refusal = fieldError(e);
      if (refusal && (refusal.field === 'label' || refusal.field === 'account')) {
        errors = { [refusal.field]: refusal.message };
        return false;
      }
      // A name or account that is not one line answers 422 with no field.
      if (e instanceof ApiError && e.status === 422) {
        errors = { [e.message.startsWith('Name the account') ? 'account' : 'label']: e.message };
        return false;
      }
      throw e;
    }
    editing = null;
    await load();
  }

  async function remove() {
    const layout = confirmDelete.target;
    if (!layout) return;
    try {
      await deleteImportLayout(layout.id);
      notifySuccess(`Deleted ${layout.label}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
    await load();
  }

  function menu(layout: ImportLayout): KebabItem[] {
    return [
      { label: 'Rename', onSelect: () => openForm(layout) },
      { label: 'Delete', danger: true, onSelect: () => confirmDelete.ask(layout) },
    ];
  }

  function timesUsed(n: number): string {
    return `used ${n} ${n === 1 ? 'time' : 'times'}`;
  }
</script>

<Card
  title="Saved file layouts ({layouts.length})"
  description="How a bank's CSV export is read, saved when you import a statement whose columns the model worked out. The next file with the same columns is read without the model."
>
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if layouts.length === 0}
      <EmptyState size="sm">
        No saved layouts yet. Import a bank's CSV on the Import page and keep its layout.
      </EmptyState>
    {:else}
      <ul class="divided-list">
        {#each layouts as layout (layout.id)}
          <li class="layout-row">
            <div class="layout-main">
              <span class="title-card truncate">{layout.label}</span>
              <span class="caption">
                {layout.account ? `Account ${layout.account}` : 'No account'} ·
                {#if layout.last_used_at}
                  last used <Timestamp value={layout.last_used_at} /> · {timesUsed(
                    layout.use_count,
                  )}
                {:else}
                  not used yet
                {/if}
              </span>
            </div>
            <KebabMenu items={menu(layout)} ariaLabel="Actions for {layout.label}" />
          </li>
        {/each}
      </ul>
    {/if}
  </LoadState>
</Card>

{#if formOpen && editing}
  <FormModal
    bind:open={formOpen}
    title="Rename {editing.label}"
    width="420px"
    canSubmit={!!label.trim()}
    onSubmit={save}
    onCancel={closeForm}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field label="Name" error={errors.label}>
        <Input bind:value={label} maxlength={120} autocomplete="off" invalid={!!errors.label} />
      </Field>
      <Field
        label="Account"
        optional
        error={errors.account}
        description="Pre-filled on the conversion step for the next file with these columns."
      >
        <Input bind:value={account} autocomplete="off" invalid={!!errors.account} />
      </Field>
    </div>
  </FormModal>
{/if}

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete layout"
  message="Are you sure you want to delete {confirmDelete.target
    ?.label}? The next file with its columns is sent to the model again."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  .layout-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .layout-main {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }
</style>
