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

<!-- No whitespace inside this element but the explicit {' '}: a rule is laid
     out as inline text, and a stray space here would be a line break before
     the separator that follows the chip. -->
<span
  class="rule-chip"
  class:tone-warn={part.tone === 'warn'}
  class:tone-danger={part.tone === 'danger'}
  >{#if part.style === 'tag'}<Badge size="sm" variant={part.color ?? 'neutral'} uppercase={false}
      >{part.value}</Badge
    >{:else}{#if part.label}<span class="chip-label">{part.label}</span
      >{/if}{#if part.label && part.value}{' '}{/if}{#if part.value}{#if part.style === 'mono'}<span
          class="mono chip-value chip-mono">{part.value}</span
        >{:else if part.style === 'emphasis'}<em class="chip-value">{part.value}</em
        >{:else if part.style === 'prose'}<span class="chip-value chip-prose">{part.value}</span
        >{:else}<span class="chip-value">{part.value}</span>{/if}{/if}{#if part.scope}{' '}<span
        class="chip-scope">in {part.scope}</span
      >{/if}{/if}{#if part.note}{' '}<Badge
      size="sm"
      variant={part.tone ?? 'neutral'}
      uppercase={false}>{part.note}</Badge
    >{/if}</span
>

<style>
  /* Inline, so a rule reads and wraps as one line of prose: a long value
     breaks where text would rather than pushing the next chip around. */
  .rule-chip {
    display: inline;
    overflow-wrap: anywhere;
  }

  .chip-label,
  .chip-scope {
    color: var(--text-muted);
  }

  .chip-value {
    color: var(--text-primary);
  }

  /* A category label or an amount is short and reads as one word. */
  span.chip-value {
    white-space: nowrap;
  }

  /* Plain text with no chip behind it, so a long value wraps evenly. A step
     down, as the mono face runs larger than the text around it. */
  span.chip-mono {
    white-space: normal;
    font-size: var(--text-xs);
  }

  /* A split's parts are a phrase, and wrap as one. */
  span.chip-prose {
    white-space: normal;
  }

  .tone-warn .chip-value {
    color: var(--status-warn-fg);
  }

  .tone-danger .chip-value {
    color: var(--status-danger-fg);
  }
</style>
