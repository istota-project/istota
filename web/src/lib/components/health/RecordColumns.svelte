<script lang="ts">
  import type { Snippet } from 'svelte';

  interface Props {
    children: Snippet;
    /** What the record is filed with: its documents, the visit it belongs to. */
    aside?: Snippet;
    /** Two equal columns, for an aside read side by side with the record. */
    even?: boolean;
  }

  let { children, aside, even = false }: Props = $props();
</script>

<!-- The layout of a health record's page: its cards in the wide column, what
     hangs off it in the narrow one, and one column on a tablet or a phone. -->
<div class="columns" class:even class:single={!aside}>
  <div class="vstack stack">{@render children()}</div>
  {#if aside}<aside class="vstack stack">{@render aside()}</aside>{/if}
</div>

<style>
  .columns {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 22rem;
    align-items: start;
    gap: var(--space-4);
  }
  .even {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .single {
    grid-template-columns: minmax(0, 1fr);
  }
  .stack {
    --vstack-gap: var(--space-4);
    min-width: 0;
  }
  @media (max-width: 1023px) {
    .columns,
    .even {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
