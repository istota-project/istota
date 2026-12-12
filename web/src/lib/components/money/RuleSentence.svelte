<script lang="ts">
  import { Icon } from '@minot/ui';
  import { ArrowRight } from '@lucide/svelte';
  import type { RuleDescription } from '$lib/money/rules';
  import RuleChip from './RuleChip.svelte';

  /** A rule's conditions, an arrow, then its effects, each a `RuleChip`. */
  interface Props {
    description: RuleDescription;
  }

  let { description }: Props = $props();
</script>

<span class="rule-sentence">
  {#each description.conditions as part, i (i)}
    {#if i > 0}<span class="sep" aria-hidden="true">·</span>{/if}
    <RuleChip {part} />
  {/each}
  {#if description.conditions.length > 0 && description.actions.length > 0}
    <span class="arrow"><Icon icon={ArrowRight} size="xs" label="then" /></span>
  {/if}
  {#each description.actions as part, i (i)}
    {#if i > 0}<span class="sep" aria-hidden="true">·</span>{/if}
    <RuleChip {part} />
  {/each}
</span>

<style>
  .rule-sentence {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1) var(--space-2);
    min-width: 0;
  }

  .sep,
  .arrow {
    color: var(--text-dim);
  }
</style>
