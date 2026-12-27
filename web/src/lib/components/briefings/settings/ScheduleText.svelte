<script lang="ts">
  import { cronWords } from '$lib/cronWords';

  // When a briefing or a shared block runs: in words where the expression has
  // some, else as it is written.
  let { cron }: { cron: string } = $props();
  const words = $derived(cronWords(cron));
</script>

{#if words}<span title={cron}>{words}</span>{:else}<span class="mono">{cron}</span>{/if}
