<script lang="ts">
  import type { Component, Snippet } from 'svelte';
  import { Icon } from '@minot/ui';
  import FirstLine from './FirstLine.svelte';
  import RowText from './RowText.svelte';

  // One row of every index list on the Files page. The icon, the name, its badges, the date and
  // the menu all sit on the first line, with the badges straight after the name.
  let {
    icon,
    name,
    badges,
    trailing,
    trailingBelow = false,
    children,
    ...rest
  }: {
    icon: Component;
    /** The name, as an element with the `index-name` class: a link, a button or plain text. */
    name: Snippet;
    /** What state the row is in. Pass it only when there is a badge to draw. */
    badges?: Snippet;
    /** The row's date or size, its buttons and its menu. */
    trailing?: Snippet;
    /** On a phone the trailing part goes under the text (a pair of buttons, not a menu). */
    trailingBelow?: boolean;
    /** The lines below the name: `.caption`, with `.lead` on the one to read first. */
    children?: Snippet;
    'aria-label'?: string;
  } = $props();
</script>

<!-- A record row (table.css), ruled like the file table beside it. -->
<li class="record-row record-row--divided index-row" class:wraps={trailingBelow} {...rest}>
  <FirstLine accent><Icon {icon} size="sm" /></FirstLine>
  <RowText {name} {badges} {children} />
  {#if trailing}<FirstLine below={trailingBelow}>{@render trailing()}</FirstLine>{/if}
</li>

<style>
  .index-row :global(.index-name) {
    display: block;
    max-width: 100%;
    color: var(--text-primary);
    text-align: left;
    text-decoration: none;
  }
  .index-row :global(:is(a, button).index-name:hover:not(:disabled)) {
    text-decoration: underline;
  }
  .index-row :global(.index-name:disabled) {
    color: var(--text-dim);
    cursor: default;
  }
  .index-row :global(.caption.lead) {
    color: var(--text-secondary);
  }
  .index-row :global(time.caption) {
    white-space: nowrap;
  }
  @media (max-width: 640px) {
    .wraps {
      flex-wrap: wrap;
    }
    /* Under the text, not under the icon. */
    .wraps > :global(.below) {
      padding-inline-start: calc(var(--icon-sm) + var(--space-3));
    }
  }
</style>
