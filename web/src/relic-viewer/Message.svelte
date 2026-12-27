<script lang="ts">
  /** The page where there is no relic to show: refused, a browser too old for the frame, a lost file. */
  import { Button } from '@minot/ui';
  import PublicPage from '$lib/components/public/PublicPage.svelte';
  import type { MessageView } from './view';

  let { view }: { view: MessageView } = $props();

  const titles = {
    refused: 'This opens only for its owner',
    old_browser: 'This browser can’t open this page',
    missing: 'This page’s file is gone',
  };
</script>

<PublicPage botName={view.bot_name} title={titles[view.state]}>
  {#if view.state === 'refused'}
    <p class="message">
      If it is yours, sign in, or ask {view.bot_name} for a link that opens it on this device.
    </p>
    <Button variant="primary" href={view.sign_in}>Sign in</Button>
  {:else if view.state === 'old_browser'}
    <p class="message">
      Pages made by {view.bot_name} need a newer browser. If yours is up to date, open this address over
      https.
    </p>
  {:else}
    <p class="message">Ask {view.bot_name} to save it again. What you saved in it is kept.</p>
  {/if}
</PublicPage>

<style>
  .message {
    margin: 0;
    text-align: center;
  }
</style>
