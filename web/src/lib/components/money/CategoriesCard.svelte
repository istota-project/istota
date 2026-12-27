<script lang="ts">
  import { onMount } from 'svelte';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import {
    Badge,
    Button,
    Card,
    ConfirmDialog,
    EmptyState,
    KebabMenu,
    LoadState,
    type KebabItem,
  } from '@minot/ui';
  import { notifyError, notifyInfo, notifySuccess } from '@minot/ui/stores/notices';
  import {
    createCategory,
    deleteCategory,
    getCategories,
    getLedgers,
    updateCategory,
    type Category,
    type CategoryImportSkip,
    type CategoryInput,
  } from '$lib/money/api';
  import { KIND_LABELS, groupCategories, groupNames, ruleCount } from '$lib/money/categories';
  import CategoryForm from './CategoryForm.svelte';
  import CategoryImportDialog from './CategoryImportDialog.svelte';
  import AccountName from './AccountName.svelte';

  // The category list, grouped as the store orders it, with add, edit, archive
  // and delete. A category a rule names cannot be deleted, only archived: the
  // server refuses the delete, and the menu says so before it is tried.

  const NOTICE = { key: 'money:categories' };

  let categories: Category[] = $state([]);
  let ledgers: string[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');

  // `undefined` closed, `null` adding, a category editing it.
  let editing = $state<Category | null | undefined>(undefined);
  let importing = $state(false);
  const confirmDelete = createConfirm<Category>();

  const grouped = $derived(groupCategories(categories));
  const groups = $derived(groupNames(categories));

  async function load() {
    try {
      const resp = await getCategories();
      categories = resp.categories;
      loadError = '';
    } catch (e) {
      loadError = e instanceof Error ? e.message : 'Failed to load categories';
    } finally {
      loaded = true;
    }
  }

  async function loadLedgers() {
    // The form works without them (no per-ledger rows, no import), so a
    // failure here is not the card's load failure.
    try {
      ledgers = await getLedgers();
    } catch {
      ledgers = [];
    }
  }

  onMount(() => {
    load();
    loadLedgers();
  });

  async function save(input: CategoryInput) {
    const current = editing;
    if (current) {
      const resp = await updateCategory(current.id, input);
      notifySuccess(`Saved ${resp.category.label}`, NOTICE);
    } else {
      const resp = await createCategory(input);
      notifySuccess(`Added ${resp.category.label}`, NOTICE);
    }
    editing = undefined;
    await load();
  }

  async function setArchived(category: Category, archived: boolean) {
    try {
      await updateCategory(category.id, { archived });
      notifySuccess(`${archived ? 'Archived' : 'Unarchived'} ${category.label}`, NOTICE);
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Archive failed', NOTICE);
    }
  }

  async function remove() {
    const category = confirmDelete.target;
    if (!category) return;
    try {
      await deleteCategory(category.id);
      notifySuccess(`Deleted ${category.label}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Delete failed', NOTICE);
    }
    await load();
  }

  async function imported(result: { created: Category[]; skipped: CategoryImportSkip[] }) {
    importing = false;
    const n = result.created.length;
    if (n > 0) notifySuccess(`Imported ${n} ${n === 1 ? 'category' : 'categories'}`, NOTICE);
    if (result.skipped.length > 0) {
      const m = result.skipped.length;
      notifyInfo(
        `Skipped ${m} ${m === 1 ? 'account' : 'accounts'}: a category already books there or has the same name`,
        { key: 'money:categories:skipped' },
      );
    }
    await load();
  }

  function overrideCount(category: Category): number {
    return Object.keys(category.ledger_accounts).length;
  }

  function overrideTitle(category: Category): string {
    return Object.entries(category.ledger_accounts)
      .map(([ledger, account]) => `${ledger}: ${account}`)
      .join('\n');
  }

  function menu(category: Category): KebabItem[] {
    const inUse = category.rule_count > 0;
    return [
      { label: 'Edit', onSelect: () => (editing = category) },
      category.archived
        ? { label: 'Unarchive', onSelect: () => setArchived(category, false) }
        : { label: 'Archive', onSelect: () => setArchived(category, true) },
      {
        label: 'Delete',
        danger: true,
        disabled: inUse,
        title: inUse ? `Used by ${ruleCount(category.rule_count)}. Archive it instead.` : undefined,
        onSelect: () => confirmDelete.ask(category),
      },
    ];
  }
</script>

<Card
  title="Categories ({categories.length})"
  description="What a rule classifies a transaction into. A category books to its account, or to the account set for a ledger."
>
  {#snippet actions()}
    <div class="hstack wrap">
      <Button variant="secondary" size="sm" onclick={() => (importing = true)} disabled={!loaded}>
        Import from ledger accounts
      </Button>
      <Button variant="primary" size="sm" onclick={() => (editing = null)} disabled={!loaded}>
        Add category
      </Button>
    </div>
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
    {#if categories.length === 0}
      <EmptyState size="sm">No categories yet.</EmptyState>
    {:else}
      <div class="table-scroll table-scroll--bleed table--cards">
        <table class="table" aria-label="Categories">
          <thead>
            <tr>
              <th class="col-category">Category</th>
              <th class="col-account">Books to</th>
              <th>Type</th>
              <th class="num">Rules</th>
              <th class="col-actions"></th>
            </tr>
          </thead>
          {#each grouped as section (section.group.toLowerCase())}
            <tbody>
              <tr class="group-row">
                <th colspan="5" scope="rowgroup">{section.group || 'Top level'}</th>
              </tr>
              {#each section.categories as category (category.id)}
                <tr>
                  <td class="cell-primary">
                    <span class="hstack wrap">
                      <span class="title-card" class:muted={category.archived}>{category.name}</span
                      >
                      {#if category.archived}
                        <Badge size="sm" variant="neutral">Archived</Badge>
                      {/if}
                    </span>
                  </td>
                  <td>
                    <AccountName name={category.account} />
                    {#if overrideCount(category) > 0}
                      <span class="caption" title={overrideTitle(category)}>
                        +{overrideCount(category)}
                        {overrideCount(category) === 1 ? 'ledger' : 'ledgers'}
                      </span>
                    {/if}
                    <p class="caption card-only card-facts">
                      {KIND_LABELS[category.kind]}{category.rule_count
                        ? ` · ${ruleCount(category.rule_count)}`
                        : ''}
                    </p>
                  </td>
                  <td class="muted card-hidden">{KIND_LABELS[category.kind]}</td>
                  <td class="num card-hidden" class:muted={!category.rule_count}
                    >{category.rule_count}</td
                  >
                  <td class="col-actions">
                    <KebabMenu items={menu(category)} ariaLabel="Actions for {category.label}" />
                  </td>
                </tr>
              {/each}
            </tbody>
          {/each}
        </table>
      </div>
    {/if}
  </LoadState>
</Card>

{#if editing !== undefined}
  <CategoryForm
    category={editing}
    {groups}
    {ledgers}
    onSave={save}
    onCancel={() => (editing = undefined)}
  />
{/if}

{#if importing}
  <CategoryImportDialog
    {ledgers}
    {categories}
    onImported={imported}
    onCancel={() => (importing = false)}
  />
{/if}

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete category"
  message="Are you sure you want to delete {confirmDelete.target
    ?.label}? Entries already booked keep their accounts."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  /* The group's name in the column header's type, on a band of its own. */
  .group-row {
    background: var(--surface-stripe);
  }

  @container (max-width: 40rem) {
    .group-row {
      padding-block: var(--space-1);
    }
  }

  .col-category {
    width: 40%;
  }

  /* Wide enough that an account keeps to one line. */
  .col-account {
    width: 60%;
  }

  .card-facts {
    margin: var(--space-1) 0 0;
  }
</style>
