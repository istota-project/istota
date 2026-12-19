<script lang="ts">
  /**
   * Where the iOS app's exchange lands (`routes/(public)/auth/mobile/complete`).
   * The app loads it in a view that runs no script and waits only for its 200,
   * so this is what a browser shows if it ever opens the address: the same
   * sentence whatever the context says, which only supplies the frame.
   */
  import { onMount } from 'svelte';
  import { PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext } from '$lib/publicApi';

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);
  let sheet = $state(false);

  onMount(() => {
    void (async () => {
      const context = await getPublicContext('mobile-complete');
      botName = context.bot_name ?? botName;
      mark = context.mark ?? null;
      sheet = context.sheet === true;
      loading = false;
    })();
  });
</script>

{#if loading}
  <PageLoading label="Loading…" />
{:else}
  <PublicPage {botName} {mark} {sheet} title="Return to the Istota app">
    <p class="complete-text">Your sign-in has been received.</p>
  </PublicPage>
{/if}

<style>
  .complete-text {
    margin: 0;
    text-align: center;
    color: var(--text-secondary);
  }
</style>
