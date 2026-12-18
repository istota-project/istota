<script lang="ts">
  /**
   * Where an OAuth callback sends a failure (`webui/app.py`'s
   * `_public_error_redirect`): a fixed code in `reason`, which this page turns
   * into fixed words. Nothing the provider or the server said crosses, and a
   * code the page does not know gets the general sentence. The context call
   * brings only the bot's name and mark.
   */
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { Alert, PageLoading } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import { getPublicContext } from '$lib/publicApi';

  type Variant = 'info' | 'warn' | 'danger';

  const reason = page.url.searchParams.get('reason') ?? '';

  let loading = $state(true);
  let botName = $state('Istota');
  let mark = $state<string | null>(null);

  function wording(code: string): { heading: string; variant: Variant; body: string } {
    switch (code) {
      case 'google_not_connected':
        return {
          heading: 'Google wasn’t connected',
          variant: 'danger',
          body: `Nothing was stored. Ask ${botName} for a new link to try again.`,
        };
      case 'google_unavailable':
        return {
          heading: 'Google isn’t set up here',
          variant: 'warn',
          body: `Nothing was stored. Ask whoever runs ${botName} to set up Google Workspace.`,
        };
      default:
        return {
          heading: 'Something went wrong',
          variant: 'danger',
          body: 'Nothing was changed. Go back to where you started and try again.',
        };
    }
  }

  onMount(async () => {
    const context = await getPublicContext();
    botName = context.bot_name ?? botName;
    mark = context.mark ?? null;
    loading = false;
  });

  const shown = $derived(wording(reason));
</script>

{#if loading}
  <PageLoading />
{:else}
  <PublicPage {botName} {mark} title={shown.heading}>
    <Alert variant={shown.variant} role="note">
      {#snippet children()}
        <p class="notice-body">{shown.body}</p>
      {/snippet}
    </Alert>
  </PublicPage>
{/if}

<style>
  .notice-body {
    margin: 0;
  }
</style>
