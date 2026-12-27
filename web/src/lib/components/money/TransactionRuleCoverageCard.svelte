<script lang="ts">
  import { latest } from '@minot/ui/ui/latest';
  import { onMount } from 'svelte';
  import {
    Badge,
    Card,
    DataTable,
    EmptyState,
    LoadState,
    Select,
    type DataTableColumn,
  } from '@minot/ui';
  import { getTransactionRuleCoverage, type RuleCoverageValue } from '$lib/money/api';
  import AccountName from './AccountName.svelte';

  // What recent imports actually carried, and where each value went. The list
  // this card exists to shorten is the fallthrough one — the source values no
  // rule covers, which post to an `…:Uncategorized:{slug}` account — so those are
  // flagged and sorted to the top whatever their count.
  //
  // `posted_account` is what the most recent row *posted to*, not what the
  // rules would answer now: the endpoint reads stored rows, so an edit made
  // since is not reflected here. That is a statement about history and is
  // labelled as one; the card beside this one answers the live question.
  // When that row was classified into a category, the category is named
  // beside the account it booked to.

  const FIELD_OPTIONS = [
    { value: 'category', label: 'Source categories' },
    { value: 'account', label: 'Source accounts' },
  ];

  // The fallback roots `rules.book_accounts` writes (config_store's
  // `_UNCATEGORIZED_ROOTS`): the bare account when the source gave no category,
  // the slugged one when it did. Matched with the separator rather than as a
  // bare prefix, or a user's own `Expenses:UncategorizedTravel` would be
  // reported as a gap for ever.
  const FALLBACKS = [
    'Expenses:Uncategorized',
    'Income:Uncategorized',
    'Equity:Transfers:Uncategorized',
  ];

  let field = $state('category');
  let values: RuleCoverageValue[] = $state([]);
  let untraced = $state(0);
  let loaded = $state(false);
  let loadError = $state('');
  // Switching the field reloads, and the two reads are not equally fast: a
  // slow `category` response landing after a quick `account` one would restore
  // a stale `untraced` count under account values — the cross-contamination
  // the field switch exists to prevent.
  const loads = latest();

  function isFallthrough(row: RuleCoverageValue): boolean {
    const account = row.posted_account ?? '';
    return FALLBACKS.some((root) => account === root || account.startsWith(`${root}:`));
  }

  // Stable within each group: the endpoint already ordered by count, and
  // reordering only lifts the gaps out of a tail they would otherwise sit in.
  const ordered = $derived([
    ...values.filter((v) => isFallthrough(v)),
    ...values.filter((v) => !isFallthrough(v)),
  ]);

  async function load() {
    const current = loads.next();
    try {
      const body = await getTransactionRuleCoverage({ field: field as 'category' | 'account' });
      if (!current()) return;
      values = body.values;
      // Only the category read carries it: it counts rows with no source
      // category, which says nothing about the account column, since a row
      // can carry a category and no account.
      untraced = body.untraced ?? 0;
      loadError = '';
    } catch (e) {
      if (!current()) return;
      loadError = e instanceof Error ? e.message : 'Failed to load import coverage';
    } finally {
      if (current()) loaded = true;
    }
  }

  onMount(load);

  const columns: DataTableColumn<RuleCoverageValue>[] = [
    { key: 'value', label: 'Value', value: (r) => r.value, primary: true },
    { key: 'posted', label: 'Posted to', value: (r) => r.posted_account, grow: true },
    { key: 'count', label: 'Seen', value: (r) => r.count, numeric: true, cardHidden: true },
    { key: 'last', label: 'Last seen', value: (r) => r.last_seen, numeric: true, cardHidden: true },
  ];
</script>

{#snippet cell(row: RuleCoverageValue, col: DataTableColumn<RuleCoverageValue>)}
  {#if col.key === 'value'}
    <span class="hstack wrap">
      <span class="title-card">{row.value}</span>
      {#if isFallthrough(row)}<Badge size="sm" variant="warn">No rule</Badge>{/if}
    </span>
  {:else if col.key === 'posted'}
    <div class="vstack" style:--vstack-gap="0">
      {#if row.category_label}<span>{row.category_label}</span>{/if}
      {#if row.posted_account}<AccountName name={row.posted_account} muted />{:else}<span
          class="muted">—</span
        >{/if}
      <span class="caption card-only"
        >Seen {row.count === 1 ? 'once' : `${row.count} times`}{row.last_seen
          ? `, last ${row.last_seen}`
          : ''}</span
      >
    </div>
  {:else if col.key === 'count'}
    {row.count}
  {:else}
    <span class="muted">{row.last_seen ?? '—'}</span>
  {/if}
{/snippet}

<Card
  title="Recent imports"
  description="What recent imports carried, and the account each value posted to when it was last seen. Values no rule covers come first, since those are worth a rule. An edit made since a sync does not show here, so try it in the test above."
>
  {#snippet actions()}
    <Select
      bind:value={field}
      options={FIELD_OPTIONS}
      ariaLabel="Coverage field"
      onValueChange={load}
    />
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError} empty={ordered.length === 0}>
    {#snippet emptyState()}
      <EmptyState size="sm">No imports yet.</EmptyState>
    {/snippet}
    {#if untraced > 0}
      <p class="caption">
        {untraced} transactions synced before rule tracing. Their source values were never stored, so
        only the count is known.
      </p>
    {/if}
    <DataTable
      {columns}
      rows={ordered}
      {cell}
      rowKey={(r) => r.value}
      label="Recent imports"
      bleed
      cards
    />
  </LoadState>
</Card>
