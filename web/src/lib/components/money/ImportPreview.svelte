<script lang="ts">
  import {
    Alert,
    Badge,
    Disclosure,
    EmptyState,
    SignedValue,
    StatTile,
    ToggleGroup,
  } from '@minot/ui';
  import type { ImportPreview, PreviewRow } from '$lib/money/api';

  /**
   * What committing a staged import would do: the counts, then every row it
   * would store with its classification and the ledgers it would book into.
   * Reads only; the page owns the batch and the commit.
   */
  interface Props {
    preview: ImportPreview;
  }

  let { preview }: Props = $props();

  type Filter = 'all' | 'rule' | 'seed' | 'none' | 'duplicate' | 'held';

  function kind(row: PreviewRow): Exclude<Filter, 'all' | 'held'> {
    if (row.state === 'possible_duplicate') return 'duplicate';
    const method = row.classification.class_method;
    if (method === 'seed' || method === 'none') return method;
    return 'rule';
  }

  function isHeld(row: PreviewRow): boolean {
    return row.ledgers.some((l) => l.held);
  }

  function matches(row: PreviewRow, filter: Filter): boolean {
    if (filter === 'all') return true;
    if (filter === 'held') return isHeld(row);
    return kind(row) === filter;
  }

  const FILTERS: { value: Filter; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'rule', label: 'Your rules' },
    { value: 'seed', label: 'Suggestions only' },
    { value: 'none', label: 'Uncategorized' },
    { value: 'duplicate', label: 'Possible duplicates' },
    { value: 'held', label: 'Needs review' },
  ];

  let filter: Filter = $state('all');

  const filterOptions = $derived(
    FILTERS.map((f) => ({
      value: f.value,
      label: `${f.label} (${preview.rows.filter((r) => matches(r, f.value)).length})`,
    })).filter((f, i) => i === 0 || !f.label.endsWith('(0)')),
  );

  // A filter that no longer has rows (a reloaded preview) falls back to all.
  const activeFilter = $derived(
    filterOptions.some((f) => f.value === filter) ? filter : ('all' as Filter),
  );
  const rows = $derived(preview.rows.filter((r) => matches(r, activeFilter)));

  const c = $derived(preview.counts);
  // Only the counts something is in; New stays, since zero there is the news.
  const otherTiles = $derived(
    [
      { label: 'Already imported', value: c.already_imported },
      { label: 'Before start date', value: c.before_start },
      { label: 'Possible duplicates', value: c.possible_duplicate },
      { label: 'Unmapped accounts', value: preview.unmapped_accounts.length },
      { label: 'Parse errors', value: c.parse_errors },
    ].filter((tile) => tile.value > 0),
  );

  function sourceCategory(row: PreviewRow): string {
    return [row.src_category, row.src_subcategory].filter(Boolean).join(' › ');
  }

  function classificationText(row: PreviewRow): string {
    const cls = row.classification;
    const parts: string[] = [];
    if (cls.payee) parts.push(cls.payee);
    if (cls.category_label) parts.push(cls.category_label);
    if (cls.tags.length > 0) parts.push(cls.tags.map((t) => `#${t}`).join(' '));
    return parts.join(' · ');
  }

  function formatDate(iso: string): string {
    const d = new Date(`${iso}T00:00:00`);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
  }
</script>

<div class="vstack import-preview">
  {#if preview.previously_imported_at}
    <Alert appearance="inline" variant="info">
      This file was imported on {formatDate(preview.previously_imported_at.slice(0, 10))}. Importing
      it again stores nothing that is already stored.
    </Alert>
  {/if}

  <div class="card-grid tiles">
    <StatTile label="New" value={c.new} />
    {#each otherTiles as tile (tile.label)}
      <StatTile label={tile.label} value={tile.value} />
    {/each}
  </div>

  {#each preview.notices as notice, i (i)}
    <Alert appearance="inline" variant="info">{notice}</Alert>
  {/each}

  {#if preview.not_imported.length > 0}
    <p class="caption note">
      Not imported:
      {preview.not_imported.map((a) => `${a.label || a.source_account} (${a.rows})`).join(', ')}.
    </p>
  {/if}

  {#if preview.parse_errors.length > 0}
    <Disclosure summary="{preview.parse_errors.length} rows could not be read">
      <ul class="list-reset caption">
        {#each preview.parse_errors as err, i (i)}
          <li>Line {err.line}, {err.column}: {err.message}</li>
        {/each}
      </ul>
    </Disclosure>
  {/if}

  {#if preview.rows.length === 0}
    <EmptyState size="sm">
      {preview.unmapped_accounts.length > 0
        ? 'The rows appear here once their account is mapped.'
        : 'No new transactions in this file.'}
    </EmptyState>
  {:else}
    <div class="toolbar">
      <ToggleGroup
        label="Show"
        options={filterOptions}
        value={activeFilter}
        onValueChange={(v) => (filter = v as Filter)}
      />
    </div>
    <p class="caption note">
      Rows no rule of yours classified book with the file's own category for now; when the
      classifier is on it refines them after the import.
    </p>
    <div class="table-scroll">
      <table class="table table--fixed preview-table">
        <colgroup>
          <col style:width="7rem" />
          <col />
          <col style:width="7rem" />
          <col />
          <col style:width="11rem" />
        </colgroup>
        <thead>
          <tr>
            <th>Date</th>
            <th>Description</th>
            <th class="num">Amount</th>
            <th>Classification</th>
            <th>Ledgers</th>
          </tr>
        </thead>
        <tbody>
          {#each rows as row (row.n)}
            <tr class:is-warn={row.state === 'possible_duplicate'}>
              <td>{row.date}</td>
              <td class="cell-wrap">{row.description}</td>
              <td class="num"><SignedValue value={Number(row.amount)} signed={false} /></td>
              <td class="cell-wrap">
                {#if row.state === 'possible_duplicate'}
                  <Badge size="sm" variant="warn">Possible duplicate</Badge>
                  <span class="caption">Booked nowhere until you decide in Review.</span>
                {:else if row.classification.skip}
                  <Badge size="sm" variant="neutral">Skipped</Badge>
                {:else}
                  <span class="hstack wrap cls">
                    {#if classificationText(row)}<span>{classificationText(row)}</span>{/if}
                    {#if kind(row) === 'rule'}
                      <Badge size="sm" variant="success" tone="subtle">rule</Badge>
                    {:else if kind(row) === 'seed'}
                      <Badge size="sm" variant="neutral" tone="subtle">suggestion</Badge>
                    {:else}
                      <Badge size="sm" variant="warn" tone="subtle">uncategorized</Badge>
                    {/if}
                  </span>
                  {#if kind(row) !== 'rule' && sourceCategory(row)}
                    <span class="caption">In the file: {sourceCategory(row)}</span>
                  {/if}
                {/if}
              </td>
              <td>
                <span class="hstack wrap ledgers">
                  {#each row.ledgers as ledger (ledger.ledger)}
                    {#if ledger.held}
                      <Badge size="sm" variant="warn" tone="subtle"
                        >{ledger.ledger} · needs review</Badge
                      >
                    {:else}
                      <Badge size="sm" variant="neutral">{ledger.ledger}</Badge>
                    {/if}
                  {/each}
                </span>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
</div>

<style>
  .tiles {
    --card-min: 9rem;
  }

  .note {
    margin: 0;
  }

  .preview-table {
    min-width: 44rem;
  }

  .preview-table td {
    vertical-align: top;
  }

  .cls,
  .ledgers {
    --hstack-gap: var(--space-1);
  }

  .preview-table .caption {
    display: block;
  }
</style>
