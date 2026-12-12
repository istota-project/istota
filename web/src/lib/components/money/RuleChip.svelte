<script lang="ts">
  import { Badge } from '@minot/ui';
  import type { RulePart } from '$lib/money/rules';

  /**
   * One condition or effect of a transaction rule, as `describeRule` built
   * it. The rule list, the editor and the test card draw a rule only through
   * this, so a rule reads the same in all three.
   */
  interface Props {
    part: RulePart;
  }

  let { part }: Props = $props();
</script>

<span
  class="rule-chip"
  class:tone-warn={part.tone === 'warn'}
  class:tone-danger={part.tone === 'danger'}
>
  {#if part.style === 'tag'}
    <Badge size="sm" variant={part.color ?? 'neutral'} uppercase={false}>{part.value}</Badge>
  {:else}
    {#if part.label}<span class="chip-label">{part.label}</span>{/if}
    {#if part.value}
      {#if part.style === 'mono'}
        <code class="code-chip chip-value">{part.value}</code>
      {:else if part.style === 'emphasis'}
        <em class="chip-value">{part.value}</em>
      {:else}
        <span class="chip-value">{part.value}</span>
      {/if}
    {/if}
    {#if part.scope}<span class="chip-scope">in {part.scope}</span>{/if}
  {/if}
  {#if part.note}
    <Badge size="sm" variant={part.tone ?? 'neutral'} uppercase={false}>{part.note}</Badge>
  {/if}
</span>

<style>
  .rule-chip {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--space-1);
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .chip-label,
  .chip-scope {
    color: var(--text-muted);
  }

  .chip-value {
    color: var(--text-primary);
  }

  .tone-warn .chip-value {
    color: var(--status-warn-fg);
  }

  .tone-danger .chip-value {
    color: var(--status-danger-fg);
  }
</style>
