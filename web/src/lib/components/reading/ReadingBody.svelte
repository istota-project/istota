<script lang="ts">
  import type { ActionReturn } from 'svelte/action';
  import { Disclosure } from '@minot/ui';
  import { externalLinks } from '$lib/reading/externalLinks';
  import '$lib/styles/reading.css';

  let {
    html,
    quoted = '',
    view = 'clean',
    compact = false,
    blockedPictures = false,
    media,
  }: {
    /** From the server, sanitized there. Key the component on the post or the
     *  mail: `media` is told when one leaves by its `destroy`. */
    html: string;
    /** The history under a reply, shown behind "Show quoted text". */
    quoted?: string;
    view?: 'clean' | 'text';
    /** A preview on a card: the page's own text size, whatever the reader's
     *  preferences. */
    compact?: boolean;
    /** The server left pictures out, so an `<img>` with no address is one. */
    blockedPictures?: boolean;
    /** An action for each part of the text, to look after its pictures and
     *  players. */
    media?: (node: HTMLElement) => ActionReturn | void;
  } = $props();

  let showQuoted = $state(false);
  const onMedia = (node: HTMLElement) => media?.(node);
</script>

{#snippet body(content: string)}
  <div
    class="reading-body prose"
    class:text-view={view === 'text'}
    class:compact
    class:blocked-pictures={blockedPictures}
    use:externalLinks
    use:onMedia
  >
    {@html content}
  </div>
{/snippet}

{@render body(html)}
{#if quoted}
  <Disclosure
    class="reading-quoted"
    summary={showQuoted ? 'Hide quoted text' : 'Show quoted text'}
    bind:open={showQuoted}
  >
    {@render body(quoted)}
  </Disclosure>
{/if}
