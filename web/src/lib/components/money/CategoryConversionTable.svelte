<script lang="ts">
  import { Badge, Field, FormModal, Input, KebabMenu, Select, type KebabItem } from '@minot/ui';
  import type { ConversionEntry } from '$lib/money/api';
  import { entryName, mergeEntries, mergeTargets, updateEntry } from '$lib/money/conversion';

  /**
   * The conversion proposal as an editable table: one row per entry, the
   * Monarch names it collapses, the category it becomes, that category's
   * default account and what it books in each ledger.
   *
   * A new category can be renamed and grouped from its menu; an existing one
   * keeps its name. The account per ledger is what the replaced rules booked
   * and is not edited here, because the server's checks require it. A ledger
   * no entry has an account for books the default everywhere, so it gets no
   * column. Every edit goes out through `onchange` as a new list.
   */
  interface Props {
    entries: ConversionEntry[];
    ledgers: string[];
    onchange: (entries: ConversionEntry[]) => void;
    /** Refusals by field path (`entries[2].account`). */
    errors?: Record<string, string>;
    disabled?: boolean;
    /** Shows only the entries whose names or accounts contain it. */
    query?: string;
    /** The default account's column heading, naming the ledger that books it. */
    defaultLabel?: string;
  }

  let {
    entries,
    ledgers,
    onchange,
    errors = {},
    disabled = false,
    query = '',
    defaultLabel = 'Default account',
  }: Props = $props();

  // The default column already is the ledger that books the default.
  const shownLedgers = $derived(
    ledgers.filter(
      (ledger) =>
        `in ${ledger}`.toLowerCase() !== defaultLabel.toLowerCase() &&
        entries.some((e) => !!e.ledger_accounts[ledger]),
    ),
  );

  function matches(entry: ConversionEntry): boolean {
    const q = query.trim().toLowerCase();
    if (!q) return true;
    const text = [
      ...entry.monarch_names,
      entry.category.label,
      entry.account,
      ...Object.values(entry.ledger_accounts),
    ]
      .join(' ')
      .toLowerCase();
    return text.includes(q);
  }

  const rows = $derived(
    entries.map((entry, index) => ({ entry, index })).filter((r) => matches(r.entry)),
  );

  function rowError(index: number): string {
    const prefix = `entries[${index}]`;
    const shown = [`${prefix}.account`, `${prefix}.category.name`, `${prefix}.category.group_name`];
    const key = Object.keys(errors).find(
      (k) => (k === prefix || k.startsWith(`${prefix}.`)) && !shown.includes(k),
    );
    return key ? errors[key] : '';
  }

  function setAccount(index: number, account: string) {
    onchange(updateEntry(entries, index, (e) => ({ ...e, account })));
  }

  // ----- merge -----

  let merging = $state<number | null>(null);
  let mergeOpen = $state(false);
  let mergeInto = $state('');

  const targetOptions = $derived(
    merging === null
      ? []
      : mergeTargets(entries, merging).map((i) => ({
          value: String(i),
          label: entryName(entries[i]),
          description:
            entries[i].category.label !== entryName(entries[i])
              ? entries[i].category.label
              : undefined,
        })),
  );

  function startMerge(index: number) {
    merging = index;
    mergeInto = '';
    mergeOpen = true;
  }

  function merge() {
    if (merging === null || mergeInto === '') return;
    onchange(mergeEntries(entries, merging, Number(mergeInto)));
    merging = null;
  }

  // ----- rename -----

  let renaming = $state<number | null>(null);
  let renameOpen = $state(false);
  let renameForm = $state({ name: '', group_name: '' });

  function startRename(index: number) {
    renaming = index;
    renameForm = {
      name: entries[index].category.name,
      group_name: entries[index].category.group_name,
    };
    renameOpen = true;
  }

  function rename() {
    if (renaming === null) return;
    const index = renaming;
    onchange(
      updateEntry(entries, index, (e) => {
        const category = {
          ...e.category,
          name: renameForm.name.trim(),
          group_name: renameForm.group_name.trim(),
        };
        category.label = category.group_name
          ? `${category.group_name} › ${category.name}`
          : category.name;
        return { ...e, category };
      }),
    );
    renaming = null;
  }

  function menu(index: number): KebabItem[] {
    return [
      {
        label: 'Rename or group…',
        disabled: disabled || entries[index].category.id !== null,
        onSelect: () => startRename(index),
      },
      {
        label: 'Merge into…',
        disabled: disabled || mergeTargets(entries, index).length === 0,
        onSelect: () => startMerge(index),
      },
    ];
  }
</script>

<div class="table-scroll">
  <table class="table table--dense conversion-table">
    <thead>
      <tr>
        <th>Monarch category</th>
        <th>Becomes</th>
        <th>{defaultLabel}</th>
        {#each shownLedgers as ledger (ledger)}
          <th>In {ledger}</th>
        {/each}
        <th class="col-actions"><span class="visually-hidden">Actions</span></th>
      </tr>
    </thead>
    <tbody>
      {#each rows as { entry, index: i } (entry.rule_ids[0]?.id ?? i)}
        {@const name = entryName(entry)}
        {@const nameError =
          errors[`entries[${i}].category.name`] || errors[`entries[${i}].category.group_name`]}
        <tr>
          <td class="cell-wrap">
            {entry.monarch_names.join(', ')}
            {#if rowError(i)}<span class="cell-error">{rowError(i)}</span>{/if}
          </td>
          <td class="cell-wrap" data-label="Becomes">
            <span class="hstack wrap becomes">
              <span>{entry.category.label}</span>
              {#if entry.category.id === null}
                <Badge size="sm" variant="info">New</Badge>
              {/if}
            </span>
            {#if nameError}<span class="cell-error">{nameError}</span>{/if}
          </td>
          <td data-label={defaultLabel}>
            <Input
              dense
              monospace
              value={entry.account}
              oninput={(e) => setAccount(i, e.currentTarget.value)}
              aria-label="Default account for {name}"
              invalid={!!errors[`entries[${i}].account`]}
              {disabled}
            />
            {#if errors[`entries[${i}].account`]}
              <span class="cell-error">{errors[`entries[${i}].account`]}</span>
            {/if}
          </td>
          {#each shownLedgers as ledger (ledger)}
            <td data-label="In {ledger}">
              {#if entry.ledger_accounts[ledger]}
                <code class="code-chip">{entry.ledger_accounts[ledger]}</code>
              {:else}
                <span class="muted">default</span>
              {/if}
            </td>
          {/each}
          <td class="col-actions">
            <KebabMenu items={menu(i)} ariaLabel="Actions for {name}" />
          </td>
        </tr>
      {:else}
        <tr>
          <td colspan={4 + shownLedgers.length} class="muted">Nothing matches.</td>
        </tr>
      {/each}
    </tbody>
  </table>
</div>

{#if renaming !== null}
  <FormModal
    bind:open={renameOpen}
    title="Rename {entryName(entries[renaming])}"
    description="The name and group of the new category."
    width="440px"
    submitLabel="Save"
    canSubmit={renameForm.name.trim() !== ''}
    onSubmit={rename}
    onCancel={() => (renaming = null)}
  >
    <div class="vstack" style:--vstack-gap="var(--space-2)">
      <Field label="Name">
        <Input bind:value={renameForm.name} autocomplete="off" />
      </Field>
      <Field label="Group" optional>
        <Input bind:value={renameForm.group_name} autocomplete="off" placeholder="No group" />
      </Field>
    </div>
  </FormModal>
{/if}

{#if merging !== null}
  <FormModal
    bind:open={mergeOpen}
    title="Merge {entryName(entries[merging])}"
    description="Both become one category. Only entries that book the same account in every ledger are offered."
    width="440px"
    submitLabel="Merge"
    canSubmit={mergeInto !== ''}
    onSubmit={merge}
    onCancel={() => (merging = null)}
  >
    <Field label="Into">
      <Select
        bind:value={mergeInto}
        options={targetOptions}
        placeholder="Pick an entry"
        fullWidth
      />
    </Field>
  </FormModal>
{/if}

<style>
  .becomes {
    gap: var(--space-1);
  }

  .conversion-table .cell-error {
    display: block;
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
  }

  /* On a phone each row stacks: its name, then each field with its column's
     name above it, full width. */
  @media (max-width: 640px) {
    .conversion-table,
    .conversion-table tbody {
      display: block;
    }

    .conversion-table thead {
      display: none;
    }

    .conversion-table tr {
      display: flex;
      flex-direction: column;
      gap: var(--space-1);
      padding-block: var(--space-2);
      border-bottom: 1px solid var(--border-subtle);
    }

    .conversion-table td {
      display: block;
      width: auto;
      padding: 0;
      border: 0;
      text-align: left;
    }

    .conversion-table td[data-label]::before {
      content: attr(data-label);
      display: block;
      font-size: var(--text-xs);
      color: var(--text-muted);
    }
  }

  @media (max-width: 640px) {
    .conversion-table tr {
      position: relative;
    }

    .conversion-table td:first-child {
      font-weight: 500;
      padding-right: var(--space-6);
    }

    .conversion-table .col-actions {
      position: absolute;
      top: var(--space-2);
      right: 0;
    }
  }
</style>
