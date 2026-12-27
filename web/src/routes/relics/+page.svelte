<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { base } from '$app/paths';

  // The list is a view of Files. This is the address one step above a relic's own.
  onMount(() => {
    void goto(`${base}/files?view=relics`, { replaceState: true });
  });
</script>
