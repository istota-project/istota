<script lang="ts">
  import { Chip, Select, type SelectOption } from '@minot/ui';

  interface Props {
    label: string;
    /** What is staged so far. */
    picked: { id: number; label: string }[];
    options: SelectOption[];
    placeholder: string;
    /** The placeholder when there is nothing to pick. */
    empty: string;
    onAdd: (id: number) => void;
    onRemove: (id: number) => void;
  }

  let { label, picked, options, placeholder, empty, onAdd, onRemove }: Props = $props();

  // A staging control rather than a value: it goes back to the placeholder, so
  // the next pick reads as another addition.
  let pick = $state('');

  function add(value: string) {
    const id = Number(value);
    if (Number.isFinite(id) && !picked.some((p) => p.id === id)) onAdd(id);
    pick = '';
  }
</script>

<!-- Not a <label>: the control is a Select whose trigger is a button, and
     wrapping it would make clicking the field name open the dropdown. -->
<div class="vstack link-picker">
  <span class="caption">{label}</span>
  {#if picked.length}
    <ul class="list-reset hstack wrap">
      {#each picked as p (p.id)}
        <li>
          <Chip size="xs" removable removeLabel="Remove {p.label}" onremove={() => onRemove(p.id)}
            >{p.label}</Chip
          >
        </li>
      {/each}
    </ul>
  {/if}
  <Select
    value={pick}
    {options}
    onValueChange={add}
    placeholder={options.length ? placeholder : empty}
    disabled={options.length === 0}
    ariaLabel={placeholder.replace('…', '')}
    fullWidth
  />
</div>

<style>
  .link-picker {
    --vstack-gap: var(--space-1);
    min-width: 0;
  }
  /* A long label wraps inside its chip rather than running past the edge. */
  li {
    min-width: 0;
    max-width: 100%;
  }
</style>
