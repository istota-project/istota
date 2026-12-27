<script lang="ts">
  import type { Snippet } from 'svelte';

  // What stands beside a row's name: its icon, date, buttons and menu. The box is one line
  // tall, so they sit on the name's first line however many lines the row has.
  let {
    accent = false,
    below = false,
    children,
  }: {
    accent?: boolean;
    /** On a phone it goes under the row's text instead. The row has to wrap there. */
    below?: boolean;
    children: Snippet;
  } = $props();
</script>

<span class="first-line" class:accent class:below>{@render children()}</span>

<style>
  .first-line {
    display: inline-flex;
    align-items: center;
    align-self: flex-start;
    gap: var(--space-3);
    height: 1lh;
    flex-shrink: 0;
  }
  .accent {
    color: var(--accent-amber);
  }
  @media (max-width: 640px) {
    .below {
      order: 1;
      flex: 0 0 100%;
      flex-wrap: wrap;
      gap: var(--space-2);
      height: auto;
    }
  }
</style>
