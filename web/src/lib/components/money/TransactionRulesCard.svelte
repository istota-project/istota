<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { createConfirm } from '@minot/ui/ui/confirm.svelte';
  import { latest } from '@minot/ui/ui/latest';
  import {
    Alert,
    Badge,
    Button,
    Card,
    Chip,
    ConfirmDialog,
    EmptyState,
    Icon,
    Input,
    KebabMenu,
    LoadState,
    Select,
    type KebabItem,
  } from '@minot/ui';
  import { Search } from '@lucide/svelte';
  import { notifyError, notifySuccess } from '@minot/ui/stores/notices';
  import {
    ApiError,
    deleteTransactionRule,
    getCategories,
    getLedgers,
    getTags,
    getTransactionRules,
    updateTransactionRule,
    type Category,
    type Tag,
    type TransactionRule,
  } from '$lib/money/api';
  import { ORIGIN_OPTIONS, describeRule, isTagSkip, matchesSearch } from '$lib/money/rules';
  import { ALL_SCOPES, sourceScopeOptions } from '$lib/money/ruleScopes';
  import RuleSentence from './RuleSentence.svelte';
  import RuleApplyOffer from './RuleApplyOffer.svelte';
  import TransactionRuleEditor from './TransactionRuleEditor.svelte';

  /**
   * The rule list, in evaluation order, and the editor that writes it.
   *
   * Rules are listed in the order the store returns them, (priority, id),
   * and never re-sorted: the list is the pass. The filters narrow it on the
   * client, over one read. `shape` is a filter another card can set: the
   * Monarch profiles card points here for the tag skip rules a profile's
   * exclude tags became. `openRule` opens that rule's editor once the list
   * has loaded, for a page linking to one rule.
   */
  interface Props {
    shape?: '' | 'tag-skip';
    openRule?: number | null;
  }

  let { shape = $bindable(''), openRule = null }: Props = $props();
  let ruleOpened = false;

  const NOTICE = { key: 'money:transaction-rule' };

  let rules: TransactionRule[] = $state([]);
  let categories: Category[] = $state([]);
  let tags: Tag[] = $state([]);
  let ledgers: string[] = $state([]);
  let loaded = $state(false);
  let loadError = $state('');
  const loads = latest();
  onDestroy(() => loads.dispose());

  let query = $state('');
  let sourceFilter = $state(ALL_SCOPES);
  let originFilter = $state('');

  let editing: { rule: TransactionRule | null; mode: 'new' | 'edit' } | null = $state(null);
  // The rule just saved, while the offer to apply it to imported rows is open.
  let offering: TransactionRule | null = $state(null);
  const confirmDelete = createConfirm<TransactionRule>();

  // The list route answers 409 until the one-time migration has run.
  let notMigrated = $state(false);
  const sourceOptions = $derived(sourceScopeOptions(rules, { all: true }));

  const visible = $derived(
    rules.filter(
      (r) =>
        (sourceFilter === ALL_SCOPES || r.source === sourceFilter) &&
        (!originFilter || r.origin === originFilter) &&
        (shape !== 'tag-skip' || isTagSkip(r)) &&
        matchesSearch(r, query, categories),
    ),
  );
  const filtered = $derived(
    !!query.trim() || sourceFilter !== ALL_SCOPES || !!originFilter || !!shape,
  );

  async function load() {
    const current = loads.next();
    try {
      const [ruleResp, categoryResp, tagResp] = await Promise.all([
        getTransactionRules(),
        getCategories(),
        getTags(),
      ]);
      if (!current()) return;
      rules = ruleResp.rules;
      categories = categoryResp.categories;
      tags = tagResp.tags;
      notMigrated = false;
      loadError = '';
      if (openRule !== null && !ruleOpened) {
        ruleOpened = true;
        const target = rules.find((r) => r.id === openRule);
        if (target) editing = { rule: target, mode: 'edit' };
        else notifyError(`Rule ${openRule} no longer exists`, NOTICE);
      }
    } catch (e) {
      if (!current()) return;
      if (e instanceof ApiError && e.status === 409) {
        notMigrated = true;
        loadError = '';
        return;
      }
      loadError = e instanceof Error ? e.message : 'Failed to load transaction rules';
    } finally {
      if (current()) loaded = true;
    }
  }

  onMount(async () => {
    load();
    // The editor works without them: no configured names in the ledger pickers.
    try {
      ledgers = await getLedgers();
    } catch {
      ledgers = [];
    }
  });

  function clearFilters() {
    query = '';
    sourceFilter = ALL_SCOPES;
    originFilter = '';
    shape = '';
  }

  async function saved(rule: TransactionRule) {
    editing = null;
    notifySuccess(`Saved rule ${rule.id}`, NOTICE);
    offering = rule;
    await load();
  }

  async function setEnabled(rule: TransactionRule, enabled: boolean) {
    try {
      await updateTransactionRule(rule.id, {
        name: rule.name,
        source: rule.source,
        priority: rule.priority,
        enabled,
        note: rule.note,
        hint: rule.hint,
        conditions: rule.conditions,
        actions: rule.actions,
      });
      notifySuccess(`${enabled ? 'Enabled' : 'Disabled'} rule ${rule.id}`, NOTICE);
      await load();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not change the rule', NOTICE);
    }
  }

  async function remove() {
    const rule = confirmDelete.target;
    if (!rule) return;
    try {
      await deleteTransactionRule(rule.id);
      notifySuccess(`Deleted rule ${rule.id}`, NOTICE);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Could not delete the rule', NOTICE);
    }
    await load();
  }

  function menu(rule: TransactionRule): KebabItem[] {
    return [
      { label: 'Edit', onSelect: () => (editing = { rule, mode: 'edit' }) },
      { label: 'Duplicate', onSelect: () => (editing = { rule, mode: 'new' }) },
      rule.enabled
        ? { label: 'Disable', onSelect: () => setEnabled(rule, false) }
        : { label: 'Enable', onSelect: () => setEnabled(rule, true) },
      { label: 'Delete', danger: true, onSelect: () => confirmDelete.ask(rule) },
    ];
  }
</script>

<div id="transaction-rules">
  <Card
    title="Rules ({rules.length})"
    description="One ordered pass per imported transaction, low priority first. Each effect is filled by the first matching rule; tags add up. A rule's account for a ledger beats its category's."
  >
    {#snippet actions()}
      <Button
        variant="primary"
        size="sm"
        disabled={!loaded || !!loadError || notMigrated}
        onclick={() => (editing = { rule: null, mode: 'new' })}
      >
        Add rule
      </Button>
    {/snippet}
    <LoadState scope="card" loading={!loaded} error={loadError} onRetry={load}>
      {#if notMigrated}
        <Alert variant="warn" title="Rules are not migrated yet">
          The one-time rule migration has not completed here, so imports are refused and rules
          cannot be edited until it does.
        </Alert>
      {:else if rules.length === 0}
        <EmptyState size="sm">No rules yet.</EmptyState>
      {:else}
        <div class="toolbar control-row rule-toolbar">
          <Input
            type="search"
            size="toolbar"
            clearable
            bind:value={query}
            placeholder="Search rules"
            aria-label="Search rules"
            class="rule-search"
          >
            {#snippet prefix()}<Icon icon={Search} size="xs" />{/snippet}
          </Input>
          <Select
            bind:value={sourceFilter}
            options={sourceOptions}
            ariaLabel="Filter by source"
            minChars={11}
          />
          <Select
            bind:value={originFilter}
            options={ORIGIN_OPTIONS}
            ariaLabel="Filter by origin"
            minChars={10}
          />
          {#if shape === 'tag-skip'}
            <Chip
              size="xs"
              removable
              onremove={() => (shape = '')}
              removeLabel="Show every rule, not only tag skips">Tag skip rules</Chip
            >
          {/if}
          <span class="caption num count">{visible.length} of {rules.length}</span>
        </div>

        {#if visible.length === 0}
          <EmptyState size="sm" actionLabel="Clear filters" onaction={clearFilters}>
            No rules match these filters.
          </EmptyState>
        {:else}
          <ul class="divided-list">
            {#each visible as rule (rule.id)}
              <li class="rule-row" class:off={!rule.enabled}>
                <span class="rule-prio caption num" title="Priority">{rule.priority}</span>
                <button
                  type="button"
                  class="rule-open button-reset"
                  aria-label="Edit rule {rule.id}"
                  onclick={() => (editing = { rule, mode: 'edit' })}
                >
                  {#if rule.name}<span class="title-card rule-name">{rule.name}</span>{/if}
                  <RuleSentence description={describeRule(rule, categories, tags)} />
                </button>
                <span class="rule-badges hstack">
                  {#if rule.source}
                    <Badge size="sm" tone="subtle" uppercase={false}>{rule.source}</Badge>
                  {/if}
                  {#if rule.origin && rule.origin !== 'user'}
                    <Badge size="sm" variant="info" uppercase={false}>{rule.origin}</Badge>
                  {/if}
                  {#if rule.hint}
                    <Badge size="sm" tone="subtle" uppercase={false}>suggestion</Badge>
                  {/if}
                  {#if !rule.enabled}
                    <Badge size="sm" variant="warn" uppercase={false}>disabled</Badge>
                  {/if}
                </span>
                <KebabMenu items={menu(rule)} ariaLabel="Actions for rule {rule.id}" />
              </li>
            {/each}
          </ul>
          {#if filtered}
            <p class="caption filter-note">
              Filtered. Every enabled rule still runs on an import, in the order above.
            </p>
          {/if}
        {/if}
      {/if}
    </LoadState>
  </Card>
</div>

{#if editing}
  <TransactionRuleEditor
    rule={editing.rule}
    mode={editing.mode}
    {categories}
    {tags}
    {ledgers}
    {rules}
    onSaved={saved}
    onCancel={() => (editing = null)}
    onCategoryCreated={(c) => (categories = [...categories, c])}
  />
{/if}

<RuleApplyOffer rule={offering} onClose={() => (offering = null)} />

<ConfirmDialog
  bind:open={confirmDelete.open}
  title="Delete rule"
  message="Are you sure you want to delete rule {confirmDelete.target
    ?.id}? Transactions it matched will be classified by the next matching rule, or fall back to uncategorized."
  confirmLabel="Delete"
  confirmVariant="danger"
  onConfirm={remove}
/>

<style>
  .rule-toolbar {
    margin-bottom: var(--space-2);
  }

  .rule-toolbar :global(.rule-search) {
    flex: 1 1 14rem;
  }

  .count {
    margin-left: auto;
  }

  .rule-row {
    display: grid;
    grid-template-columns: 2.5rem minmax(0, 1fr) auto auto;
    grid-template-areas: 'prio main badges menu';
    align-items: baseline;
    gap: var(--space-1) var(--space-2);
  }

  .rule-row > :global(:last-child) {
    grid-area: menu;
    align-self: start;
  }

  /* On a phone the badges go under the sentence, so the sentence keeps the
     row's width. */
  @media (max-width: 640px) {
    .rule-row {
      grid-template-columns: 2rem minmax(0, 1fr) auto;
      grid-template-areas:
        'prio main menu'
        '. badges .';
    }

    .rule-badges:empty {
      display: none;
    }
  }

  .rule-prio {
    grid-area: prio;
    text-align: right;
  }

  .rule-open {
    grid-area: main;
    min-width: 0;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-1);
    text-align: left;
    font-size: var(--text-sm);
    cursor: pointer;
  }

  .rule-badges {
    grid-area: badges;
    flex-wrap: wrap;
    gap: var(--space-1);
  }

  /* A disabled rule stays in the list, since the editor has to reach it, and
     reads as inert: only an import ignores it. */
  .rule-row.off .rule-open {
    opacity: var(--disabled-opacity);
  }

  .filter-note {
    margin: var(--space-2) 0 0;
  }
</style>
