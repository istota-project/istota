<script lang="ts">
  import { latest } from '@minot/ui/ui/latest';
  import { onMount } from 'svelte';
  import { Badge, EmptyState, Select, Card, LoadState } from '@minot/ui';
  import { getTransactionRuleCoverage, type RuleCoverageValue } from '$lib/money/api';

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
</script>

<Card title="Recent imports">
  {#snippet actions()}
    <Select
      bind:value={field}
      options={FIELD_OPTIONS}
      ariaLabel="Coverage field"
      onValueChange={load}
    />
  {/snippet}
  <LoadState scope="card" loading={!loaded} error={loadError}>
    <p class="card-hint caption">
      The distinct values recent imports carried, and the account each one posted to when it was
      last seen. Values falling through to an <code>Uncategorized</code> account come first — that is
      the list a rule is worth writing for. An edit made since a sync is not reflected here; run it through
      the test above instead.
    </p>

    {#if ordered.length === 0}
      <EmptyState>No imports yet.</EmptyState>
    {:else}
      <ul class="divided-list">
        {#each ordered as row (row.value)}
          <li class="cov-row">
            <div class="cov-main">
              <span class="cov-value code-chip">{row.value}</span>
              <span class="cov-account">
                {#if row.category_label}
                  <span class="cov-category">{row.category_label}</span>
                {/if}
                <span class="muted"
                  >{#if row.posted_account}{#each row.posted_account.split(':') as segment, i (i)}{#if i > 0}:<wbr
                        />{/if}{segment}{/each}{:else}—{/if}</span
                >
              </span>
            </div>
            <span class="cov-flag">
              {#if isFallthrough(row)}
                <Badge size="sm" variant="warn" uppercase={false}>no rule</Badge>
              {/if}
            </span>
            <span class="cov-count" title="Times seen">{row.count}</span>
            <span class="cov-seen muted">{row.last_seen ?? '—'}</span>
          </li>
        {/each}
      </ul>
    {/if}

    {#if untraced > 0}
      <p class="caption untraced">
        {untraced} transactions synced before rule tracing. Their source values were never stored, so
        there is nothing to list — only the count.
      </p>
    {/if}
  </LoadState>
</Card>

<style>
  .card-hint {
    margin: 0 0 var(--space-2);
  }

  /* The value and where it booked on the left; the flag, the count and the
     last sighting in fixed columns, which drop to a second line on a phone. */
  .cov-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto 2.5rem 5.5rem;
    grid-template-areas: 'main flag count seen';
    align-items: center;
    gap: var(--space-1) var(--space-2);
    font-size: var(--text-sm);
  }

  .cov-main {
    grid-area: main;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1) var(--space-2);
    min-width: 0;
  }

  .cov-flag {
    grid-area: flag;
  }

  .cov-value {
    color: var(--text-primary);
  }

  .cov-account {
    flex: 1 1 12rem;
    min-width: 0;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1) var(--space-2);
    font-family: var(--font-mono);
    font-size: var(--text-xs);
  }

  .cov-category {
    font-family: var(--font-sans);
    font-size: var(--text-sm);
    color: var(--text-primary);
  }

  .cov-count {
    grid-area: count;
    font-variant-numeric: tabular-nums;
    text-align: right;
  }

  .cov-seen {
    grid-area: seen;
    font-size: var(--text-xs);
    font-variant-numeric: tabular-nums;
    text-align: right;
  }

  .untraced {
    margin: var(--space-3) 0 0;
  }

  @media (max-width: 640px) {
    .cov-row {
      grid-template-columns: auto minmax(0, 1fr) auto;
      grid-template-areas:
        'main main main'
        'flag count seen';
    }

    .cov-account {
      flex-basis: 100%;
    }

    .cov-count {
      text-align: left;
    }
  }
</style>
