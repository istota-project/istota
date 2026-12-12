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
      {#each grouped as section (section.group.toLowerCase())}
        <section class="category-group">
          <h3 class="micro-label group-label">{section.group || 'Top level'}</h3>
          <ul class="divided-list">
            {#each section.categories as category (category.id)}
              <li class="category-row" class:archived={category.archived}>
                <div class="category-main">
                  <div class="hstack wrap category-title">
                    <span class="category-name">{category.name}</span>
                    <Badge size="sm" tone="subtle" uppercase={false}
                      >{KIND_LABELS[category.kind]}</Badge
                    >
                    {#if category.origin === 'seed'}
                      <Badge size="sm" variant="info" uppercase={false}>seed</Badge>
                    {/if}
                    {#if category.archived}
                      <Badge size="sm" variant="neutral" uppercase={false}>archived</Badge>
                    {/if}
                  </div>
                  <div class="category-booking">
                    <code class="code-chip category-account">{category.account}</code>
                    {#if overrideCount(category) > 0}
                      <span class="caption num" title={overrideTitle(category)}>
                        +{overrideCount(category)}
                        {overrideCount(category) === 1 ? 'ledger' : 'ledgers'}
                      </span>
                    {/if}
                  </div>
                </div>
                <span class="caption num rule-count">{ruleCount(category.rule_count)}</span>
                <KebabMenu items={menu(category)} ariaLabel="Actions for {category.label}" />
              </li>
            {/each}
          </ul>
        </section>
      {/each}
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
  .category-group + .category-group {
    margin-top: var(--space-3);
  }

  .group-label {
    margin: 0 0 var(--space-1);
  }

  /* Two lines: the name with its badges, then where it books. The account is
     shown whole, wrapping at need, since it is the thing being read. */
  .category-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: center;
    gap: var(--space-2);
  }

  .category-main {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }

  .category-title {
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }

  .category-row.archived .category-name {
    color: var(--text-muted);
  }

  .category-name {
    font-size: var(--text-sm);
    color: var(--text-primary);
  }

  .category-booking {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1) var(--space-2);
    min-width: 0;
  }

  .category-account {
    overflow-wrap: anywhere;
  }
</style>
