<script lang="ts">
  /**
   * Where a Google connection started from a link ends: the callback stored
   * the token and redirects here. The address carries nothing, and the page
   * says nothing about whose account it was. The context call brings only the
   * bot's name and mark.
   */
  import { onMount } from 'svelte';
  import { Alert, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext } from '$lib/publicApi';

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);

  onMount(async () => {
    const context = await getPublicContext();
    botName = context.bot_name ?? botName;
    mark = context.mark ?? null;
    loading = false;
  });
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title="Google connected">
    <Alert variant="success" role="status">
      {#snippet children()}
        <p class="notice-body">You can close this page and go back to the chat.</p>
      {/snippet}
    </Alert>
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
</style>
