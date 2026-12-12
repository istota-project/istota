<script lang="ts">
  import {
    Badge,
    Button,
    Checkbox,
    KebabMenu,
    SignedValue,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import type { ImportedTransaction } from '$lib/money/api';
  import { bookingLedgers, classificationChips, groupReviewRows } from '$lib/money/review';

  /**
   * The review queue: imported transactions that want a decision, grouped by
   * why, each with what it was classified as and the actions that settle it.
   * Possible duplicates are booked or discarded; every other row is accepted
   * as it is, changed, or turned into a rule. Rows other than duplicates can
   * be selected and accepted together.
   *
   * Holds no data of its own: the page reads the rows and runs the actions.
   */
  interface Props {
    rows: ImportedTransaction[];
    /** Ids of the selected rows. */
    selected?: number[];
    /** Ids with an action in flight; their buttons are disabled. */
    busy?: number[];
    onAccept: (ids: number[]) => void;
    onChange: (row: ImportedTransaction) => void;
    onRule: (row: ImportedTransaction) => void;
    onDuplicate: (row: ImportedTransaction, decision: 'book' | 'discard') => void;
    onReset: (row: ImportedTransaction, to: 'ledger' | 'rules') => void;
  }

  let {
    rows,
    selected = $bindable([]),
    busy = [],
    onAccept,
    onChange,
    onRule,
    onDuplicate,
    onReset,
  }: Props = $props();

  const groups = $derived(groupReviewRows(rows));
  const selectable = $derived(
    groups.filter((g) => g.flag !== 'possible_duplicate').flatMap((g) => g.rows.map((r) => r.id)),
  );
  // A row that left the queue (accepted, reloaded) drops out of the selection.
  const chosen = $derived(selected.filter((id) => selectable.includes(id)));
  const allChosen = $derived(selectable.length > 0 && chosen.length === selectable.length);

  function toggle(id: number, on: boolean) {
    const rest = chosen.filter((x) => x !== id);
    selected = on ? [...rest, id] : rest;
  }

  function toggleAll(on: boolean) {
    selected = on ? [...selectable] : [];
  }

  function menu(row: ImportedTransaction, duplicate: boolean): KebabItem[] {
    const items: KebabItem[] = [
      { label: 'Change…', onSelect: () => onChange(row) },
      { label: 'Always do this…', onSelect: () => onRule(row) },
    ];
    if (duplicate) return items;
    if (row.review_flags.includes('diverged')) {
      items.push({ label: 'Reset the ledger entry', onSelect: () => onReset(row, 'ledger') });
    }
    items.push({ label: 'Reset to rules', onSelect: () => onReset(row, 'rules') });
    return items;
  }

  function sourceCategory(row: ImportedTransaction): string {
    return [row.src_category, row.src_subcategory].filter(Boolean).join(' › ');
  }
</script>

<div class="vstack review-list">
  {#if selectable.length > 0}
    <div class="toolbar control-row bulk">
      <Checkbox
        checked={allChosen}
        indeterminate={chosen.length > 0 && !allChosen}
        onchange={toggleAll}
        label="Select all"
        tone="muted"
      />
      <Button
        size="sm"
        variant="secondary"
        disabled={chosen.length === 0}
        onclick={() => onAccept([...chosen])}
      >
        Accept {chosen.length > 0 ? chosen.length : ''} selected
      </Button>
    </div>
  {/if}

  {#each groups as group (group.flag)}
    {@const duplicate = group.flag === 'possible_duplicate'}
    <section class="group" aria-labelledby="review-{group.flag}">
      <header class="group-head">
        <h2 class="title-section" id="review-{group.flag}">
          {group.title} <span class="caption num">{group.rows.length}</span>
        </h2>
        <p class="caption">{group.note}</p>
      </header>
      <ul class="divided-list">
        {#each group.rows as row (row.id)}
          {@const working = busy.includes(row.id)}
          <li class="review-row">
            <span class="pick">
              {#if !duplicate}
                <Checkbox
                  checked={chosen.includes(row.id)}
                  onchange={(on) => toggle(row.id, on)}
                  ariaLabel="Select {row.description}"
                />
              {/if}
            </span>
            <div class="main">
              <div class="hstack line">
                <span class="title-card truncate">{row.description}</span>
                <SignedValue value={Number(row.amount)} signed={false} />
              </div>
              <span class="caption">
                <Timestamp value={row.date} title={false} /> · {row.account_label ||
                  row.source_account}
                {#if sourceCategory(row)}· Fidelity: {sourceCategory(row)}{/if}
              </span>
              <span class="hstack wrap chips">
                {#each classificationChips(row) as chip, i (i)}
                  <Badge size="sm" tone="subtle" uppercase={false}>{chip}</Badge>
                {/each}
              </span>
              {#if row.model?.reason}
                <span class="muted reason">{row.model.reason}</span>
              {/if}
              {#if duplicate && row.duplicate_of}
                <span class="caption">
                  May be the same as {row.duplicate_of.kind === 'monarch'
                    ? 'a Monarch booking'
                    : 'an imported transaction'}: {row.duplicate_of.date} · {row.duplicate_of
                    .description} · {row.duplicate_of.amount}
                  {#if row.duplicate_of.posted_account}· {row.duplicate_of.posted_account}{/if}
                </span>
              {/if}
              {#if group.flag === 'held'}
                <span class="caption">
                  Held for {bookingLedgers(row, 'held').join(', ')}. Accept books it there.
                </span>
              {/if}
              {#each bookingLedgers(row, 'diverged') as ledger (ledger)}
                <span class="caption">
                  Edited in the {ledger} ledger; remove it there by hand or reset.
                </span>
              {/each}
            </div>
            <div class="hstack actions">
              {#if duplicate}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onDuplicate(row, 'book')}>Book it</Button
                >
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onDuplicate(row, 'discard')}>Discard</Button
                >
              {:else}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onAccept([row.id])}>Accept</Button
                >
              {/if}
              <KebabMenu items={menu(row, duplicate)} ariaLabel="More for {row.description}" />
            </div>
          </li>
        {/each}
      </ul>
    </section>
  {/each}
</div>

<style>
  .review-list {
    --vstack-gap: var(--space-4);
  }

  .bulk {
    justify-content: space-between;
  }

  .group {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .group-head p {
    margin: var(--space-1) 0 0;
  }

  .review-row {
    display: grid;
    grid-template-columns: 1.5rem minmax(0, 1fr) auto;
    align-items: start;
    gap: var(--space-2);
  }

  .main {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    min-width: 0;
  }

  .line {
    justify-content: space-between;
  }

  .chips {
    --hstack-gap: var(--space-1);
  }

  .reason {
    font-size: var(--text-sm);
  }

  .actions {
    --hstack-gap: var(--space-1);
  }

  /* On a phone the actions take a line of their own under the row's text. */
  @media (max-width: 640px) {
    .review-row {
      grid-template-columns: 1.5rem minmax(0, 1fr);
    }

    .actions {
      grid-column: 2;
    }
  }
</style>
