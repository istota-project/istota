<script lang="ts">
  import type { BriefingDocumentBlock } from '$lib/api';
  import { HintPopover } from '@minot/ui';

  let { block }: { block: BriefingDocumentBlock } = $props();

  const label = 'Some sources unavailable';
  const text = $derived([label, ...(block.source_notes ?? [])].join('\n'));
</script>

{#if block.source_status === 'partial'}
  <HintPopover variant="warning" {label} {text} />
{/if}
