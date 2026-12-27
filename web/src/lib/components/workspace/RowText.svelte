<script lang="ts">
  import type { Snippet } from 'svelte';

  // The text of a row: its name, the badges that say what state it is in, and the lines
  // below. The badges follow the name, and drop under it where it fills the line.
  let { name, badges, children }: { name: Snippet; badges?: Snippet; children?: Snippet } =
    $props();
</script>

<div class="row-text">
  <div class="name">{@render name()}</div>
  {#if badges}<div class="badges">{@render badges()}</div>{/if}
  {#if children}<div class="lines">{@render children()}</div>{/if}
</div>

<style>
  .row-text {
    display: flex;
    flex-wrap: wrap;
    column-gap: var(--space-2);
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .name {
    min-width: 0;
  }
  .badges {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    height: 1lh;
  }
  .lines {
    display: flex;
    flex-direction: column;
    flex: 0 0 100%;
    min-width: 0;
  }
</style>
