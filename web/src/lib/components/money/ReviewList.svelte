<script lang="ts">
  import type { Snippet } from 'svelte';
  import {
    Badge,
    Button,
    Checkbox,
    KebabMenu,
    SignedValue,
    Timestamp,
    type KebabItem,
  } from '@minot/ui';
  import type { DuplicateDecision, ImportedTransaction } from '$lib/money/api';
  import {
    SELECTABLE_GROUPS,
    acceptBooks,
    accountName,
    bookingLedgers,
    classificationChips,
    groupReviewRows,
    heldBookings,
    heldLedgers,
    heldReasonText,
    sourceChangeLines,
    sourceChangeReasons,
    type ReviewGroup,
  } from '$lib/money/review';

  /**
   * The review queue: imported transactions that want a decision, grouped by
   * why, each with what it was classified as and the actions that settle it.
   * Possible duplicates are booked or discarded, and a row Monarch re-created
   * replaces the old one or is kept beside it; a row missing from Monarch is
   * removed or kept; a row held for a ledger is booked into it or left out.
   * Every other row is accepted as it is, changed, or turned into a rule.
   * Rows outside the duplicate, replaced and unmapped groups can be selected
   * and accepted, booked into or left out of a ledger together.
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
    onDuplicate: (row: ImportedTransaction, decision: DuplicateDecision) => void;
    onReset: (row: ImportedTransaction, to: 'ledger' | 'rules') => void;
    onBookInto: (ids: number[], ledger: string) => void;
    onLeaveOut: (ids: number[], ledger: string) => void;
    /** "Remove it" for a row missing from Monarch: skipped everywhere. */
    onRemove: (row: ImportedTransaction) => void;
    /** Drawn under a group's note: the unmapped accounts' mapping cards. */
    groupExtra?: Snippet<[ReviewGroup]>;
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
    onBookInto,
    onLeaveOut,
    onRemove,
    groupExtra,
  }: Props = $props();

  const groups = $derived(groupReviewRows(rows));
  const selectable = $derived(
    groups.filter((g) => SELECTABLE_GROUPS.includes(g.key)).flatMap((g) => g.rows.map((r) => r.id)),
  );
  // A row that left the queue (accepted, reloaded) drops out of the selection.
  const chosen = $derived(selected.filter((id) => selectable.includes(id)));
  const allChosen = $derived(selectable.length > 0 && chosen.length === selectable.length);
  const chosenHeld = $derived(heldLedgers(rows.filter((r) => chosen.includes(r.id))));

  function toggle(id: number, on: boolean) {
    const rest = chosen.filter((x) => x !== id);
    selected = on ? [...rest, id] : rest;
  }

  function toggleAll(on: boolean) {
    selected = on ? [...selectable] : [];
  }

  function menu(row: ImportedTransaction, decided: boolean): KebabItem[] {
    const items: KebabItem[] = [
      { label: 'Change…', onSelect: () => onChange(row) },
      { label: 'Always do this…', onSelect: () => onRule(row) },
    ];
    if (decided) return items;
    if (row.review_flags.includes('diverged')) {
      items.push({ label: 'Reset the ledger entry', onSelect: () => onReset(row, 'ledger') });
    }
    items.push({ label: 'Reset to rules', onSelect: () => onReset(row, 'rules') });
    return items;
  }

  function sourceCategory(row: ImportedTransaction): string {
    const category = [row.src_category, row.src_subcategory].filter(Boolean).join(' › ');
    if (!category) return '';
    return row.source === 'monarch-api' ? `Monarch: ${category}` : `Fidelity: ${category}`;
  }

  function count(n: number): string {
    return n > 0 ? String(n) : '';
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
      <div class="hstack wrap bulk-actions">
        {#each chosenHeld as held (held.ledger)}
          <Button size="sm" variant="secondary" onclick={() => onBookInto(held.ids, held.ledger)}>
            Book {held.ids.length} into {held.ledger}
          </Button>
          <Button size="sm" variant="secondary" onclick={() => onLeaveOut(held.ids, held.ledger)}>
            Leave {held.ids.length} out of {held.ledger}
          </Button>
        {/each}
        <Button
          size="sm"
          variant="secondary"
          disabled={chosen.length === 0}
          onclick={() => onAccept([...chosen])}
        >
          Accept {count(chosen.length)} selected
        </Button>
      </div>
    </div>
  {/if}

  {#each groups as group (group.key)}
    {@const decided = ['possible_duplicate', 'replaced'].includes(group.key)}
    {@const pickable = SELECTABLE_GROUPS.includes(group.key)}
    <section class="group" aria-labelledby="review-{group.key}">
      <header class="group-head">
        <h2 class="title-section" id="review-{group.key}">
          {group.title} <span class="caption num">{group.rows.length}</span>
        </h2>
        <p class="caption">{group.note}</p>
      </header>
      {#if groupExtra}{@render groupExtra(group)}{/if}
      <ul class="divided-list">
        {#each group.rows as row (row.id)}
          {@const working = busy.includes(row.id)}
          {@const held = heldBookings(row)}
          <li class="review-row">
            <span class="pick">
              {#if pickable}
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
                <Timestamp value={row.date} title={false} /> · {accountName(row)}
                {#if sourceCategory(row)}· {sourceCategory(row)}{/if}
              </span>
              <span class="hstack wrap chips">
                {#each classificationChips(row) as chip, i (i)}
                  <Badge size="sm" tone="subtle" uppercase={false}>{chip}</Badge>
                {/each}
              </span>
              {#if row.model?.reason}
                <span class="muted reason">{row.model.reason}</span>
              {/if}
              {#if group.key === 'replaced' && row.duplicate_of}
                <span class="caption">
                  Re-created from {row.duplicate_of.date} · {row.duplicate_of.description} · {row
                    .duplicate_of.amount}, which Monarch no longer returns.
                </span>
              {:else if group.key === 'possible_duplicate' && row.duplicate_of}
                <span class="caption">
                  May be the same as {row.duplicate_of.kind === 'monarch'
                    ? 'a Monarch booking'
                    : 'an imported transaction'}: {row.duplicate_of.date} · {row.duplicate_of
                    .description} · {row.duplicate_of.amount}
                  {#if row.duplicate_of.posted_account}· {row.duplicate_of.posted_account}{/if}
                </span>
              {/if}
              {#if group.key === 'unmapped_account'}
                <span class="caption">
                  On {accountName(row)}, which no import account maps. Map it above to book it.
                </span>
              {/if}
              {#if row.review_flags.includes('source_changed')}
                {#each sourceChangeLines(row) as line, i (i)}
                  <span class="caption">{line}</span>
                {/each}
                {#each sourceChangeReasons(row) as line, i (i)}
                  <span class="caption">{line}</span>
                {/each}
              {/if}
              {#if group.key === 'source_missing' && row.review_detail?.source_missing?.replaced_by}
                <span class="caption">
                  Monarch re-created it under a new id; decide under Replaced by Monarch.
                </span>
              {/if}
              {#each held as booking (booking.ledger)}
                <span class="caption">
                  Held for {booking.ledger}: {heldReasonText(booking.reason, booking.ledger)}.
                </span>
              {/each}
              {#each bookingLedgers(row, 'diverged') as ledger (ledger)}
                <span class="caption">
                  Edited in the {ledger} ledger; remove it there by hand or reset.
                </span>
              {/each}
            </div>
            <div class="hstack wrap actions">
              {#if group.key === 'replaced'}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onDuplicate(row, 'replace')}>Use the new one</Button
                >
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onDuplicate(row, 'book')}>Keep both</Button
                >
              {:else if group.key === 'possible_duplicate'}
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
              {:else if group.key === 'source_missing'}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onRemove(row)}>Remove it</Button
                >
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onAccept([row.id])}>Keep it</Button
                >
              {:else if group.key !== 'unmapped_account'}
                {#each held as booking (booking.ledger)}
                  {#if !acceptBooks(booking)}
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={working}
                      onclick={() => onBookInto([row.id], booking.ledger)}
                      >Book into {booking.ledger}</Button
                    >
                  {/if}
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={working}
                    onclick={() => onLeaveOut([row.id], booking.ledger)}
                    >Leave out of {booking.ledger}</Button
                  >
                {/each}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={working}
                  onclick={() => onAccept([row.id])}>Accept</Button
                >
              {/if}
              <KebabMenu items={menu(row, decided)} ariaLabel="More for {row.description}" />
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

  .bulk-actions {
    --hstack-gap: var(--space-1);
    justify-content: flex-end;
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
    justify-content: flex-end;
    max-width: 22rem;
  }

  /* On a phone the actions take a line of their own under the row's text. */
  @media (max-width: 640px) {
    .review-row {
      grid-template-columns: 1.5rem minmax(0, 1fr);
    }

    .actions {
      grid-column: 2;
      justify-content: flex-start;
      max-width: none;
    }
  }
</style>
