<script lang="ts">
  import { Icon } from '@minot/ui';
  import { ArrowRight } from '@lucide/svelte';
  import type { RuleDescription } from '$lib/money/rules';
  import RuleChip from './RuleChip.svelte';

  /**
   * A rule's conditions, an arrow, then its effects, each a `RuleChip`.
   *
   * Laid out as inline text, so it wraps the way a sentence does. Each
   * separator and the arrow are joined to the chip before them by a
   * non-breaking space, so a wrapped line never starts with one.
   */
  interface Props {
    description: RuleDescription;
  }

  let { description }: Props = $props();

  const both = $derived(description.conditions.length > 0 && description.actions.length > 0);
</script>

<span class="rule-sentence"
  >{#each description.conditions as part, i (i)}<RuleChip
      {part}
    />{#if i < description.conditions.length - 1}&nbsp;<span class="sep" aria-hidden="true">·</span
      >{' '}{/if}{/each}{#if both}&nbsp;<span class="arrow"
      ><Icon icon={ArrowRight} size="xs" label="then" /></span
    >{' '}{/if}{#each description.actions as part, i (i)}<RuleChip
      {part}
    />{#if i < description.actions.length - 1}&nbsp;<span class="sep" aria-hidden="true">·</span
      >{' '}{/if}{/each}</span
>

<style>
  .rule-sentence {
    display: inline;
    /* Room for the badge and code chips on a wrapped line. */
    line-height: 1.9;
  }

  .sep,
  .arrow {
    color: var(--text-dim);
  }

  .arrow :global(.ui-icon) {
    vertical-align: -0.1em;
  }
</style>
