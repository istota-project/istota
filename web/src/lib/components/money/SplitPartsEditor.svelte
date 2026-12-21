<script lang="ts">
  import { Button, Field, IconButton, Input, MultiSelect, ToggleGroup } from '@minot/ui';
  import type { SelectOption } from '@minot/ui';
  import { X } from '@lucide/svelte';
  import type { Category } from '$lib/money/api';
  import {
    MAX_SPLIT_PARTS,
    emptyPart,
    formatCents,
    restCents,
    splitFieldPath,
    type SplitPartForm,
  } from '$lib/money/splits';
  import CategoryPicker from './CategoryPicker.svelte';

  /**
   * A split's parts, one row each: the share (a percent or a fixed amount),
   * the category ("Same as transaction" when unset), tags added for the part,
   * and ledgers the part is kept out of. The `rest` row has no share of its
   * own: with the transaction's `amount` it shows what the form works out is
   * left, and in a rule (no amount) it reads "what is left".
   *
   * Errors come keyed by the server's field paths (`splits[1].percent`), and
   * each shows beside its part. Shared by the Classify dialog and the rule
   * editor, which passes its own `prefix` for the paths.
   */
  interface Props {
    parts: SplitPartForm[];
    categories: Category[];
    tagOptions: SelectOption[];
    ledgers: string[];
    /** The transaction's signed amount; absent in a rule. */
    amount?: string | null;
    errors?: Record<string, string>;
    /** What the server's paths for these parts start with. */
    prefix?: string;
    /** "New category…" was picked on part `index`. */
    onNewCategory: (index: number) => void;
  }

  let {
    parts = $bindable(),
    categories,
    tagOptions,
    ledgers,
    amount = null,
    errors = {},
    prefix = 'splits',
    onNewCategory,
  }: Props = $props();

  const SHARE_KINDS = [
    { value: 'percent', label: 'Percent' },
    { value: 'amount', label: 'Amount' },
  ];

  const uid = $props.id();
  const shareInputs: (HTMLInputElement | undefined)[] = $state([]);

  /** Put the cursor in part `index`'s share, as Business share does. */
  export function focusShare(index: number) {
    shareInputs[index]?.focus();
  }

  const ledgerOptions = $derived(ledgers.map((l) => ({ value: l, label: l })));
  const rest = $derived(amount === null ? null : restCents(parts, amount));

  // Each server error under the part its path names; a path naming no part is the split's own.
  const partErrors = $derived.by(() => {
    const byPart: Record<string, string>[] = parts.map(() => ({}));
    let whole = '';
    for (const [field, message] of Object.entries(errors)) {
      if (field === prefix) {
        whole = message;
        continue;
      }
      const path = splitFieldPath(field, prefix);
      if (!path || !byPart[path.index]) continue;
      const key = path.key.split(/[.[]/)[0] || 'share';
      const slot = ['percent', 'amount', 'rest'].includes(key) ? 'share' : key;
      byPart[path.index][slot] ??= message;
    }
    return { byPart, whole };
  });

  function partName(i: number): string {
    return parts[i].kind === 'rest' ? 'The rest' : `Part ${i + 1}`;
  }

  function addPart() {
    const at = parts.findIndex((p) => p.kind === 'rest');
    const next = [...parts];
    next.splice(at === -1 ? next.length : at, 0, emptyPart());
    parts = next;
  }

  function removePart(i: number) {
    parts = parts.filter((_, j) => j !== i);
  }
</script>

<div class="split-editor">
  <ol class="divided-list split-parts">
    {#each parts as part, i (i)}
      {@const name = partName(i)}
      {@const errs = partErrors.byPart[i] ?? {}}
      <li class="split-part" role="group" aria-label={name}>
        <div class="part-head control-row">
          <span class="part-name micro-label">{name}</span>
          {#if part.kind === 'rest'}
            <span class="rest-figure num" class:over={rest !== null && rest < 0}>
              {#if rest === null}
                {amount === null ? 'What is left' : 'What is left once each share is filled in'}
              {:else if rest < 0}
                The shares take {formatCents(-rest)} more than the transaction
              {:else}
                {formatCents(rest)}
              {/if}
            </span>
          {:else}
            <div class="share">
              <Input
                bind:value={part.value}
                bind:ref={shareInputs[i]}
                inputmode="decimal"
                autocomplete="off"
                placeholder={part.kind === 'percent' ? '50' : '0.00'}
                suffix={part.kind === 'percent' ? '%' : undefined}
                aria-label="{name} share"
                aria-describedby={errs.share ? `${uid}-share-${i}` : undefined}
                invalid={!!errs.share}
              />
            </div>
            <ToggleGroup
              options={SHARE_KINDS}
              value={part.kind}
              onValueChange={(v) => (part.kind = v as 'percent' | 'amount')}
              label="{name} share as"
              size="md"
            />
            <IconButton
              class="part-remove"
              icon={X}
              label="Remove {name.toLowerCase()}"
              disabled={parts.length <= 2}
              onclick={() => removePart(i)}
            />
          {/if}
        </div>
        {#if errs.share}
          <small class="part-error" id="{uid}-share-{i}">{errs.share}</small>
        {/if}
        <div class="part-fields control-row">
          <Field label="Category" layout="compact" error={errs.category_id}>
            <div class="fill">
              <CategoryPicker
                {categories}
                selectedId={part.category_id}
                noneLabel="Same as transaction"
                invalid={!!errs.category_id}
                ariaLabel="{name} category"
                onChange={(id) => (part.category_id = id)}
                onNew={() => onNewCategory(i)}
              />
            </div>
          </Field>
          <Field label="Add tags" layout="compact" error={errs.tags}>
            <MultiSelect
              bind:value={part.tags}
              options={tagOptions}
              placeholder="None"
              chips="below"
            />
          </Field>
          <Field label="Keep out of" layout="compact" error={errs.skip_ledgers}>
            <MultiSelect
              bind:value={part.skip_ledgers}
              options={ledgerOptions}
              placeholder="No ledger"
              chips="below"
            />
          </Field>
        </div>
      </li>
    {/each}
  </ol>
  {#if partErrors.whole}
    <small class="part-error">{partErrors.whole}</small>
  {/if}
  <div>
    <Button
      size="sm"
      variant="secondary"
      disabled={parts.length >= MAX_SPLIT_PARTS}
      onclick={addPart}>Add part</Button
    >
  </div>
</div>

<style>
  .split-editor {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .split-parts {
    margin: 0;
  }

  .split-part {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .part-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }

  .part-name {
    min-width: 4.5rem;
  }

  .share {
    width: 7rem;
  }

  .rest-figure {
    color: var(--text-secondary);
  }

  .rest-figure.over {
    color: var(--status-warn-fg);
  }

  /* The remove control ends the row, level with the share before it. */
  .part-head :global(.part-remove) {
    margin-left: auto;
  }

  /* Three level columns, or one on a phone: a wrapping row left the third
     field alone on a line, with edges that matched neither column above. */
  .part-fields {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    align-items: start;
    gap: var(--space-2) var(--space-3);
  }

  @media (max-width: 640px) {
    .part-fields {
      grid-template-columns: minmax(0, 1fr);
    }
  }

  .part-error {
    font-size: var(--text-xs);
    color: var(--status-danger-fg);
  }

  /* minot caps a full-width Select at 26.4rem; here it ends with the inputs. */
  .fill :global(.ui-select-trigger--full) {
    max-width: none;
  }
</style>
