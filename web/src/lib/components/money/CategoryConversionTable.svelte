<script lang="ts">
  import { Badge, Field, FormModal, Input, KebabMenu, Select, type KebabItem } from '@minot/ui';
  import type { ConversionEntry } from '$lib/money/api';
  import { entryName, mergeEntries, mergeTargets, updateEntry } from '$lib/money/conversion';

  /**
   * The conversion proposal as an editable table: one row per entry, the
   * Monarch names it collapses, the category it becomes, that category's
   * default account and what it books in each ledger.
   *
   * A new category can be renamed and grouped; an existing one keeps its
   * name. The account per ledger is what the replaced rules booked and is not
   * edited here, because the server's checks require it. Every edit goes out
   * through `onchange` as a new list.
   */
  interface Props {
    entries: ConversionEntry[];
    ledgers: string[];
    onchange: (entries: ConversionEntry[]) => void;
    /** Refusals by field path (`entries[2].account`). */
    errors?: Record<string, string>;
    disabled?: boolean;
  }

  let { entries, ledgers, onchange, errors = {}, disabled = false }: Props = $props();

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

  function setCategory(index: number, field: 'name' | 'group_name', value: string) {
    onchange(
      updateEntry(entries, index, (e) => {
        const category = { ...e.category, [field]: value };
        category.label = category.group_name
          ? `${category.group_name} › ${category.name}`
          : category.name;
        return { ...e, category };
      }),
    );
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

  function menu(index: number): KebabItem[] {
    return [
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
        <th>Monarch categories</th>
        <th>Category</th>
        <th>Default account</th>
        {#each ledgers as ledger (ledger)}
          <th>In {ledger}</th>
        {/each}
        <th class="col-actions"><span class="visually-hidden">Actions</span></th>
      </tr>
    </thead>
    <tbody>
      {#each entries as entry, i (entry.rule_ids[0]?.id ?? i)}
        {@const name = entryName(entry)}
        <tr>
          <td class="cell-wrap">
            {name}
            {#if rowError(i)}<span class="cell-error">{rowError(i)}</span>{/if}
          </td>
          <td class="cell-wrap">
            {#if entry.category.id === null}
              <div class="vstack" style:--vstack-gap="var(--space-1)">
                <span><Badge size="sm" variant="info">New</Badge></span>
                <Input
                  dense
                  value={entry.category.name}
                  oninput={(e) => setCategory(i, 'name', e.currentTarget.value)}
                  aria-label="Name for {name}"
                  invalid={!!errors[`entries[${i}].category.name`]}
                  {disabled}
                />
                {#if errors[`entries[${i}].category.name`]}
                  <span class="cell-error">{errors[`entries[${i}].category.name`]}</span>
                {/if}
                <Input
                  dense
                  value={entry.category.group_name}
                  oninput={(e) => setCategory(i, 'group_name', e.currentTarget.value)}
                  aria-label="Group for {name}"
                  placeholder="No group"
                  invalid={!!errors[`entries[${i}].category.group_name`]}
                  {disabled}
                />
                {#if errors[`entries[${i}].category.group_name`]}
                  <span class="cell-error">{errors[`entries[${i}].category.group_name`]}</span>
                {/if}
              </div>
            {:else}
              <div class="vstack" style:--vstack-gap="var(--space-1)">
                <span><Badge size="sm" variant="neutral">Existing</Badge></span>
                <span>{entry.category.label}</span>
              </div>
            {/if}
            <span class="caption">{entry.category.kind}</span>
          </td>
          <td>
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
          {#each ledgers as ledger (ledger)}
            <td>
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
      {/each}
    </tbody>
  </table>
</div>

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
  .conversion-table .cell-error {
    display: block;
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
  }
</style>
