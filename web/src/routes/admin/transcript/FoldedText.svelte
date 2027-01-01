<!--
  Text that somebody else wrote, as one text node: no markup, and no address made a link.
  A long one shows its start until it is opened.
-->
<script lang="ts">
  interface Props {
    text: string;
    /** Somebody's words, in the body face. Otherwise code, or what a tool was given. */
    words?: boolean;
  }
  let { text, words = false }: Props = $props();

  const LINES = 20;
  /** One line can hold a whole page, so the fold is by length as well: 20 lines of 80. */
  const CHARS = 1600;

  const start = $derived(text.split('\n', LINES).join('\n').slice(0, CHARS));
  const long = $derived(start.length < text.trimEnd().length);
  let open = $state(false);
  let shown: HTMLElement;

  function toggle() {
    open = !open;
    // Closed from its end, it would leave the reader far below it.
    if (!open) shown.scrollIntoView?.({ block: 'nearest' });
  }
</script>

<div class="folded">
  <pre class:words bind:this={shown}>{open || !long ? text : start}</pre>
  {#if long}
    <button type="button" class="link-action touch-target" aria-expanded={open} onclick={toggle}
      >{open ? 'Show less' : 'Show all'}</button
    >
  {/if}
</div>

<style>
  .folded {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-1);
    min-width: 0;
    font-size: var(--text-sm);
  }
  pre {
    align-self: stretch;
    box-sizing: border-box;
    margin: 0;
    padding: var(--space-2) var(--space-3);
    /* Stacked accents could otherwise draw over the lines around it. */
    overflow: hidden;
    font-family: var(--font-mono);
    font-size: var(--text-sm);
    line-height: var(--leading-normal);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    background: var(--surface-raised);
    border-radius: var(--radius-sm);
  }
  .words {
    padding: 0;
    font-family: inherit;
    background: none;
    border-radius: 0;
  }
</style>
