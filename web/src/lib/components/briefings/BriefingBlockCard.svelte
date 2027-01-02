<script lang="ts">
  import type { BriefingDocumentBlock } from '$lib/api';
  import { Maximize2, Settings2 } from '@lucide/svelte';
  import { Card, IconButton } from '@minot/ui';
  import { fileLinks } from '$lib/fileViewer/links';
  import { renderMarkdown } from '$lib/markdown';
  import './briefingText.css';
  import SourceWarning from './SourceWarning.svelte';

  interface Props {
    block: BriefingDocumentBlock;
    fullContent?: boolean;
    /** Shown while a briefing is made: as it is for everybody, whatever this
     *  reader's preferences. */
    preview?: boolean;
    onEdit?: () => void;
    onReadFull?: (block: BriefingDocumentBlock) => void;
  }

  let { block, fullContent = false, preview = false, onReadFull, onEdit }: Props = $props();
  const content = $derived(renderMarkdown(block.body_md));
</script>

{#snippet body()}
  <div use:fileLinks class="block-body briefing-text markdown prose" class:preview>
    {@html content}
  </div>
{/snippet}

{#if fullContent}
  {@render body()}
{:else}
  <Card
    title={block.title}
    class="briefing-block"
    data-width={block.presentation.width}
    aria-label={block.title}
  >
    {#snippet status()}<SourceWarning {block} />{/snippet}
    {#snippet actions()}
      {#if onEdit}
        <IconButton
          touchTarget
          size="sm"
          label={`Settings for ${block.title}`}
          title="Block settings"
          onclick={onEdit}
          icon={Settings2}
        />
      {/if}
      <IconButton
        touchTarget
        size="sm"
        label={`Expand ${block.title}`}
        title="Expand block"
        onclick={() => onReadFull?.(block)}
        icon={Maximize2}
      />
    {/snippet}
    {@render body()}
  </Card>
{/if}

<style>
  .block-body {
    color: var(--text-reading);
    overflow-wrap: anywhere;
    min-width: 0;
  }
  /* The card's own padding is the space around the text. */
  .block-body > :global(:first-child) {
    margin-top: 0;
  }
  .block-body > :global(:last-child) {
    margin-bottom: 0;
  }
</style>
