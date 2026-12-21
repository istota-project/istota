<script lang="ts">
  import type { Snippet } from 'svelte';
  import {
    Badge,
    Button,
    Card,
    Checkbox,
    IconButton,
    KebabMenu,
    Select,
    SignedValue,
    Timestamp,
    ToggleGroup,
    type KebabItem,
  } from '@minot/ui';
  import type { DateFormatOptions } from '@minot/ui/dateFormat';
  import { MessageSquareText } from '@lucide/svelte';
  import type { DuplicateDecision, ImportedTransaction, Tag } from '$lib/money/api';
  import { tagColor } from '$lib/money/categories';
  import { currencySuffix } from '$lib/money/currency';
  import {
    SELECTABLE_GROUPS,
    accountName,
    divergedLine,
    groupReviewRows,
    heldBookings,
    heldLedgers,
    heldLine,
    sourceChangeLines,
    sourceChangeReasons,
    splitShareLine,
    splitUnfitLine,
    type ReviewGroup,
  } from '$lib/money/review';

  /**
   * The review queue: imported transactions that want a decision, grouped by
   * why, each with what it was classified as and the actions that settle it.
   * Possible duplicates are booked or discarded, and a row Monarch re-created
   * replaces the old one or is kept beside it; a row missing from Monarch is
   * removed or kept; a row held for a ledger is accepted, which books it
   * there, or left out. A row whose split does not fit opens Classify to
   * change it. Every other row is accepted as it is, changed, or turned into
   * a rule. A split row carries a Split badge and each ledger's postings.
   * Rows outside the duplicate, replaced, unmapped and unfit-split groups can
   * be selected and accepted or left out of a ledger together.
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
    onLeaveOut: (ids: number[], ledger: string) => void;
    /** "Remove it" for a row missing from Monarch: skipped everywhere. */
    onRemove: (row: ImportedTransaction) => void;
    /** Drawn under a group's note: the unmapped accounts' mapping cards. */
    groupExtra?: Snippet<[ReviewGroup]>;
    /** Category id → kind, which colours the category. */
    categoryKinds?: Record<number, string>;
    /** Where a row's category lists its transactions; null leaves it text. */
    categoryHref?: (row: ImportedTransaction) => string | null;
    /** The configured tags, which colour each tag badge. */
    tags?: Tag[];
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
    onLeaveOut,
    onRemove,
    groupExtra,
    categoryKinds = {},
    categoryHref,
    tags = [],
  }: Props = $props();

  const groups = $derived(groupReviewRows(rows));
  const ALL = 'all';
  let showing = $state(ALL);
  // A filter whose group emptied (its last row settled) falls back to all.
  const shownKey = $derived(groups.some((g) => g.key === showing) ? showing : ALL);
  const shownGroups = $derived(
    shownKey === ALL ? groups : groups.filter((g) => g.key === shownKey),
  );
  const filterOptions = $derived([
    { value: ALL, label: `All ${rows.length}` },
    ...groups.map((g) => ({ value: g.key, label: `${g.title} ${g.rows.length}` })),
  ]);
  const selectable = $derived(
    groups.filter((g) => SELECTABLE_GROUPS.includes(g.key)).flatMap((g) => g.rows.map((r) => r.id)),
  );
  // A row that left the queue (accepted, reloaded) drops out of the selection.
  const chosen = $derived(selected.filter((id) => selectable.includes(id)));
  const allChosen = $derived(selectable.length > 0 && chosen.length === selectable.length);
  const chosenHeld = $derived(heldLedgers(rows.filter((r) => chosen.includes(r.id))));

  // Rows whose classifier note is open. The note is the longest text a row
  // can carry and the least needed to decide it, so it waits behind a tap.
  let notesOpen: number[] = $state([]);

  function toggleNote(id: number) {
    notesOpen = notesOpen.includes(id) ? notesOpen.filter((x) => x !== id) : [...notesOpen, id];
  }

  function toggle(id: number, on: boolean) {
    const rest = chosen.filter((x) => x !== id);
    selected = on ? [...rest, id] : rest;
  }

  function toggleAll(on: boolean) {
    selected = on ? [...selectable] : [];
  }

  interface RowAction {
    label: string;
    run: () => void;
  }

  /**
   * The one decision a row shows as a button, and the others, which go in
   * its menu. One button per row keeps the column even and says what the
   * expected answer is; the alternatives are a click further.
   */
  function rowActions(
    row: ImportedTransaction,
    key: string,
  ): { primary: RowAction | null; more: RowAction[] } {
    if (key === 'possible_duplicate') {
      return {
        primary: { label: 'Book it', run: () => onDuplicate(row, 'book') },
        more: [{ label: 'Discard, it is a duplicate', run: () => onDuplicate(row, 'discard') }],
      };
    }
    if (key === 'replaced') {
      return {
        primary: { label: 'Use the new one', run: () => onDuplicate(row, 'replace') },
        more: [{ label: 'Keep both', run: () => onDuplicate(row, 'book') }],
      };
    }
    if (key === 'source_missing') {
      return {
        primary: { label: 'Keep it', run: () => onAccept([row.id]) },
        more: [{ label: 'Remove it everywhere', run: () => onRemove(row) }],
      };
    }
    if (key === 'unmapped_account') return { primary: null, more: [] };
    if (key === 'split_unfit') {
      return { primary: { label: 'Change the split', run: () => onChange(row) }, more: [] };
    }
    // A held row's line already says which ledger it goes to, so Accept is
    // the one button: the page books it there as part of accepting.
    const more: RowAction[] = heldBookings(row).map((booking) => ({
      label: `Leave out of ${booking.ledger}`,
      run: () => onLeaveOut([row.id], booking.ledger),
    }));
    return { primary: { label: 'Accept', run: () => onAccept([row.id]) }, more };
  }

  function menu(row: ImportedTransaction, decided: boolean, more: RowAction[]): KebabItem[] {
    const items: KebabItem[] = more.map((a) => ({ label: a.label, onSelect: a.run }));
    items.push(
      { label: 'Change category…', onSelect: () => onChange(row) },
      { label: 'Always do this…', onSelect: () => onRule(row) },
    );
    if (decided) return items;
    if (row.review_flags.includes('diverged')) {
      items.push({ label: 'Reset the ledger entry', onSelect: () => onReset(row, 'ledger') });
    }
    items.push({ label: 'Reset to rules', onSelect: () => onReset(row, 'rules') });
    return items;
  }

  const KIND_TONE: Record<string, string> = {
    expense: 'expense',
    income: 'income',
    transfer: 'transfer',
  };

  function categoryTone(row: ImportedTransaction): string {
    if (row.skip) return 'skipped';
    if (row.category_id === null) return 'none';
    return KIND_TONE[categoryKinds[row.category_id] ?? ''] ?? 'expense';
  }

  function sourceCategory(row: ImportedTransaction): string {
    const category = [row.src_category, row.src_subcategory].filter(Boolean).join(' › ');
    if (!category) return '';
    return row.source === 'monarch-api' ? `Monarch: ${category}` : `Fidelity: ${category}`;
  }

  function count(n: number): string {
    return n > 0 ? String(n) : '';
  }

  const thisYear = String(new Date().getFullYear());

  /** `Nov 20`, with the year only when it is not this one, as Monarch writes a date. */
  function dateOptions(iso: string): DateFormatOptions {
    return iso.slice(0, 4) === thisYear
      ? { month: 'short', day: 'numeric' }
      : { month: 'short', day: 'numeric', year: 'numeric' };
  }

  /** The cleaned name when a rule or the classifier gave one, as Monarch shows a merchant. */
  function merchant(row: ImportedTransaction): string {
    return row.payee || row.description;
  }
</script>

<div class="vstack review-list">
  {#if groups.length > 1}
    <div class="filter-wide">
      <ToggleGroup
        options={filterOptions}
        value={shownKey}
        onValueChange={(v) => (showing = String(v))}
        label="Show"
        size="sm"
      />
    </div>
    <div class="filter-narrow">
      <Select
        value={shownKey}
        options={filterOptions}
        onValueChange={(v) => (showing = v)}
        ariaLabel="Show"
        fullWidth
      />
    </div>
  {/if}

  {#if selectable.length > 0}
    <div class="toolbar control-row bulk">
      <Checkbox
        checked={allChosen}
        indeterminate={chosen.length > 0 && !allChosen}
        onchange={toggleAll}
        label={chosen.length > 0 ? `${chosen.length} selected` : 'Select all'}
        tone="muted"
      />
      {#if chosen.length > 0}
        <div class="hstack wrap bulk-actions">
          {#each chosenHeld as held (held.ledger)}
            <Button size="sm" variant="secondary" onclick={() => onLeaveOut(held.ids, held.ledger)}>
              Leave {held.ids.length} out of {held.ledger}
            </Button>
          {/each}
          <Button size="sm" variant="primary" onclick={() => onAccept([...chosen])}>
            Accept {count(chosen.length)}
          </Button>
        </div>
      {/if}
    </div>
  {/if}

  {#each shownGroups as group (group.key)}
    {@const decided = ['possible_duplicate', 'replaced'].includes(group.key)}
    {@const pickable = SELECTABLE_GROUPS.includes(group.key)}
    <Card title="{group.title} · {group.rows.length}" description={group.note}>
      {#if groupExtra}{@render groupExtra(group)}{/if}
      <div class="table-scroll">
        <table class="table table--dense table--fixed review-table" class:no-pick={!pickable}>
          <thead>
            <tr>
              <th class="col-pick"><span class="visually-hidden">Select</span></th>
              <th class="col-date">Date</th>
              <th>Merchant</th>
              <th class="col-cat">Category</th>
              <th class="col-account">Account</th>
              <th class="col-amount">Amount</th>
              <th class="col-act"><span class="visually-hidden">Decide</span></th>
              <th class="col-menu"><span class="visually-hidden">More</span></th>
            </tr>
          </thead>
          <tbody>
            {#each group.rows as row (row.id)}
              {@const working = busy.includes(row.id)}
              {@const held = heldBookings(row)}
              {@const acts = rowActions(row, group.key)}
              {@const label = row.skip ? 'Not imported' : (row.category_label ?? 'No category')}
              {@const href = categoryHref?.(row)}
              {@const unfit = splitUnfitLine(row)}
              <tr class:working class:no-primary={!acts.primary}>
                <td class="col-pick">
                  {#if pickable}
                    <Checkbox
                      checked={chosen.includes(row.id)}
                      onchange={(on) => toggle(row.id, on)}
                      ariaLabel="Select {row.description}"
                    />
                  {/if}
                </td>
                <td class="col-date" title={row.date}
                  ><Timestamp value={row.date} options={dateOptions(row.date)} title={false} /></td
                >
                <td class="col-merchant cell-wrap">
                  <span class="merchant-line">
                    <span class="merchant">{merchant(row)}</span>
                    {#if row.model?.reason}
                      <IconButton
                        icon={MessageSquareText}
                        size="sm"
                        tone="muted"
                        touchTarget
                        label="Classifier's note on {row.description}"
                        aria-expanded={notesOpen.includes(row.id)}
                        onclick={() => toggleNote(row.id)}
                      />
                    {/if}
                  </span>
                  {#if row.payee && row.payee !== row.description}
                    <span class="description detail">{row.description}</span>
                  {/if}
                  {#if group.key === 'replaced' && row.duplicate_of}
                    <span class="description detail why">
                      Re-created from {row.duplicate_of.date} · {row.duplicate_of.description} · {row
                        .duplicate_of.amount}, which Monarch no longer returns.
                    </span>
                  {:else if group.key === 'possible_duplicate' && row.duplicate_of}
                    <span class="description detail why">
                      Same as {row.duplicate_of.kind === 'monarch'
                        ? 'a Monarch booking'
                        : 'an imported transaction'}? {row.duplicate_of.date} · {row.duplicate_of
                        .description} · {row.duplicate_of.amount}
                    </span>
                  {/if}
                  {#if row.review_flags.includes('source_changed')}
                    {#each [...sourceChangeLines(row), ...sourceChangeReasons(row)] as line, i (i)}
                      <span class="description detail why">{line}</span>
                    {/each}
                  {/if}
                  {#if group.key === 'source_missing' && row.review_detail?.source_missing?.replaced_by}
                    <span class="description detail why">
                      Monarch re-created it under a new id; decide under Replaced by Monarch.
                    </span>
                  {/if}
                  {#if unfit}
                    <span class="description detail why">{unfit}</span>
                  {/if}
                  {#each held as booking (booking.ledger)}
                    <span class="description detail why">{heldLine(booking, row)}</span>
                  {/each}
                  {#each row.bookings.filter((b) => b.state !== 'removed') as booking (booking.ledger)}
                    {@const share = splitShareLine(row, booking)}
                    {#if share}<span class="description detail">{share}</span>{/if}
                  {/each}
                  {#each row.bookings.filter((b) => b.state === 'diverged') as booking (booking.ledger)}
                    <span class="description detail why">{divergedLine(booking)}</span>
                  {/each}
                  {#if row.model?.reason && notesOpen.includes(row.id)}
                    <span class="description detail note">{row.model.reason}</span>
                  {/if}
                </td>
                <td class="col-cat cell-wrap">
                  <span class="cat-line">
                    {#if href}
                      <a class="category tone-{categoryTone(row)}" {href} title={label}
                        >{label.split(' › ').at(-1)}</a
                      >
                    {:else}
                      <span class="category tone-{categoryTone(row)}" title={label}
                        >{label.split(' › ').at(-1)}</span
                      >
                    {/if}
                    {#each row.tags as tag (tag)}
                      <Badge size="sm" variant={tagColor(tags, tag)} uppercase={false}>#{tag}</Badge
                      >
                    {/each}
                    {#if row.splits?.length}
                      <Badge size="sm" tone="subtle" uppercase={false}>Split</Badge>
                    {/if}
                  </span>
                  {#if sourceCategory(row)}<span class="description detail source"
                      >{sourceCategory(row)}</span
                    >{/if}
                </td>
                <td class="col-account cell-wrap"
                  ><span class="description detail">{accountName(row)}</span></td
                >
                <td class="col-amount num"
                  ><SignedValue
                    value={Number(row.amount)}
                    suffix={currencySuffix(row.currency)}
                  /></td
                >
                <td class="col-act">
                  {#if acts.primary}
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={working}
                      onclick={acts.primary.run}>{acts.primary.label}</Button
                    >
                  {/if}
                </td>
                <td class="col-menu">
                  <KebabMenu
                    items={menu(row, decided, acts.more)}
                    ariaLabel="More for {row.description}"
                  />
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </Card>
  {/each}
</div>

<style>
  .review-list {
    --vstack-gap: var(--space-3);
  }

  .bulk {
    justify-content: space-between;
    min-height: 2rem;
  }

  .bulk-actions {
    --hstack-gap: var(--space-1);
    justify-content: flex-end;
  }

  /* Fixed widths, so the amount column lines up from one group's card to the
     next. Merchant is the unsized column: the min-width reserves it about
     10rem past the sized ones (47.75rem), and a narrower pane scrolls the
     table sideways in its `.table-scroll` rather than squeezing it. */
  .review-table {
    min-width: 58rem;
  }

  .review-table .col-pick {
    width: 2.25rem;
  }

  .review-table .col-date {
    width: 5.5rem;
    white-space: nowrap;
  }

  .review-table .col-cat {
    width: 13rem;
  }

  .review-table .col-account {
    width: 9rem;
  }

  .review-table .col-amount {
    width: 6.5rem;
    text-align: right;
    white-space: nowrap;
  }

  .review-table .col-act {
    text-align: right;
  }

  .review-table td {
    vertical-align: top;
  }

  .review-table tr.working {
    opacity: 0.6;
  }

  .merchant-line {
    display: flex;
    align-items: center;
    gap: var(--space-1);
  }

  .merchant {
    font-weight: 500;
  }

  /* `.description` is the type; its 60ch cap would wrap a wide column early. */
  .detail {
    display: block;
    max-width: none;
  }

  .detail.why {
    color: var(--text-secondary);
  }

  /* The category is coloured text and the tags are the only pills, so the
     two never read as one set of badges in the same colour. */
  .cat-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-1) var(--space-2);
  }

  .category {
    font-weight: 500;
    text-decoration: none;
  }

  a.category:hover {
    text-decoration: underline;
  }

  .tone-expense {
    color: var(--category-blue-fg);
  }

  .tone-income {
    color: var(--category-teal-fg);
  }

  .tone-transfer {
    color: var(--category-purple-fg);
  }

  .tone-none {
    color: var(--status-warn-fg);
  }

  .tone-skipped {
    color: var(--text-muted);
  }

  /* The two add up to the one decision column the table had before the menu
     got a cell of its own; the menu sits close against the button. */
  .review-table .col-act {
    width: 9.5rem;
  }

  .review-table .col-menu {
    width: 2rem;
    padding-left: 0;
    text-align: right;
  }

  .filter-narrow {
    display: none;
  }

  /* On a phone each transaction stacks, the way Monarch's list does: the
     merchant, amount and menu on one line, the date and account under it,
     then the category and the decision. A group with no checkboxes drops
     their column, and a row with no decision button drops its line. */
  @media (max-width: 640px) {
    .filter-wide {
      display: none;
    }

    .filter-narrow {
      display: block;
    }

    .review-table,
    .review-table tbody {
      display: block;
      min-width: 0;
    }

    .review-table thead {
      display: none;
    }

    /* No row gap: a row with no source category or no decision button
       leaves its track empty, and a gap would still be drawn around it.
       Each line spaces itself from the one above instead. */
    .review-table tr {
      display: grid;
      grid-template-columns: auto auto minmax(0, 1fr) auto auto;
      grid-template-areas:
        'pick merchant merchant amount menu'
        'pick date account account account'
        'pick . source source source'
        'pick cat cat cat cat'
        'pick act act act act';
      column-gap: var(--space-2);
      padding-block: var(--space-2);
      border-bottom: 1px solid var(--border-subtle);
    }

    .review-table td {
      display: block;
      width: auto;
      padding: 0;
      border: 0;
    }

    .review-table.no-pick tr {
      grid-template-columns: auto minmax(0, 1fr) auto auto;
      grid-template-areas:
        'merchant merchant amount menu'
        'date account account account'
        '. source source source'
        'cat cat cat cat'
        'act act act act';
    }

    .review-table .col-pick {
      grid-area: pick;
      width: auto;
    }

    .review-table.no-pick .col-pick,
    .review-table tr.no-primary .col-act {
      display: none;
    }

    .review-table .col-merchant {
      grid-area: merchant;
    }

    .review-table .col-amount {
      grid-area: amount;
      width: auto;
    }

    .review-table .col-date {
      grid-area: date;
      width: auto;
      padding-top: var(--space-1);
      color: var(--text-muted);
    }

    .review-table .col-account {
      grid-area: account;
      width: auto;
      padding-top: var(--space-1);
    }

    /* Where it came from, then what it was classified as: the source's own
       category goes under the account it came from, and the category and
       tags get a line of their own. The cell steps aside so its two parts can be
       placed. */
    .review-table .col-cat {
      display: contents;
    }

    .review-table .col-cat .cat-line {
      grid-area: cat;
      margin-top: var(--space-2);
    }

    .review-table .col-cat .source {
      grid-area: source;
    }

    /* Under the amount and the menu, the other things on the right. */
    .review-table .col-act {
      grid-area: act;
      width: auto;
      justify-self: end;
      padding-top: var(--space-2);
    }

    .review-table .col-menu {
      grid-area: menu;
      width: auto;
    }
  }
</style>
